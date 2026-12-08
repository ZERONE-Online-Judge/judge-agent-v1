"""Run Editor tools in fixed, network-free containers on this judge VM."""
import hashlib
import fcntl
import io
import json
import os
import re
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import time
import math
import zipfile
import traceback
from contextlib import contextmanager, ExitStack
from concurrent.futures import ThreadPoolExecutor, as_completed, CancelledError
from threading import Event, Lock
from urllib.request import urlopen
from uuid import uuid4
from .editor_protocol import (PROTOCOL, BATCH_PROTOCOL, BATCH_RESULT_FORMAT,
    MAX_WIRE_BYTES, MAX_FILES_BYTES, unpack, validate_result, config as validate_config,
    batch_index, extract_batch_item, validate_batch_result, compiler_artifact_budget)
from .zip_safety import preflight_zip
from .memory_pool import MemoryPool, physical_budget_mib, WorkerUnhealthyError, quarantine, check_healthy
from .workspace_registry import WorkspaceRegistry
from .taskfs_docker import (DockerTaskFilesystem, recover_registered_workspaces, policy_fingerprint,
                           DISK_BYTES, OPAQUE_EXTRA_BYTES, inspect as taskfs_inspect)
from .object_urls import resolve_object_url
from .settings import settings
from .judge_catalog import CATALOG_ID, CATALOG_DIGEST, assert_assignment_profile, bundle_profile
from .cpu_pool import production_pool


class UnreapedEditorSandbox(WorkerUnhealthyError):
    pass


EDITOR_CREATE_RECORD = '.editor-create.json'


def _write_editor_create(folder, value, *, replace=False):
    destination = folder / EDITOR_CREATE_RECORD
    temporary = destination.with_name(destination.name + '.tmp') if replace else destination
    with os.fdopen(os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600), 'w') as out:
        json.dump(value, out, allow_nan=False);out.flush();os.fsync(out.fileno())
    if replace:
        os.replace(temporary, destination)
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _guard_editor_creates(work_root):
    """An unanswered create RPC may complete after its CLI or agent exits."""
    registry = WorkspaceRegistry(work_root)
    with registry._gate():
        for marker in registry.directory.glob('*.json'):
            folder = registry._record(marker)
            if not re.fullmatch('editor-task-[a-f0-9]{32}', folder.name):
                continue
            path = folder / EDITOR_CREATE_RECORD
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            except FileNotFoundError:
                continue
            with os.fdopen(fd, 'rb') as source:
                info = os.fstat(source.fileno())
                if not (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                        and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600 and 0 < info.st_size <= 16384):
                    raise RuntimeError('Editor create record is unsafe')
                body = source.read(16385);after = os.fstat(source.fileno());current = path.lstat()
                identity = lambda v:(v.st_dev,v.st_ino,v.st_mode,v.st_uid,v.st_nlink,v.st_size,v.st_mtime_ns,v.st_ctime_ns)
                if identity(info) != identity(after) or identity(info) != identity(current) or len(body) != info.st_size:
                    raise RuntimeError('Editor create record changed')
                value = json.loads(body)
            if (set(value) != {'version', 'state', 'name', 'image', 'labels', 'cid'}
                    or type(value['version']) is not int or value['version'] != 1 or value['state'] != 'confirmed'
                    or not isinstance(value['name'],str) or re.fullmatch('zoj-editor-task-[a-f0-9]{32}',value['name']) is None
                    or not isinstance(value['image'],str) or re.fullmatch('sha256:[a-f0-9]{64}',value['image']) is None
                    or not isinstance(value['labels'],dict) or value['labels'].get('zoj.editor.node') != settings.node_name
                    or value['labels'].get('zoj.taskfs.owner') != hashlib.sha256(str(folder).encode()).hexdigest()
                    or not isinstance(value['cid'], str) or re.fullmatch('[a-f0-9]{64}', value['cid']) is None):
                raise RuntimeError('Editor create response is unresolved')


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
        if verified_images and getattr(settings, "total_slots", 1) == 1:
            self.capabilities.append(BATCH_PROTOCOL)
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
        if job.get("task_type") == BATCH_PROTOCOL:
            return self._execute_batch(job, cancelled)
        return self._execute(job, cancelled)

    @staticmethod
    @contextmanager
    def _tool_cpu_lease(pool, cancelled):
        """Tools share existing actor locks, plus the exclusive guest control CPU.

        Only a single-slot tool assignment may use CPU0. The ordinary judge CPU
        pool and its Isolate box mappings are unchanged.
        """
        allowed = os.sched_getaffinity(0)
        choices = [(cpu, pool.lock_root / ("box-" + str(pool.base + pool.cpus.index(cpu)) + ".lock"))
                   for cpu in pool.cpus if cpu in allowed and 0 <= cpu <= 3]
        if 0 in allowed and 0 not in pool.cpus:
            choices.append((0, pool.lock_root / "editor-tool-control-cpu-0.lock"))
        if not choices:
            raise RuntimeError("Editor tool CPU pool is unavailable")
        while True:
            check_healthy()
            if cancelled():
                raise CancelledError("Editor tool CPU lease was cancelled")
            for cpu, path in choices:
                with path.open("a+b") as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    try:
                        yield cpu
                    finally:
                        fcntl.flock(lock, fcntl.LOCK_UN)
                    return
            time.sleep(.02)

    @staticmethod
    def _tool_batch_workers(cancelled, index):
        from .taskfs import RECOVERY_RESERVE_BYTES, TaskFSCapacityError, _extra_reservations
        result_bytes = sum(entry["payload"]["config"]["output_bytes"] + (
            compiler_artifact_budget(entry["payload"]["config"]["compile_language"])
            if entry["payload"]["config"]["compile_language"] is not None else 32 * 1024**2
        ) for entry in index["items"])
        # Completed result spools outlive their child's opaque reservation.
        # Match transport's base64/framing bound; input spools are already on disk.
        retained = min(MAX_WIRE_BYTES, (result_bytes + 2)//3*4 + len(index["items"])*32*1024**2)
        registry = WorkspaceRegistry(settings.work_root / '.taskfs')
        with registry._open_lock('allocation.lock') as lock:
            while True:
                check_healthy()
                if cancelled():
                    raise CancelledError('Editor disk admission was cancelled')
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(.02)
            try:
                before = os.fstatvfs(lock.fileno())
                claimed = _extra_reservations(registry.root)
                after = os.fstatvfs(lock.fileno())
                available = min(before.f_bavail * before.f_frsize, after.f_bavail * after.f_frsize)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
        workers = min(4, (available - RECOVERY_RESERVE_BYTES - claimed - retained) // (DISK_BYTES + OPAQUE_EXTRA_BYTES))
        if workers < 1:
            raise TaskFSCapacityError('Editor tool batch disk capacity is unavailable')
        # This snapshot only bounds the wave. Canonical create rechecks the
        # same recovery/opaque reservation under this same allocation lock.
        return workers

    def _execute_batch(self, job, cancelled):
        assert_assignment_profile(job)
        if (job["runtime_profile_id"] != bundle_profile("editor-" + job["runtime"] + "-v2")["runtime_profile_id"]
                or BATCH_PROTOCOL not in self.capabilities or getattr(settings, "total_slots", None) != 1):
            raise RuntimeError("Editor tool batch is unavailable")
        target = resolve_object_url(job["input_url"], settings.internal_api_base_url, os.getenv("JUDGE_OBJECT_URL_ORIGINS", ""))
        if cancelled():
            raise CancelledError("Editor tool batch was cancelled")
        settings.work_root.mkdir(parents=True, exist_ok=True)
        with ExitStack() as resources:
            archive = resources.enter_context(tempfile.TemporaryFile(dir=settings.work_root))
            digest, size = hashlib.sha256(), 0
            with urlopen(target, timeout=settings.object_read_timeout_seconds) as response:
                while True:
                    if cancelled():
                        raise CancelledError("Editor tool batch was cancelled")
                    chunk = response.read(1024**2)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_WIRE_BYTES:
                        raise ValueError("Tool batch archive exceeds limit")
                    digest.update(chunk)
                    archive.write(chunk)
            if digest.hexdigest() != job["input_sha256"]:
                raise ValueError("Tool batch archive integrity mismatch")
            index = batch_index(archive)
            if (index["operation_id"] != job["submission"]["submission_id"]
                    or index["runtime"] != job["runtime"]
                    or any(index[k] != job[k] for k in ("catalog_id", "catalog_digest", "runtime_profile_id"))):
                raise ValueError("Tool batch assignment mismatch")
            # Streaming split is single-threaded: no shared seek position is
            # read concurrently, and no uploaded file/base64 is materialized.
            sources, outputs = [], []
            stop = Event()
            def stopped():
                return stop.is_set() or cancelled()
            def check():
                if stopped():
                    raise CancelledError("Editor tool batch was cancelled")
            for entry in index["items"]:
                source = resources.enter_context(tempfile.TemporaryFile(dir=settings.work_root))
                extract_batch_item(archive, entry, source, check)
                sources.append(source)
                outputs.append(resources.enter_context(tempfile.TemporaryFile(dir=settings.work_root)))
            memory = MemoryPool(settings.work_root / "memory-leases", physical_budget_mib(settings.memory_budget_mb))
            pool = production_pool(settings)
            if pool is None:
                raise RuntimeError("Editor tool CPU pool is unavailable")
            failures, guard = [], Lock()
            def child(number):
                payload = result = None
                try:
                    source, output = sources[number], outputs[number]
                    required = self._memory_requirement(source)
                    # Preserve the exact v1 weighted formula and acquire it
                    # before decoding or taking a singleton CPU lease.
                    with memory.stage(required, cancelled=stopped):
                        check()
                        source.seek(0)
                        payload = unpack(source.read())
                        with self._tool_cpu_lease(pool, stopped) as cpu:
                            result = self._run_payload(payload, stopped, cpu)
                        validate_result(result, payload["config"])
                        # Do not retain completed base64 results while another
                        # child waits for memory. Serialize under this lease.
                        text = io.TextIOWrapper(output, encoding="utf-8")
                        try:
                            json.dump(result, text, allow_nan=False)
                            text.flush()
                        finally:
                            text.detach()
                        if output.tell() > MAX_WIRE_BYTES:
                            raise ValueError("Tool result exceeds limit")
                        del result, payload
                    return number
                except BaseException as error:
                    # A Future otherwise retains decoder/sandbox tracebacks
                    # and their base64 buffers after this child's lease ends.
                    if isinstance(payload, dict):
                        payload.get("files", {}).clear()
                    if isinstance(result, dict):
                        result.clear()
                    traceback.clear_frames(error.__traceback__)
                    payload = result = None
                    with guard:
                        failures.append(error.with_traceback(None))
                    stop.set()
                    raise
            with ThreadPoolExecutor(max_workers=self._tool_batch_workers(stopped, index), thread_name_prefix="editor-tool") as workers:
                try:
                    pending = [workers.submit(child, i) for i in range(len(sources))]
                    for future in as_completed(pending):
                        try:
                            future.result()
                        except BaseException:
                            stop.set()
                except BaseException:
                    stop.set()
                    raise
            if failures:
                # An uncertain external cleanup must quarantine the node even
                # when cancellation of a sibling finished first.
                raise next((e for e in failures if isinstance(e, WorkerUnhealthyError)), failures[0])
            check()
            sizes = [output.tell() for output in outputs]
            if sum(sizes) > MAX_WIRE_BYTES:
                raise ValueError("Tool batch result exceeds limit")
            # All children have exited and their workspaces are closed. Cover
            # result bytes/strings/encoding before reading the disk spools.
            result_mb = 1024 + math.ceil(3 * sum(sizes) / 1024**2)
            with memory.stage(result_mb, cancelled=stopped):
                result = {"format": BATCH_RESULT_FORMAT, "operation_id": index["operation_id"], "items": []}
                for entry, output in zip(index["items"], outputs):
                    check()
                    output.seek(0)
                    result["items"].append({"operation_id": entry["payload"]["operation_id"],
                        "tool_kind": entry["tool_kind"], "result": json.load(output)})
                return validate_batch_result(result, index)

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
                if (not list(folder.glob(".taskfs-*.json"))
                        and not (folder / EDITOR_CREATE_RECORD).exists()
                        and not (folder / EDITOR_CREATE_RECORD).is_symlink()):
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
        args = ["docker", "create", "-i", "--init", "--name", name,
                *(part for key, value in taskfs.labels.items() for part in ("--label", key+"="+value)),
                "--network=none", "--read-only", "--cap-drop=ALL",
                "--cap-add=SETUID", "--cap-add=SETGID", "--cap-add=CHOWN", "--cap-add=KILL", "--cap-add=DAC_OVERRIDE",
                "--security-opt=no-new-privileges", "--pids-limit=128", "--cpus=1",
                f"--memory={config['memory_mb'] + overhead_mb}m", f"--memory-swap={config['memory_mb'] + overhead_mb}m",
                "--ulimit", ("nofile=1024:1024" if config.get("compile_language") == "csharp" else "nofile=256:256"), "--ulimit", "core=0:0"]
        if cpu is not None:
            args.insert(2, f"--cpuset-cpus={cpu}")
        proc = None
        create_unknown = False
        try:
            def check():
                if cancelled():
                    raise RuntimeError("Editor 작업이 취소되었습니다.")
            taskfs.open(check)
            check()
            args.extend([*taskfs.runtime_mounts(), "--workdir=/work", self.images[payload["runtime"]]])
            with (folder / "input.json").open("w", encoding="utf-8") as stream:
                json.dump({"config": config, "files": payload["files"], **{key: payload[key] for key in ("catalog_id", "catalog_digest", "runtime_profile_id")}}, stream)
            # The child reads its private spool; release parent base64 inputs
            # before child execution and result decoding can overlap them.
            payload["files"].clear()
            check()
            record = dict(version=1, state='pending', name=name, image=self.images[payload['runtime']],
                          labels=taskfs.labels, cid=None)
            _write_editor_create(folder, record)
            create_unknown = True
            created = subprocess.run(args, capture_output=True, text=True, timeout=30)
            cid = created.stdout.strip()
            if created.returncode != 0 or re.fullmatch('[a-f0-9]{64}', cid) is None:
                raise RuntimeError('Editor create response is unconfirmed')
            item = taskfs_inspect('container', cid)
            host = (item or {}).get('HostConfig', {})
            mounts = (item or {}).get('Mounts', [])
            if (item is None or item.get('Id') != cid or item.get('Name') != '/' + name
                    or item.get('Image') != self.images[payload['runtime']]
                    or not all((item.get('Config', {}).get('Labels') or {}).get(k) == v for k, v in taskfs.labels.items())
                    or item.get('State', {}).get('Running') is not False or item.get('State', {}).get('Pid') != 0
                    or item.get('State', {}).get('Status') != 'created'
                    or host.get('NetworkMode') != 'none' or host.get('ReadonlyRootfs') is not True
                    or host.get('Privileged') is not False or host.get('NanoCpus') != 10**9
                    or host.get('Memory') != (config['memory_mb'] + overhead_mb) * 1024**2
                    or host.get('MemorySwap') != host.get('Memory') or host.get('PidsLimit') != 128
                    or host.get('CpusetCpus') != (str(cpu) if cpu is not None else '')
                    or len(mounts) != 3 or {m.get('Destination') for m in mounts} != {'/work', '/streams', '/control'}
                    or any(m.get('Type') != 'volume' or m.get('RW') is not True for m in mounts)
                    or len({m.get('Name') for m in mounts}) != 2
                    or {m.get('Name') for m in mounts if m.get('Destination') in {'/work', '/streams'}} != {taskfs.value['volume']}):
                raise RuntimeError('Editor created container identity is unconfirmed')
            create_unknown = False
            _write_editor_create(folder, {**record, 'state':'confirmed', 'cid':cid}, replace=True)
            check()
            with (folder / "input.json").open("rb") as inp, (folder / "result.json").open("wb") as out, (folder / "error.txt").open("wb") as err:
                proc = subprocess.Popen(['docker', 'start', '-a', '-i', cid], stdin=inp, stdout=out, stderr=err)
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
                    if create_unknown:
                        reason = 'editor_create_response_unconfirmed'
                        quarantine(reason)
                        raise UnreapedEditorSandbox(reason)
                    taskfs.close()
                    (folder / EDITOR_CREATE_RECORD).unlink(missing_ok=True)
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
        _guard_editor_creates(settings.work_root)
        result = subprocess.run(['docker', 'ps', '-aq', '--filter', 'label=zoj.editor.node='+node_name,
                                 '--filter', 'name=zoj-editor-task-'], capture_output=True, text=True, timeout=10)
        if result.returncode != 0:
            raise RuntimeError('owned editor container inventory unavailable')
        for identifier in result.stdout.split():
            if not re.fullmatch(r'[a-f0-9]{12,64}', identifier):
                raise RuntimeError('owned editor container inventory is invalid')
            remove_owned_editor_container(identifier)
        recover_registered_workspaces(settings.work_root)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, TypeError, KeyError) as error:
        reason = 'editor_startup_cleanup_unconfirmed: '+type(error).__name__
        quarantine(reason)
        raise UnreapedEditorSandbox(reason) from error
