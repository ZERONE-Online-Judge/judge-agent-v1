"""Run Editor tools in fixed, network-free containers on this judge VM."""
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import math
import zipfile
from urllib.request import urlopen
from uuid import uuid4
from .editor_protocol import PROTOCOL, MAX_WIRE_BYTES, MAX_FILES_BYTES, unpack, validate_result, config as validate_config
from .zip_safety import preflight_zip
from .memory_pool import MemoryPool, physical_budget_mib, WorkerUnhealthyError, quarantine, check_healthy
from .workspace_registry import WorkspaceRegistry
from .taskfs_docker import DockerTaskFilesystem, recover_registered_workspaces, policy_fingerprint
from .object_urls import resolve_object_url
from .settings import settings
from .judge_catalog import CATALOG_ID, CATALOG_DIGEST, assert_assignment_profile, bundle_profile
from .cpu_pool import production_pool


class UnreapedEditorSandbox(WorkerUnhealthyError):
    pass


def remove_owned_editor_container(name):
    try:
        result = subprocess.run(['docker','rm','-fv',name], stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=15)
        if result.returncode == 0:
            return
    except (OSError, subprocess.SubprocessError):
        pass
    # A start failure may never have created a container. Only a successful
    # independent list proving absence can resolve a failed removal safely.
    try:
        selector = 'id='+name if re.fullmatch(r'[a-f0-9]{12,64}', name) else 'name=^/'+name+'$'
        listed = subprocess.run(['docker','ps','-aq','--filter',selector],
                                capture_output=True,text=True,timeout=10)
        if listed.returncode == 0 and not listed.stdout.strip():
            return
    except (OSError, subprocess.SubprocessError):
        pass
    reason = 'editor_sandbox_cleanup_unconfirmed: '+name
    quarantine(reason)  # Block new reservations before the old lease releases.
    raise UnreapedEditorSandbox(reason)


class EditorExecutor:
    def __init__(self, runtime_image=None, renderer_image=None):
        self.images = {}
        for kind, label in [("runtime", runtime_image or settings.editor_runtime_image), ("renderer", renderer_image or settings.editor_renderer_image)]:
            if not label:
                continue
            try:
                result = subprocess.run(["docker", "image", "inspect", label, "--format", "{{.Id}}"], capture_output=True, text=True, timeout=10)
                identifier = result.stdout.strip()
                if result.returncode == 0 and identifier.startswith("sha256:") and len(identifier) == 71:
                    self.images[kind] = identifier
            except (OSError, subprocess.SubprocessError):
                pass
        verified_images = set(self.images) == {"runtime", "renderer"}
        for identifier in self.images.values():
            for label, expected in [("zoj.catalog_id", CATALOG_ID), ("zoj.catalog_digest", CATALOG_DIGEST), ("zoj.taskfs.supervisor", "v1")]:
                check = subprocess.run(["docker", "image", "inspect", identifier, "--format", '{{ index .Config.Labels "' + label + '" }}'], capture_output=True, text=True, timeout=10)
                verified_images = verified_images and check.returncode == 0 and check.stdout.strip() == expected
        self.capabilities = [PROTOCOL] if verified_images else []
        if self.capabilities:
            check = subprocess.run(["docker", "image", "inspect", self.images["runtime"], "--format", '{{ index .Config.Labels "zoj.icpc_languages" }}'], capture_output=True, text=True, timeout=10)
            if check.returncode == 0 and check.stdout.strip() in {"v1", "v2"}:
                self.capabilities.append("editor-icpc-languages-v1")
        if self.capabilities:
            check = subprocess.run(["docker", "image", "inspect", self.images["runtime"], "--format", '{{ index .Config.Labels "zoj.runtime_policy" }}'], capture_output=True, text=True, timeout=10)
            if check.returncode == 0 and check.stdout.strip() in {"v1", "v2"}:
                self.capabilities.append("editor-zoj-runtime-v1")
        self.revision = hashlib.sha256(json.dumps({"images":self.images,
            "taskfs_policy":policy_fingerprint(),
            "controller":hashlib.sha256(Path(__file__).read_bytes()).hexdigest()},
            sort_keys=True).encode()).hexdigest() if self.capabilities else None

    def execute(self, job, cancelled=lambda: False):
        return self._execute(job, cancelled)

    @staticmethod
    def _memory_requirement(archive):
        preflight_zip(archive, max_entries=2001, max_directory_bytes=2001*512)
        with zipfile.ZipFile(archive) as bundle:
            if bundle.getinfo("manifest.json").file_size > 2*1024**2:
                raise ValueError("Manifest exceeds limit")
            manifest = json.loads(bundle.read("manifest.json"))
            config = validate_config(manifest["config"])
            files = manifest["files"]
            if not isinstance(files, dict) or not 1 <= len(files) <= 2000:
                raise ValueError("Invalid execution files")
            raw_bytes = sum(bundle.getinfo("blobs/" + entry["sha256"]).file_size for entry in files.values())
            if raw_bytes > MAX_FILES_BYTES:
                raise ValueError("Execution files exceed 512MiB")
            base64_bytes = sum((bundle.getinfo("blobs/" + entry["sha256"]).file_size + 2)//3*4 for entry in files.values())
        archive.seek(0, 2)
        wire_bytes = archive.tell()
        archive.seek(0)
        overhead_mb = 256 + math.ceil((base64_bytes*3 + config["output_bytes"]*3)/1024**2)
        parent_mb = 1024 + math.ceil((wire_bytes + raw_bytes*2)/1024**2)
        return config["memory_mb"] + overhead_mb + parent_mb

    def _execute(self, job, cancelled):
        assert_assignment_profile(job)
        if job["runtime_profile_id"] != bundle_profile("editor-" + job["runtime"] + "-v2")["runtime_profile_id"]:
            raise RuntimeError("runtime_profile_mismatch")
        if not self.capabilities:
            raise RuntimeError("Editor 실행 이미지가 준비되지 않았습니다.")
        target = resolve_object_url(job["input_url"], settings.internal_api_base_url, os.getenv("JUDGE_OBJECT_URL_ORIGINS", ""))
        # Spool the wire archive before reserving its larger decoded/child
        # footprint. No full archive is retained while waiting for memory.
        with tempfile.TemporaryFile() as archive:
            digest = hashlib.sha256()
            size = 0
            with urlopen(target, timeout=settings.object_read_timeout_seconds) as response:
                while True:
                    if cancelled():
                        raise RuntimeError("Editor 작업이 취소되었습니다.")
                    chunk = response.read(1024**2)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_WIRE_BYTES:
                        raise RuntimeError("Editor 실행 자료의 용량 한도를 초과했습니다.")
                    digest.update(chunk)
                    archive.write(chunk)
            if digest.hexdigest() != job["input_sha256"]:
                raise RuntimeError("Editor 실행 자료의 무결성 검사가 실패했습니다.")
            archive.seek(0)
            required_mb = self._memory_requirement(archive)
            memory = MemoryPool(settings.work_root / "memory-leases", physical_budget_mib(settings.memory_budget_mb))
            with memory.stage(required_mb, cancelled=cancelled):
                payload = unpack(archive.read())
                if any(payload[field] != job[field] for field in ("catalog_id", "catalog_digest", "runtime_profile_id")):
                    raise RuntimeError("runtime_profile_mismatch")
                if payload["runtime"] != job["runtime"]:
                    raise RuntimeError("Editor 실행 환경이 일치하지 않습니다.")
                pool = production_pool(settings)
                if pool:
                    with pool.lease(cancelled=cancelled) as (_, cpu):
                        return self._run_payload(payload, cancelled, cpu)
                return self._run_payload(payload, cancelled)

    def _run_payload(self, payload, cancelled, cpu=None):
        check_healthy()
        folder = settings.work_root / ("editor-task-" + uuid4().hex)
        with WorkspaceRegistry(settings.work_root).lease(folder, "editor"):
            folder.mkdir(mode=0o700)
            try:
                return self._run_payload_in_workspace(payload, cancelled, cpu, folder)
            finally:
                # An uncertain external cleanup must retain its receipt and
                # workspace marker for a fenced restart, never orphan a loop.
                if not list(folder.glob(".taskfs-*.json")):
                    shutil.rmtree(folder, ignore_errors=True)

    def _run_payload_in_workspace(self, payload, cancelled, cpu, folder):
        config = payload["config"]
        # Reserve parsing/output buffers for the trusted supervisor separately.
        # The runtime still enforces config["memory_mb"] on uploaded code.
        overhead_mb = 256 + math.ceil((sum(len(entry["base64"]) for entry in payload["files"].values()) * 3 + config["output_bytes"] * 3) / 1024**2)
        name = "zoj-editor-task-" + uuid4().hex
        taskfs = DockerTaskFilesystem(folder, name,
            {"zoj.editor.node": getattr(settings, "node_name", "judge-demo")},
            pool_root=settings.work_root / ".taskfs")
        args = ["docker", "run", "-i", "--init", "--name", name,
                *(part for key, value in taskfs.labels.items() for part in ("--label", key+"="+value)),
                "--network=none", "--read-only", "--cap-drop=ALL",
                "--cap-add=SETUID", "--cap-add=SETGID", "--cap-add=CHOWN", "--cap-add=KILL", "--cap-add=DAC_OVERRIDE",
                "--security-opt=no-new-privileges", "--pids-limit=128", "--cpus=1",
                f"--memory={config['memory_mb'] + overhead_mb}m", f"--memory-swap={config['memory_mb'] + overhead_mb}m",
                "--ulimit", ("nofile=1024:1024" if config.get("compile_language") == "csharp" else "nofile=256:256"), "--ulimit", "core=0:0"]
        if cpu is not None:
            args.insert(2, f"--cpuset-cpus={cpu}")
        proc = None
        try:
            def check():
                if cancelled():
                    raise RuntimeError("Editor 작업이 취소되었습니다.")
            taskfs.open(check)
            args.extend([*taskfs.runtime_mounts(), "--workdir=/work", self.images[payload["runtime"]]])
            with (folder / "input.json").open("w", encoding="utf-8") as stream:
                json.dump({"config": config, "files": payload["files"], **{key: payload[key] for key in ("catalog_id", "catalog_digest", "runtime_profile_id")}}, stream)
            # The child reads its private spool; release parent base64 inputs
            # before child execution and result decoding can overlap them.
            payload["files"].clear()
            with (folder / "input.json").open("rb") as inp, (folder / "result.json").open("wb") as out, (folder / "error.txt").open("wb") as err:
                proc = subprocess.Popen(args, stdin=inp, stdout=out, stderr=err)
                deadline = time.monotonic() + config["wall_seconds"] + 15
                while proc.poll() is None:
                    if cancelled():
                        raise RuntimeError("Editor 작업이 취소되거나 실행 권한이 해제되었습니다.")
                    if time.monotonic() > deadline:
                        raise RuntimeError("Editor 격리 감독 프로세스 응답 시간이 초과되었습니다.")
                    if (folder / "result.json").stat().st_size > MAX_WIRE_BYTES or (folder / "error.txt").stat().st_size > 1024**2:
                        raise RuntimeError("Editor 실행 응답의 용량 한도를 초과했습니다.")
                    time.sleep(0.1)
            if cancelled():
                raise RuntimeError("Editor 작업이 취소되었습니다.")
            if (folder / "result.json").stat().st_size > MAX_WIRE_BYTES:
                raise RuntimeError("Editor 실행 응답의 용량 한도를 초과했습니다.")
            try:
                result = json.loads((folder / "result.json").read_bytes())
            except (ValueError, UnicodeError):
                inspected = subprocess.run(["docker", "inspect", name, "--format", "{{.State.OOMKilled}}"], capture_output=True, text=True, timeout=10)
                if inspected.stdout.strip() == "true":
                    result = {"status": "memory-limit", "cpu_ms": None, "wall_ms": None, "memory_kb": None, "exit_code": 137,
                              "stderr": "컨테이너 OOM으로 자원 계측을 완료하지 못했습니다.", "metrics_available": False}
                else:
                    raise RuntimeError("Editor 격리 실행 환경 오류: " + (folder / "error.txt").read_bytes()[:4000].decode("utf-8", "replace"))
            return validate_result(result, config)
        finally:
            try:
                try:
                    taskfs.close()
                except Exception as error:
                    reason = "editor_taskfs_cleanup_unconfirmed: " + type(error).__name__
                    quarantine(reason)
                    raise UnreapedEditorSandbox(reason) from error
            finally:
                if proc:
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)



def cleanup_editor_containers(node_name):
    """Remove this agent's orphaned runs after a crash, not other VM services."""
    import re
    try:
        result = subprocess.run(['docker', 'ps', '-aq', '--filter', 'label=zoj.editor.node='+node_name,
                                 '--filter', 'name=zoj-editor-task-'], capture_output=True, text=True, timeout=10)
        if result.returncode != 0:
            raise RuntimeError('owned editor container inventory unavailable')
        for identifier in result.stdout.split():
            if not re.fullmatch(r'[a-f0-9]{12,64}', identifier):
                raise RuntimeError('owned editor container inventory is invalid')
            remove_owned_editor_container(identifier)
        recover_registered_workspaces(settings.work_root)
    except (OSError, subprocess.SubprocessError, RuntimeError) as error:
        reason = 'editor_startup_cleanup_unconfirmed: '+type(error).__name__
        quarantine(reason)
        raise UnreapedEditorSandbox(reason) from error
