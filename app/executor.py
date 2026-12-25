from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
import base64
import copy
import codecs
from concurrent.futures import CancelledError, FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
import gzip
import fcntl
import itertools
import io
import json
import math
import os
import re
import signal
import sys
import stat
import shutil
import subprocess
import tempfile
import time
import hashlib
from urllib.request import urlopen
from urllib.parse import urlsplit
from collections.abc import Callable

from app.settings import DEFAULT_OUTPUT_LIMIT_BYTES, settings
from app.operator_cases import CaseLog, Stream, record_streams
from app.cpu_pool import production_pool
from app import interactive, performance, standard_tokens
from app.checker_cache import CheckerCache
from app.memory_pool import (MemoryPool, physical_budget_mib, check_healthy,
    quarantine, WorkerUnhealthyError, ResourceCapacityError)
from app.workspace_registry import WorkspaceRegistry
from app.taskfs import TaskFilesystem, TaskFSError, TaskFSCapacityError, TaskFSCleanupError
from app.taskfs_native import stage_tree, export_compiler_artifacts, CompilerArtifactLimit, native_shm_bytes
from app.native_taskfs_pool import NativeTaskFSPool
from contextlib import ExitStack, contextmanager, nullcontext
from app.runtime_policy import (JAVA, JAVAC, PYTHON, jvm_heap_mb, with_runtime_limits,
    compilation_plan, prepare_compiler_files, execution_environment, compiler_artifact_allowed, python_bytecode_ready, compiler_workspace)
from app.judge_catalog import CATALOG_ID, CATALOG_DIGEST, TIME, MEMORY, assert_assignment_profile, profile_for_language, runtime_profile_id
from app.object_urls import resolve_object_url
from app.object_http import ObjectReadPool, configured_origins
from app.process_wait import ProcessExitWaiter, redirected_streams, run_redirected
from app.native_file_io import BlankReservations, NativeCaseFiles, eligible as native_file_eligible


class UnreapedNativeSandbox(WorkerUnhealthyError):
    pass


def cleanup_isolate_box(box_id: int, *, timeout_seconds: float = 5) -> None:
    """Confirm cleanup of the exact box used by this trusted invocation.

    Startup callers enumerate only the configured owned range. There is no
    guessed-path absence fallback: an unknown Isolate state stops admission.
    """
    reason = None
    try:
        result = run_redirected(
            ["/usr/bin/isolate", "--cg", f"--box-id={box_id}", "--cleanup"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=timeout_seconds, check=False,
            enabled=settings.native_pidfd_wait,
        )
        if result.returncode == 0:
            return
        reason = f"isolate_cleanup_unconfirmed: box={box_id} exit={result.returncode}"
    except Exception as error:
        reason = f"isolate_cleanup_unconfirmed: box={box_id} {type(error).__name__}"
    quarantine(reason)  # Must happen before CPU/memory context managers exit.
    raise UnreapedNativeSandbox(reason)


_isolate_box_counter = itertools.count()
_sigxfsz = getattr(signal, "SIGXFSZ", None)
FULL_VERIFICATION = "editor-judge-full-v1"
ZOJ_FULL_VERIFICATION = "zoj-judge-full-v1"
ZOJ_SUBTASKS = "zoj-judge-subtasks-v1"
CPU_TLE_CONFIRMATION_WINDOW_SECONDS = 0.090
REFERENCE_OUTPUT = "editor-reference-output-v1"
REFERENCE_BATCH = "editor-reference-batch-v1"
REFERENCE_BATCH_CAPACITY = "reference_batch_capacity_unavailable"
MAX_REFERENCE_OUTPUT_BYTES = DEFAULT_OUTPUT_LIMIT_BYTES
MAX_CASE_OUTPUT_BYTES = 256 * 1024
MAX_RUN_OUTPUT_BYTES = 16 * 1024 * 1024
# Keep the beginning, including the source line and caret, even for a cascade
# of diagnostics. Bound the entire sample run independently of judged output.
SAMPLE_CONSOLE_BYTES = 1024 * 1024
SAMPLE_TRUNCATED = "\n[콘솔 출력 한도 초과로 이후 내용을 생략했습니다.]"


def sample_console(job):
    submission = job.get("submission", {})
    return (job.get("collect_all_results") is True
            and submission.get("submission_kind") == "operator_test"
            and str(submission.get("submission_id", "")).startswith("sample-"))


def console_prefix(text, limit):
    raw = text[:limit + 1].encode("utf-8", "replace")
    if len(raw) > limit:
        return raw[:limit].decode("utf-8", "ignore") + SAMPLE_TRUNCATED
    return text
# Include source/host/checker files and both inner ext4/backing page caches;
# bounded Python chunks/previews have a separate conservative allowance.
# This is an admission estimate, never a promise that old clean cache vanished.
NATIVE_FILE_OUTPUT_CACHE_COPIES = 12
NATIVE_PARTICIPANT_CACHE_COPIES = 7
NATIVE_FILE_OUTPUT_HEAP_BYTES = 64 * 1024**2


class _CasePreparation(Enum):
    LEGACY_FALLBACK = 'legacy_fallback'


@dataclass(frozen=True)
class _PreparedNativeCase:
    owner: NativeCaseFiles
    input_text: str
    expected_text: str
    normalized_input: str


# Whole-suite JSON is only a small-input optimization. Larger valid testcase
# files stay in object storage and are fetched separately for each live case.
MAX_INLINE_BUNDLE_BYTES = 8 * 1024 * 1024


def reference_output_batch(job):
    cases = job.get("testcases")
    return (job.get("reference_output_batch") is True
            and job.get("reference_output") is True and job.get("collect_all_results") is True
            and job.get("submission", {}).get("submission_kind") == "editor_verification"
            and isinstance(cases, list) and 1 <= len(cases) <= 4
            and all(isinstance(case, dict) and type(case.get("display_order")) is int
                    and case["display_order"] > 0 for case in cases)
            and len({case["display_order"] for case in cases}) == len(cases))


class ReferenceBatchCapacityError(ResourceCapacityError):
    pass


def reference_output(job):
    return (job.get("reference_output") is True
            and job.get("collect_all_results") is True
            and job.get("submission", {}).get("submission_kind") == "editor_verification"
            and (len(job.get("testcases", [])) == 1 or reference_output_batch(job)))


_LANGUAGE_TIME_LIMIT_ADJUSTMENTS = TIME
_LANGUAGE_MEMORY_LIMIT_ADJUSTMENTS = MEMORY


@dataclass(frozen=True)
class ExecutionResult:
    status: str
    message: str | None = None
    failed_testcase_order: int | None = None
    runtime_ms: int | None = None
    memory_kb: int | None = None
    testcase_results: list[dict] | None = None
    operator_cases: list[dict] | None = None


@dataclass(frozen=True)
class PreparedChecker:
    command: list[str]
    cwd: Path
    cached_binary: Path | None = None
    language: str = "cpp17"
    standard_tokens: bool = False


@dataclass(frozen=True)
class ExecutionTiming:
    cpu_seconds: float | None = None
    wall_seconds: float | None = None
    cpu_limit_seconds: float | None = None
    wall_limit_seconds: float | None = None
    timeout_origin: str | None = None
    source: str = "isolate"
    status: str | None = None


@dataclass(frozen=True)
class TestcaseRunResult:
    order: int
    result: ExecutionResult
    timing: ExecutionTiming | None = None
    attempts: int = 1
    retry_reason: str | None = None
    guest_cpu: int | None = None
    isolate_box_id: int | None = None
    initial_attempt: TestcaseRunResult | None = None
    confirmation_affinity: str | None = None


ProgressCallback = Callable[..., None]


class JudgeExecutor:
    def __init__(
        self,
        work_root: Path | None = None,
        sandbox_mode: str | None = None,
        checker_sandbox_mode: str | None = None,
        output_limit_bytes: int | None = None,
        testcase_parallelism: int | None = None,
    ) -> None:
        self.cpu_pool = production_pool(settings) if (sandbox_mode or settings.sandbox_mode) == "isolate" else None
        if self.cpu_pool:
            self.cpu_pool.configure_isolate("/etc/isolate")
        self.work_root = work_root or settings.work_root
        self.sandbox_mode = sandbox_mode or settings.sandbox_mode
        self.checker_sandbox_mode = checker_sandbox_mode or sandbox_mode or settings.checker_sandbox_mode
        self.output_limit_bytes = output_limit_bytes or settings.output_limit_bytes
        self.testcase_parallelism = max(1, testcase_parallelism or settings.testcase_parallelism)
        self.checker_cache_root = self.work_root / "checker-cache" / "v2"
        self.work_root.mkdir(parents=True, exist_ok=True)
        self.checker_cache_root.mkdir(parents=True, exist_ok=True)
        self.checker_cache = CheckerCache(self.checker_cache_root,
            max_bytes=settings.checker_cache_max_bytes,
            max_entries=settings.checker_cache_max_entries,
            idle_seconds=settings.checker_cache_idle_seconds)

    @contextmanager
    def reference_batch(self, job, cancelled=None):
        """Retain all reference output through reporting, beside case leases.

        The authenticated reference flag never changes participant judging.
        A batch still compiles once and uses the original case scheduler,
        drain/confirmation, arena bounds and per-case memory calculation.
        """
        if (not reference_output_batch(job) or self.sandbox_mode != "isolate"
                or getattr(settings, "total_slots", None) != 1 or job.get("task_type") is not None):
            raise ValueError("invalid_reference_batch")
        count = len(job["testcases"])
        raw_bytes = count * MAX_REFERENCE_OUTPUT_BYTES
        base64_bytes = count * ((MAX_REFERENCE_OUTPUT_BYTES + 2) // 3 * 4)
        retention_mb = 256 + math.ceil((raw_bytes + 3 * base64_bytes) / 1024**2)
        pool = MemoryPool(self.work_root / "memory-leases", physical_budget_mib(settings.memory_budget_mb))
        retained_units = math.ceil(retention_mb / pool.quantum_mib)
        if retained_units > pool.units:
            raise ReferenceBatchCapacityError(REFERENCE_BATCH_CAPACITY)
        runner = copy.copy(self)
        if cancelled is not None:
            runner._cancelled = cancelled
        original_stage = runner._memory_stage
        def stage(required_mib):
            # A request can fit the global pool but never fit beside this
            # retained-output lease. Reject it instead of waiting forever;
            # Editor can split to smaller batches or the original singleton.
            if math.ceil(required_mib / pool.quantum_mib) + retained_units > pool.units:
                raise ReferenceBatchCapacityError(REFERENCE_BATCH_CAPACITY)
            return original_stage(required_mib)
        runner._memory_stage = stage
        with pool.lease(retention_mb, cancelled=cancelled):
            yield runner

    def judge(self, job: dict, progress: ProgressCallback | None = None, case_progress=None, cancelled=None) -> ExecutionResult:
        if job.get('disk_bundle'):
            from .prepared_io import bundle_reader
            runner = copy.copy(self)
            if cancelled is not None:
                runner._cancelled = cancelled
            with bundle_reader(runner, job) as ready:
                clean = {**job}
                clean.pop('disk_bundle', None)
                if getattr(ready,'_prepared_bundle_reader',None) is not None:
                    clean.pop('bundle_url',None)
                return ready.judge(clean, progress, case_progress, cancelled)
        # A pool belongs to one assignment, including all parallel case
        # workers and bundle/checker reads. No account/lease survives finally.
        if os.getenv("JUDGE_OBJECT_HTTP_REUSE", "false").lower() == "true":
            runner = copy.copy(self)
            if cancelled is not None:
                runner._cancelled = cancelled
            allowed = configured_origins(settings.internal_api_base_url,
                os.getenv("JUDGE_OBJECT_URL_ORIGINS", ""),
                os.getenv("JUDGE_OBJECT_HTTP_ALLOWED_ORIGINS", ""))
            with ObjectReadPool(allowed, cancelled=cancelled) as pool:
                runner._object_http_pool = pool
                return runner._judge(job, progress, case_progress, cancelled)
        return self._judge(job, progress, case_progress, cancelled)

    def _measure(self, key):
        tracker = getattr(self, "_performance", None)
        return tracker.measure(key) if tracker else nullcontext()

    def _judge(self, job: dict, progress: ProgressCallback | None = None, case_progress=None, cancelled=None) -> ExecutionResult:
        # One executor serves multiple jobs. Cancellation belongs to this job,
        # including its compiler/checker and parallel testcase worker threads.
        if cancelled is not None:
            self = copy.copy(self)
            self._cancelled = cancelled
        self._check_cancelled()
        try:
            assert_assignment_profile(job)
        except (ValueError, KeyError, TypeError):
            return ExecutionResult("system_error", "runtime_profile_mismatch")
        submission = job["submission"]
        if sample_console(job):
            self = copy.copy(self)
            self._sample_console = True
        language = submission["language"]
        source_code = submission["source_code"]
        started_at = time.monotonic()
        job_id = str(job.get("judge_job_id") or "-")
        print(
            f"[judge-agent] job={job_id} stage=hydrate:start language={language} "
            f"initial_testcases={len(job.get('testcases') or [])} bundle_url={bool(job.get('bundle_url'))}",
            flush=True,
        )
        self._hydrate_job_bundle(job)
        if getattr(self, "_performance", None):
            # Includes assignment bundle lookup/download before _judge.
            self._performance.totals['hydrate'] = time.monotonic_ns() - self._performance.start
        print(
            f"[judge-agent] job={job_id} stage=hydrate:done elapsed={time.monotonic() - started_at:.3f}s "
            f"testcases={len(job.get('testcases') or [])}",
            flush=True,
        )
        # Bare local execution remains supported, but an assigned test-based
        # job must never turn an empty suite into a successful stdin run.
        if not job.get("testcases") and (
            "testcases" in job or job.get("bundle_url") or submission.get("submission_kind")
        ):
            return ExecutionResult("system_error", "채점할 활성 테스트가 없습니다. 테스트 케이스를 등록하고 활성화한 뒤 다시 요청해 주세요.")
        job_dir = self.work_root / job["judge_job_id"]
        with WorkspaceRegistry(self.work_root).lease(job_dir, "native"):
            if job_dir.exists():
                shutil.rmtree(job_dir)
            job_dir.mkdir(parents=True)
            cleanup_workspace = True

            try:
                testcase_total = len(job.get("testcases") or []) or None
                if progress:
                    progress("preparing", 0 if testcase_total is not None else None, testcase_total)
                prepare_started_at = time.monotonic()
                with self._measure('compile'):
                    prepared = self._prepare_command(job_dir, language, source_code)
                print(
                    f"[judge-agent] job={job_id} stage=prepare:done elapsed={time.monotonic() - prepare_started_at:.3f}s",
                    flush=True,
                )
                if isinstance(prepared, ExecutionResult):
                    return prepared
                testcases = job.get("testcases") or []
                if testcases:
                    source_hash = hashlib.sha256(source_code.encode("utf-8")).hexdigest()
                    capture = CaseLog(len(testcases)) if job.get("operator_capture") is True else None
                    if capture is not None:
                        job = {**job, "_operator_log": capture}
                    with self._measure('suite'):
                        result = self._run_testcases(prepared, job_dir, job, testcases, source_hash, progress, case_progress)
                    if capture is not None and capture.cases:
                        result = replace(result, operator_cases=capture.cases)
                else:
                    result = self._run_final(prepared, job_dir, job)
                print(
                    f"[judge-agent] job={job_id} stage=judge:done status={result.status} elapsed={time.monotonic() - started_at:.3f}s",
                    flush=True,
                )
                return result
            except WorkerUnhealthyError:
                # An unknown sandbox may still reference this directory. Keep
                # its registry marker for confirmed cleanup on restart.
                cleanup_workspace = False
                raise
            finally:
                cleanup_started_at = time.monotonic()
                if cleanup_workspace:
                    self._remove_tree(job_dir)
                print(
                    f"[judge-agent] job={job_id} stage=cleanup:{'done' if cleanup_workspace else 'deferred'} "
                    f"elapsed={time.monotonic() - cleanup_started_at:.3f}s",
                    flush=True,
                )

    def _hydrate_job_bundle(self, job: dict) -> None:
        testcases = job.get("testcases") or []
        if testcases and all(
            isinstance(testcase.get("input_text"), str) and isinstance(testcase.get("output_text"), str)
            for testcase in testcases
        ):
            return
        bundle_url = job.get("bundle_url")
        if not isinstance(bundle_url, str) or not bundle_url:
            return
        try:
            raw = self._read_object_bytes(bundle_url, "", timeout=settings.object_read_timeout_seconds,
                                          max_bytes=MAX_INLINE_BUNDLE_BYTES)
            if raw[:2] == b"\x1f\x8b":
                with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
                    raw = stream.read(MAX_INLINE_BUNDLE_BYTES + 1)
            if len(raw) > MAX_INLINE_BUNDLE_BYTES:
                raise ValueError("inline bundle exceeds memory budget")
            self._check_cancelled()
            payload = json.loads(raw)
            assert_assignment_profile(job)
            if (payload.get("catalog_id") != CATALOG_ID
                    or payload.get("catalog_digest") != CATALOG_DIGEST
                    or ("runtime_profile_id" in payload
                        and payload["runtime_profile_id"] != job["runtime_profile_id"])):
                raise ValueError("optional bundle runtime profile is stale")
            for field, keys in (("problem", ("problem_id",)), ("testcase_set", ("testcase_set_id", "version"))):
                if isinstance(job.get(field), dict) and isinstance(payload.get(field), dict):
                    if any(job[field].get(key) != payload[field].get(key) for key in keys if job[field].get(key) is not None):
                        raise ValueError("optional bundle problem version differs")
            # Validate the whole optimization before publishing any replacement.
            # Original signed URLs/storage keys remain authoritative and intact.
            cases = self._bundle_testcases(testcases, payload.get("testcases"))
            assets = (self._bundle_package_files(job.get("package_files") or [], payload["package_files"])
                      if "package_files" in payload else job.get("package_files") or [])
            job["testcases"] = cases
            if "package_files" in payload:
                job["package_files"] = assets
        except CancelledError:
            raise
        except Exception as error:
            # fall back to per-object flow
            print(f"[judge-agent] bundle hydrate skipped: {type(error).__name__}", flush=True)
            return

    @staticmethod
    def _bundle_testcases(original, bundled):
        if not isinstance(bundled, list) or len(original) != len(bundled):
            raise ValueError("optional bundle testcase set differs")
        if len({case.get("display_order") for case in original}) != len(original):
            raise ValueError("original testcase identity is duplicated")
        current = {}
        for case in bundled:
            order = case.get("display_order")
            if type(order) is not int or order < 1 or order in current:
                raise ValueError("optional bundle testcase identity is invalid")
            current[order] = case
        merged = []
        for case in original:
            item = current.get(case.get("display_order"))
            if item is None:
                raise ValueError("optional bundle testcase is missing")
            for key in ("testcase_id", "testcase_set_id", "input_storage_key", "output_storage_key"):
                if case.get(key) is not None and item.get(key) != case[key]:
                    raise ValueError("optional bundle testcase reference differs")
            for key in ("time_limit_ms_override", "memory_limit_mb_override"):
                if case.get(key) != item.get(key):
                    raise ValueError("optional bundle testcase limits differ")
            for field in ("input_text", "output_text"):
                if not isinstance(item.get(field), str) or (isinstance(case.get(field), str) and case[field] != item[field]):
                    raise ValueError("optional bundle testcase bytes differ")
            merged.append({**case, "input_text": item["input_text"], "output_text": item["output_text"]})
        return merged

    @staticmethod
    def _bundle_package_files(original, bundled):
        if not isinstance(bundled, list) or len(original) != len(bundled):
            raise ValueError("optional bundle package file set differs")
        def identity(item):
            reference = item.get("storage_key") or item.get("asset_id") or item.get("sha256")
            if not isinstance(reference, str) or not reference or not isinstance(item.get("role"), str):
                raise ValueError("optional bundle asset identity is invalid")
            return item["role"], reference
        current = {}
        for item in bundled:
            key = identity(item)
            if key in current:
                raise ValueError("optional bundle asset identity is duplicated")
            current[key] = item
        merged = []
        for asset in original:
            item = current.get(identity(asset))
            if item is None:
                raise ValueError("optional bundle asset is missing")
            for key in ("asset_id", "original_filename", "sha256", "version", "version_hash"):
                if asset.get(key) is not None and item.get(key) != asset[key]:
                    raise ValueError("optional bundle asset reference differs")
            if asset["role"] in {"checker", "interactor"}:
                for value in (asset, item):
                    language = value.get("source_language")
                    if not language or value.get("runtime_profile_id") != runtime_profile_id(language):
                        raise ValueError("optional bundle checker is not profile-pinned")
                if (item["source_language"], item["runtime_profile_id"]) != (asset["source_language"], asset["runtime_profile_id"]):
                    raise ValueError("optional bundle checker profile differs")
            content = base64.b64decode(item["inline_bytes_b64"], validate=True)
            if asset.get("sha256") and hashlib.sha256(content).hexdigest() != asset["sha256"]:
                raise ValueError("optional bundle asset checksum differs")
            merged.append({**asset, "inline_bytes_b64": item["inline_bytes_b64"]})
        return merged

    def _prepare_command(self, job_dir: Path, language: str, source_code: str) -> list[str] | ExecutionResult:
        self._check_cancelled()
        try:
            plan = compilation_plan(language, job_dir, output_name="main")
        except ValueError:
            return ExecutionResult("system_error", "unsupported_runtime_profile")
        plan.source.write_text(source_code, encoding="utf-8")
        prepare_compiler_files(plan)
        if plan.compile:
            with compiler_workspace(plan):
                compiled = self._run_compiler(plan.compile, job_dir, environment=plan.environment,
                                              timeout_seconds=plan.timeout_seconds, artifact_plan=plan)
            if getattr(compiled, "execution_error", None):
                return ExecutionResult("system_error", compiled.execution_error)
            if compiled.returncode != 0 or not python_bytecode_ready(language, job_dir, plan.source.name):
                return ExecutionResult("compile_error", self._compiler_message(
                    compiled, sample=getattr(self, "_sample_console", False)) or "Python bytecode was not produced")
        return plan.run

    @staticmethod
    def _compiler_message(completed, *, sample=False):
        if sample:
            streams = [value for value in (completed.stderr, completed.stdout) if value]
            message = "\n".join(streams)
            return console_prefix(re.sub(r"[\ud800-\udfff]", "\ufffd", message), SAMPLE_CONSOLE_BYTES)
        streams = [str(value).strip() for value in (completed.stderr, completed.stdout) if value and str(value).strip()]
        limit = 4000 if len(streams) == 1 else 1999
        message = "\n".join(value[-limit:] for value in streams)
        return re.sub(r"[\ud800-\udfff]", "\ufffd", message)

    def _run_compiler(self, command: list[str], cwd: Path, *, environment=None, timeout_seconds=120, artifact_plan=None) -> subprocess.CompletedProcess[str]:
        # Compiler input is untrusted too (e.g. absolute #include / .incbin).
        # Only this compilation directory is writable inside the sandbox.
        original_mode = stat.S_IMODE(cwd.stat().st_mode)
        if self.sandbox_mode == "isolate":
            cwd.chmod(original_mode | 0o777)
        try:
            with self._memory_stage(2048 + 512):
                diagnostic_runner = copy.copy(self)
                diagnostic_runner.text_capture_limit_bytes = 16 * 1024
                diagnostic_runner.text_capture_tail = True
                if getattr(self, "_sample_console", False):
                    diagnostic_runner.text_capture_limit_bytes = SAMPLE_CONSOLE_BYTES + 1
                    diagnostic_runner.text_capture_tail = False
                diagnostic_runner._compiler_plan = artifact_plan
                return diagnostic_runner._run_command(command, cwd, timeout_seconds=timeout_seconds, memory_limit_mb=2048, environment=environment)
        finally:
            cwd.chmod(original_mode)

    def _run_final(self, command: list[str], job_dir: Path, job: dict) -> ExecutionResult:
        completed = self._run_command(
            command,
            job_dir,
            timeout_seconds=self._problem_time_limit_seconds(job),
            stdin="",
            memory_limit_mb=self._problem_memory_limit_mb(job),
            environment=execution_environment(job["submission"]["language"], job_dir),
        )
        if getattr(completed, "execution_error", None):
            return self._execution_result("system_error", completed.execution_error, completed=completed)
        if completed.returncode == 0:
            return self._execution_result("accepted", None, completed=completed)
        if completed.returncode == 124:
            return self._execution_result("time_limit_exceeded", "time limit exceeded", completed=completed)
        if getattr(completed, "output_limit_exceeded", False):
            return self._execution_result("output_limit_exceeded", "output limit exceeded", completed=completed)
        if self._is_memory_limit_result(completed):
            return self._execution_result("memory_limit_exceeded", "memory limit exceeded", completed=completed)
        return self._execution_result("runtime_error", completed.stderr[-4000:] or completed.stdout[-4000:], completed=completed)

    def _run_testcases(
        self,
        command: list[str],
        job_dir: Path,
        job: dict,
        testcases: list[dict],
        source_hash: str,
        progress: ProgressCallback | None = None,
        case_progress=None,
    ) -> ExecutionResult:
        if not (getattr(settings, "native_taskfs_reuse", False) and self.sandbox_mode == "isolate"):
            return self._run_testcases_impl(command, job_dir, job, testcases, source_hash,
                                            progress, case_progress)
        # The compiler and checker builder retain their original fresh arenas.
        # Only this job's runtime invocations may share a finite backing disk;
        # each still gets a fresh directory, shm, Isolate and measured limits.
        runner = copy.copy(self)
        cpu_arenas = len(self.cpu_pool.cpus) if getattr(self, "cpu_pool", None) is not None else 2
        with NativeTaskFSPool(self.work_root / ".taskfs",
                             max_arenas=2 if self._interactors(job) else min(3, self.testcase_parallelism, max(1, len(testcases)), max(1, cpu_arenas)),
                             kernel_probes=getattr(settings, "native_taskfs_kernel_probes", False),
                             shm_journal=getattr(settings, "native_taskfs_shm_journal", False),
                             cancelled=getattr(self, "_cancelled", None)) as pool:
            runner._native_taskfs_pool = pool
            with BlankReservations(testcases) as blanks:
                runner._blanks = blanks
                return runner._run_testcases_impl(command, job_dir, job, testcases, source_hash,
                                                   progress, case_progress)

    @staticmethod
    def _interactors(job):
        return [item for item in job.get("package_files") or [] if item.get("role") == "interactor"]

    def _run_testcases_impl(
        self,
        command: list[str],
        job_dir: Path,
        job: dict,
        testcases: list[dict],
        source_hash: str,
        progress: ProgressCallback | None = None,
        case_progress=None,
    ) -> ExecutionResult:
        reference = reference_output(job)
        actors = self._interactors(job)
        if actors:
            files = job["package_files"]
            if (len(actors) != 1 or reference or not interactive.supported(self)
                    or sum(item.get("role") == "checker" for item in files) != 1):
                return ExecutionResult("system_error", "invalid interactive assignment or unsupported agent")
            resources = [item for item in files if item.get("role") == "package-resource"]
            # Private sibling of the checker and NOT a submission artifact.
            actor = self._prepare_checker(job_dir / ".interactor", [
                *resources, {**actors[0], "role": "checker"}])
            if isinstance(actor, ExecutionResult):
                return actor
            job = {**job, "_interactor": actor}
        with self._measure('checker_prepare'):
            checker = None if reference else self._prepare_job_checker(job_dir, job)
        if isinstance(checker, ExecutionResult):
            return checker
        # Freeze the shared compiler outputs before any case directory exists.
        # A local job copy keeps this thread-safe when one executor owns jobs.
        job = {**job, "_native_artifacts": self._runtime_artifact_paths(
            job_dir, job.get("submission", {}).get("language"),
        )} if self.sandbox_mode == "isolate" else job
        if (getattr(self, '_blanks', None) is not None and not actors and not reference
                and len(testcases) > 1 and job.get("_native_artifacts")):
            # Build once on the private host side. Never mount this directory
            # into the box: each invocation receives a fresh finite copy.
            root = job_dir / ".submission-template"
            root.mkdir()
            for relative in job["_native_artifacts"]:
                self._check_cancelled()
                target = root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(job_dir / relative, target)
            self._submission_template = root
        total = len(testcases)
        # scoring_mode is supplied by the authenticated assignment endpoint,
        # never by a participant's source or its archive. Independent subtasks
        # must still run after a previous case fails.
        collect_all = job.get("collect_all_results") is True and (
            job.get("scoring_mode") == "ioi"
            or job.get("submission", {}).get("submission_kind") in {"editor_verification", "operator_test"}
        )
        observations = []
        first_failure = None
        output_budget = (MAX_REFERENCE_OUTPUT_BYTES * (len(testcases) if reference_output_batch(job) else 1)
                         if reference else MAX_RUN_OUTPUT_BYTES)
        cases_by_order = {int(testcase["display_order"]): testcase for testcase in testcases}
        console_budget = SAMPLE_CONSOLE_BYTES
        def observe(result):
            nonlocal first_failure, output_budget, console_budget
            if result.result.status != "accepted" and (
                first_failure is None
                or (job.get("scoring_mode") == "ioi" and result.result.status == "system_error"
                    and first_failure.status != "system_error")
            ):
                first_failure = result.result
            value = {"index": result.order, "final_status": result.result.status,
                     "runtime_ms": result.result.runtime_ms, "memory_kb": result.result.memory_kb,
                     "judge_message": (result.result.message or "")[-2048:]}
            if sample_console(job) and result.result.status == "runtime_error":
                detail = console_prefix(result.result.message or "", console_budget)
                console_budget = max(0, console_budget - len(detail.encode("utf-8")))
                value["judge_message"] = detail
            if result.attempts > 1:
                value.update(attempts=result.attempts, retry_reason=result.retry_reason)
            if result.timing is not None:
                value.update(
                    timeout_origin=result.timing.timeout_origin,
                    cpu_runtime_ms=self._seconds_to_ms(result.timing.cpu_seconds),
                    wall_runtime_ms=self._seconds_to_ms(result.timing.wall_seconds),
                    cpu_limit_ms=self._seconds_to_ms(result.timing.cpu_limit_seconds),
                    wall_limit_ms=self._seconds_to_ms(result.timing.wall_limit_seconds),
                    attempts=result.attempts,
                    retry_reason=result.retry_reason,
                )
            if result.initial_attempt is not None:
                value.update(initial_attempt=self._attempt_measurement(result.initial_attempt),
                             confirmation_attempt=self._attempt_measurement(result),
                             confirmation_affinity=result.confirmation_affinity)
            testcase = cases_by_order[result.order]
            output = testcase.pop("_editor_output", None)
            total_bytes = testcase.pop("_editor_output_total_bytes", None)
            if output is not None:
                saved = output[:output_budget]
                output_budget -= len(saved)
                value.update(output_base64=base64.b64encode(saved).decode("ascii"),
                             output_total_bytes=total_bytes, output_truncated=len(saved) < total_bytes)
            observations.append(value)
            if case_progress:
                case_progress(value, len(observations), total)
            elif progress:
                progress("judging", len(observations), total)
        def full_result():
            first = first_failure or ExecutionResult("accepted")
            return ExecutionResult(first.status, first.message, first.failed_testcase_order,
                                   max_runtime_ms, max_memory_kb, observations)
        job_id = str(job.get("judge_job_id") or "-")
        max_runtime_ms: int | None = None
        max_memory_kb: int | None = None
        # One pair uses two private arenas and CPU leases. Do not split
        # those resources between partially started conversations.
        worker_count = 1 if actors else min(self.testcase_parallelism, total)
        if getattr(self, '_performance', None):
            self._performance.fields['workers'] = worker_count
        sandbox_container_id: str | None = None
        print(
            f"[judge-agent] job={job_id} stage=testcases:start total={total} workers={worker_count}",
            flush=True,
        )
        if progress:
            progress("judging", 0, total)

        def confirm(result, testcase, finalized_count):
            final = confirm_timing(result, testcase, finalized_count)
            if "_operator_log" in job:
                job["_operator_log"].finalize(testcase, final, self._seconds_to_ms)
            return final

        def confirm_timing(result, testcase, finalized_count):
            if worker_count == 1 and self.sandbox_mode != "isolate":
                return result
            if not self._needs_timeout_confirmation(result, worker_count=worker_count):
                return result
            self._check_cancelled()
            runner = self
            affinity = "legacy_serial"
            if self._has_timeout_evidence(result, "cpu"):
                affinity = "unknown"
                if (self.cpu_pool is not None and type(result.guest_cpu) is int
                        and type(result.isolate_box_id) is int):
                    try:
                        narrow_pool = self.cpu_pool.single_cpu(result.guest_cpu)
                    except RuntimeError as error:
                        quarantine("confirmation_cpu_not_in_pool")
                        raise WorkerUnhealthyError("Confirmation CPU identity changed") from error
                    if narrow_pool.base != result.isolate_box_id:
                        quarantine("confirmation_cpu_box_changed")
                        raise WorkerUnhealthyError("Confirmation CPU/box identity changed")
                    runner = copy.copy(self)
                    runner.cpu_pool = narrow_pool
                    affinity = "same_guest_cpu"
            reason = result.timing.timeout_origin if result.timing else "unknown"
            reason = reason or "unknown"
            print(f"[judge-agent] job={job_id} testcase={result.order} "
                  f"stage=tle-confirmation:start mode=serial reason={reason}", flush=True)
            print(f"[judge-agent] job={job_id} testcase={result.order} "
                  "stage=tle-confirmation:initial " + json.dumps(self._attempt_measurement(result),
                  separators=(",", ":")), flush=True)
            if progress:
                progress("judging", finalized_count, total, progress_phase="tle_confirmation")
            self._check_cancelled()
            testcase.pop("_operator_io", None)
            testcase.pop("_editor_output", None)
            testcase.pop("_editor_output_total_bytes", None)
            self._remove_tree(job_dir / "cases" / f"{result.order:03d}")
            retried = runner._run_single_testcase(
                command, job_dir, job, testcase, checker, source_hash, sandbox_container_id,
            )
            if (self.sandbox_mode == "isolate"
                    and retried.result.status == "time_limit_exceeded"
                    and not self._has_timeout_evidence(retried, "cpu")
                    and not self._has_timeout_evidence(retried, "wall")):
                retried = replace(retried, result=replace(
                    retried.result, status="system_error",
                    message="실행 시간 측정 정보를 재확인하지 못했습니다. 채점 환경을 확인해 주세요.",
                ))
            if (affinity == "same_guest_cpu" and
                    (retried.guest_cpu, retried.isolate_box_id) !=
                    (result.guest_cpu, result.isolate_box_id)):
                quarantine("confirmation_cpu_lease_changed")
                raise WorkerUnhealthyError("Confirmation CPU lease is unconfirmed")
            retried = replace(retried, attempts=2, retry_reason=reason,
                              initial_attempt=result, confirmation_affinity=affinity)
            print(f"[judge-agent] job={job_id} testcase={result.order} "
                  "stage=tle-confirmation:measurements " + json.dumps({
                      "initial_attempt": self._attempt_measurement(result),
                      "confirmation_attempt": self._attempt_measurement(retried),
                      "confirmation_affinity": affinity,
                  }, separators=(",", ":")), flush=True)
            print(f"[judge-agent] job={job_id} testcase={result.order} "
                  f"stage=tle-confirmation:done status={retried.result.status} "
                  f"runtime_ms={retried.result.runtime_ms}", flush=True)
            if progress:
                progress("judging", finalized_count, total)
            return retried

        if worker_count == 1:
            for index, testcase in enumerate(testcases, start=1):
                result = self._run_single_testcase(
                    command,
                    job_dir,
                    job,
                    testcase,
                    checker,
                    source_hash,
                    sandbox_container_id,
                )
                result = confirm(result, testcase, index - 1)
                max_runtime_ms = self._max_metric(max_runtime_ms, result.result.runtime_ms)
                max_memory_kb = self._max_metric(max_memory_kb, result.result.memory_kb)
                if collect_all:
                    observe(result)
                elif result.result.status != "accepted":
                    return self._execution_result(
                        result.result.status,
                        result.result.message,
                        result.result.failed_testcase_order,
                        runtime_ms=max_runtime_ms,
                        memory_kb=max_memory_kb,
                    )
                if progress and not collect_all:
                    progress("judging", index, total)
                print(
                    f"[judge-agent] job={job_id} testcase={result.order} status={result.result.status} "
                    f"runtime_ms={result.result.runtime_ms} memory_kb={result.result.memory_kb} done={index}/{total}",
                    flush=True,
                )
            return full_result() if collect_all else self._execution_result("accepted", None, runtime_ms=max_runtime_ms, memory_kb=max_memory_kb)

        completed_count = 0
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            if not getattr(settings, "native_rolling_testcases", False):
                for offset in range(0, total, worker_count):
                    batch = testcases[offset:offset + worker_count]
                    futures = [
                        pool.submit(
                            self._run_single_testcase,
                            command,
                            job_dir,
                            job,
                            testcase,
                            checker,
                            source_hash,
                            sandbox_container_id,
                        )
                        for testcase in batch
                    ]
                    batch_results: list[TestcaseRunResult] = []
                    for future in as_completed(futures):
                        result = future.result()
                        batch_results.append(result)
                        print(
                            f"[judge-agent] job={job_id} testcase={result.order} status={result.result.status} "
                            f"runtime_ms={result.result.runtime_ms} memory_kb={result.result.memory_kb} initial_batch_complete=true",
                            flush=True,
                        )

                    testcases_by_order = {int(testcase["display_order"]): testcase for testcase in batch}
                    for result in sorted(batch_results, key=lambda item: item.order):
                        result = confirm(result, testcases_by_order[result.order], completed_count)
                        max_runtime_ms = self._max_metric(max_runtime_ms, result.result.runtime_ms)
                        max_memory_kb = self._max_metric(max_memory_kb, result.result.memory_kb)
                        if collect_all:
                            observe(result)
                        elif result.result.status != "accepted":
                            return self._execution_result(
                                result.result.status,
                                result.result.message,
                                result.result.failed_testcase_order,
                                runtime_ms=max_runtime_ms,
                                memory_kb=max_memory_kb,
                            )
                        completed_count += 1
                        if progress and not collect_all:
                            progress("judging", completed_count, total)
            else:
                ordered = sorted(testcases, key=lambda testcase: int(testcase["display_order"]))
                inflight, ready = {}, {}
                next_submit = next_finalize = 0
                # A slow early case must not hold the other CPU idle, or permit
                # arbitrarily many output captures to accumulate behind it. A
                # reference capture can itself be 128 MiB, so preserve the former
                # worker-count bound for those jobs; ordinary prefixes are <=256KiB.
                window = worker_count if reference else 2 * worker_count

                def pause_admission():
                    return any(self._needs_timeout_confirmation(result, worker_count=worker_count)
                               or (not collect_all and result.result.status != "accepted")
                               for result in ready.values())

                def harvest(futures):
                    for future in sorted(futures, key=lambda item: inflight[item]):
                        index = inflight.pop(future)
                        result = future.result()
                        ready[index] = result
                        print(
                            f"[judge-agent] job={job_id} testcase={result.order} status={result.result.status} "
                            f"runtime_ms={result.result.runtime_ms} memory_kb={result.result.memory_kb} initial_case_complete=true",
                            flush=True,
                        )

                def fill_workers(*, initial=False):
                    nonlocal next_submit
                    if not initial:
                        # Observe completions which arrived during the preceding
                        # progress callback before deciding to admit another case.
                        harvest([future for future in inflight if future.done()])
                    while (not pause_admission() and len(inflight) < worker_count
                           and next_submit < total and next_submit - next_finalize < window):
                        self._check_cancelled()
                        index = next_submit
                        future = pool.submit(
                            self._run_single_testcase, command, job_dir, job, ordered[index],
                            checker, source_hash, sandbox_container_id,
                        )
                        inflight[future] = index
                        next_submit += 1

                fill_workers(initial=True)
                while inflight or ready:
                    if inflight:
                        done, _ = wait(inflight, return_when=FIRST_COMPLETED)
                    else:
                        done = ()
                    harvest(done)
                    # All enabled TLE rechecks retain their serial execution
                    # contract. Stop launching immediately and drain every current
                    # actor before confirming. ICPC failures likewise stop new work
                    # until earlier display orders have been resolved.
                    if pause_admission() and inflight:
                        continue
                    fill_workers()
                    while next_finalize in ready:
                        if pause_admission() and inflight:
                            break
                        result = ready.pop(next_finalize)
                        testcase = ordered[next_finalize]
                        result = confirm(result, testcase, completed_count)
                        max_runtime_ms = self._max_metric(max_runtime_ms, result.result.runtime_ms)
                        max_memory_kb = self._max_metric(max_memory_kb, result.result.memory_kb)
                        if not collect_all and result.result.status != "accepted":
                            return self._execution_result(
                                result.result.status,
                                result.result.message,
                                result.result.failed_testcase_order,
                                runtime_ms=max_runtime_ms,
                                memory_kb=max_memory_kb,
                            )
                        next_finalize += 1
                        # Refill before a synchronous progress callback, while
                        # preserving the bounded reorder window and retry barrier.
                        fill_workers()
                        if collect_all:
                            observe(result)
                        completed_count += 1
                        if progress and not collect_all:
                            progress("judging", completed_count, total)
        return full_result() if collect_all else self._execution_result("accepted", None, runtime_ms=max_runtime_ms, memory_kb=max_memory_kb)

    def _has_timeout_evidence(self, result: TestcaseRunResult, origin: str) -> bool:
        timing = result.timing
        if timing is None or timing.source != "isolate" or timing.status != "TO":
            return False
        cpu = self._nonnegative_seconds(timing.cpu_seconds)
        limit = self._nonnegative_seconds(timing.cpu_limit_seconds)
        if cpu is None or limit is None or limit <= 0:
            return False
        if origin == "cpu":
            return timing.timeout_origin == "cpu" and cpu >= limit
        wall = self._nonnegative_seconds(timing.wall_seconds)
        wall_limit = self._nonnegative_seconds(timing.wall_limit_seconds)
        return (timing.timeout_origin == "wall" and cpu < limit
                and wall is not None and wall_limit is not None
                and wall_limit > 0 and wall >= wall_limit)

    def _needs_timeout_confirmation(self, result: TestcaseRunResult, *, worker_count: int = 1) -> bool:
        if result.attempts >= 2:
            return False
        if result.result.status == "time_limit_exceeded":
            if not self._has_timeout_evidence(result, "cpu"):
                # Missing CPU evidence and wall/watchdog failures still need
                # the existing recovery path; they cannot prove a clear CPU TLE.
                return True
            if not (self.sandbox_mode == "isolate" and worker_count > 1
                    and getattr(settings, "parallel_cpu_tle_confirmation", False)):
                return False
            timing = result.timing
            boundary = timing.cpu_limit_seconds + CPU_TLE_CONFIRMATION_WINDOW_SECONDS
            # The window controls reruns, never the actual CPU time limit.
            # Keep an exact 90 ms boundary despite binary float arithmetic.
            return (timing.cpu_seconds <= boundary
                    or math.isclose(timing.cpu_seconds, boundary, rel_tol=0, abs_tol=1e-12))
        return (result.result.status == "system_error" and result.timing is not None
                and result.timing.timeout_origin in {"unknown", "watchdog"})

    @classmethod
    def _attempt_measurement(cls, result: TestcaseRunResult) -> dict:
        """Private numeric/enum evidence; no participant output or source."""
        value = {"status": result.result.status, "runtime_ms": result.result.runtime_ms,
                 "memory_kb": result.result.memory_kb, "guest_cpu": result.guest_cpu,
                 "isolate_box_id": result.isolate_box_id}
        if result.timing is not None:
            value.update(timing_source=result.timing.source, timing_status=result.timing.status,
                         timeout_origin=result.timing.timeout_origin,
                         cpu_seconds=result.timing.cpu_seconds, wall_seconds=result.timing.wall_seconds,
                         cpu_limit_seconds=result.timing.cpu_limit_seconds,
                         wall_limit_seconds=result.timing.wall_limit_seconds,
                         cpu_runtime_ms=cls._seconds_to_ms(result.timing.cpu_seconds),
                         wall_runtime_ms=cls._seconds_to_ms(result.timing.wall_seconds),
                         cpu_limit_ms=cls._seconds_to_ms(result.timing.cpu_limit_seconds),
                         wall_limit_ms=cls._seconds_to_ms(result.timing.wall_limit_seconds))
        return value

    def _runtime_artifact_paths(self, job_dir: Path, language: str | None) -> tuple[Path, ...]:
        paths = []
        excluded = {"cases", "checker"}
        if language is not None and profile_for_language(language)["artifact"] == "directory":
            # dotnet publish duplicates its runtime in bin/obj; only published
            # outputs are used by the pinned execution command.
            excluded.update({"bin", "obj"})
        for directory, folders, files in os.walk(job_dir):
            parent = Path(directory)
            folders[:] = [name for name in folders
                          if not name.startswith(".")
                          and not (parent == job_dir and name in excluded)]
            for name in folders + files:
                path = parent / name
                if name.startswith("."):
                    continue
                if path.is_symlink():
                    raise ValueError("Compiler artifacts must not contain symbolic links")
                if path.is_file():
                    paths.append(path.relative_to(job_dir))
        return tuple(sorted(paths))

    def _admit_case(self, required_mib):
        lease = self._memory_stage(required_mib)
        if not getattr(self, '_performance', None):
            return lease
        quantum = MemoryPool.quantum_mib
        budget = physical_budget_mib(settings.memory_budget_mb)
        return performance.admission(lease, math.ceil(required_mib / quantum) * quantum, budget // quantum * quantum)

    @performance.measured_case
    def _run_single_testcase(
        self,
        command: list[str],
        job_dir: Path,
        job: dict,
        testcase: dict,
        checker: PreparedChecker | None,
        source_hash: str,
        sandbox_container_id: str | None,
    ) -> TestcaseRunResult:
        order = int(testcase["display_order"])
        cleanup_workspace = True
        try:
            participant_mb = self._testcase_memory_limit_mb(job, testcase)
            process_mb = max(participant_mb, settings.sandbox_memory_mb if checker else 0)
            if job.get("_interactor"):
                process_mb = participant_mb + settings.sandbox_memory_mb
            # Inspect URL-backed data through bounded disk spools before
            # reserving decode/child memory. A four-byte testcase must not be
            # charged as two unknown128MiB Unicode files.
            input_cost = self._spool_case_text(job_dir, testcase, "input")
            expected_cost = self._spool_case_text(job_dir, testcase, "output")
            native_eligible = not job.get("_interactor") and native_file_eligible(self,job,checker,getattr(settings,'native_file_io',False),job_dir=job_dir)
            capture_limit = getattr(self,'output_capture_limit_bytes',MAX_CASE_OUTPUT_BYTES)
            if (getattr(settings,'native_file_io_bounded_memory',False) and native_eligible
                    and type(self.output_limit_bytes) is int and self.output_limit_bytes==DEFAULT_OUTPUT_LIMIT_BYTES
                    and type(capture_limit) is int and 0<=capture_limit<=MAX_CASE_OUTPUT_BYTES):
                # Non-interactive native actors never coexist. Charge each
                # phase for its process and all its live output pages (including
                # loop backing and prior contestant pages during the checker).
                unit = self.output_limit_bytes
                contestant = participant_mb * 1024**2 + NATIVE_PARTICIPANT_CACHE_COPIES * unit
                checking = settings.sandbox_memory_mb * 1024**2 + NATIVE_FILE_OUTPUT_CACHE_COPIES * unit
                peak_bytes = max(contestant, checking if checker else 0)
                bounded_mb = 512 + math.ceil((peak_bytes + NATIVE_FILE_OUTPUT_HEAP_BYTES
                                              + 3*input_cost + 3*expected_cost)/1024**2)
                # This private helper must return only an enum on fallback.
                # Its owner/decoded strings/frame are gone before any new wait.
                result = self._try_bounded_native_case(command,job_dir,job,testcase,checker,source_hash,
                                                       sandbox_container_id,bounded_mb)
                if result is not _CasePreparation.LEGACY_FALLBACK:
                    return result
                native_eligible = False  # Re-decode once under the full legacy reservation.
            io_mb = 512 + math.ceil((20*self.output_limit_bytes + 3*input_cost + 3*expected_cost)/1024**2)
            with self._admit_case(process_mb + io_mb):
                context = (NativeCaseFiles(self.work_root,job_dir,job.get('judge_job_id'),order,
                                            cancelled=getattr(self,'_cancelled',None),
                                            **({'checker':checker} if checker is not None else {}))
                           if native_eligible
                           else nullcontext(None))
                with context as native_files:
                    return self._run_single_testcase_impl(
                        command, job_dir, job, testcase, checker, source_hash,
                        sandbox_container_id,
                        **({'native_files':native_files} if native_files is not None else {}),
                    )
        except WorkerUnhealthyError:
            cleanup_workspace = False
            raise
        finally:
            # A confirmed sandbox has released its file references. Unknown
            # native cleanup retains the workspace under its registry marker.
            if cleanup_workspace:
                self._remove_tree(job_dir / "cases" / f"{order:03d}")
                if checker:
                    self._remove_tree(checker.cwd / "checker-cases" / f"{order:03d}")
                self._remove_tree(job_dir / ".case-inputs" / f"{order:03d}")
            testcase.pop("_native_input_path", None)
            testcase.pop("_native_output_path", None)

    def _try_bounded_native_case(self,command,job_dir,job,testcase,checker,source_hash,
                                 sandbox_container_id,required_mib):
        """Prepare and execute under one lease; never upgrade or retain on fallback."""
        order=int(testcase['display_order']);job_id=str(job.get('judge_job_id')or'-')
        started_at=time.monotonic()
        with self._admit_case(required_mib):
            with NativeCaseFiles(self.work_root,job_dir,job.get('judge_job_id'),order,
                    cancelled=getattr(self,'_cancelled',None),
                    **({'checker':checker}if checker is not None else{}))as owner:
                try:
                    self._check_cancelled()
                    print(f"[judge-agent] job={job_id} testcase={order} stage=read-input:start",flush=True)
                    input_text=self._case_text(testcase,'input')
                    print(f"[judge-agent] job={job_id} testcase={order} stage=read-input:done elapsed={time.monotonic()-started_at:.3f}s",flush=True)
                    print(f"[judge-agent] job={job_id} testcase={order} stage=read-output:start",flush=True)
                    expected_text=self._case_text(testcase,'output')
                    print(f"[judge-agent] job={job_id} testcase={order} stage=read-output:done elapsed={time.monotonic()-started_at:.3f}s",flush=True)
                    normalized=self._normalize_input_text(input_text)
                    if (getattr(checker, 'standard_tokens', False) and job.get('scoring_mode') != 'ioi'
                            and not job.get('_interactor') and not reference_output(job)):
                        owner.tokens = standard_tokens.tokens(expected_text)
                        owner.blanks = getattr(self, '_blanks', None)
                    if not owner.prepare(expected_text,**({'normalized_input':normalized}if checker is not None else{})):
                        return _CasePreparation.LEGACY_FALLBACK
                except (CancelledError,WorkerUnhealthyError,TaskFSCapacityError):
                    raise
                except Exception as error:
                    message=f"testcase {order} system error: {type(error).__name__}: {error}"
                    print(f"[judge-agent] job={job_id} testcase={order} status=system_error error={message}",flush=True)
                    return TestcaseRunResult(order,self._execution_result('system_error',message[-4000:],order))
                prepared=_PreparedNativeCase(owner,input_text,expected_text,normalized)
                return self._run_single_testcase_impl(command,job_dir,job,testcase,checker,source_hash,
                    sandbox_container_id,native_files=owner,prepared_native=prepared)

    def _spool_case_text(self, job_dir, testcase, field):
        inline = testcase.get(field + "_text")
        if isinstance(inline, str):
            return sys.getsizeof(inline)
        folder = job_dir / ".case-inputs" / f"{int(testcase['display_order']):03d}"
        folder.mkdir(parents=True, exist_ok=True)
        destination = folder / (field + ".raw")
        url = testcase.get(field + "_url")
        key = testcase[field + "_storage_key"]
        if url:
            source = self._open_object_url(url, timeout=settings.object_read_timeout_seconds,
                                           max_bytes=DEFAULT_OUTPUT_LIMIT_BYTES)
        else:
            path = Path(key)
            if not path.is_absolute():
                path = self.work_root / "objects" / key
            source = path.open("rb")
        decoder = codecs.getincrementaldecoder("utf-8-sig")("surrogateescape")
        count = total = 0
        width = 1
        deadline = time.monotonic() + settings.object_read_timeout_seconds
        try:
            with source as opened, destination.open("wb") as target:
                while True:
                    self._check_cancelled()
                    if time.monotonic() > deadline:
                        raise TimeoutError("testcase object read exceeded its deadline")
                    chunk = opened.read(1024**2)
                    total += len(chunk)
                    if total > DEFAULT_OUTPUT_LIMIT_BYTES:
                        raise ValueError("testcase object exceeds 128MiB")
                    target.write(chunk)
                    text = decoder.decode(chunk, final=not chunk)
                    count += len(text)
                    if width < 4 and re.search(r"[\U00010000-\U0010ffff]", text):
                        width = 4
                    elif width < 2 and re.search(r"[\u0100-\uffff]", text):
                        width = 2
                    if not chunk:
                        break
        except BaseException:
            destination.unlink(missing_ok=True)
            raise
        testcase["_native_" + field + "_path"] = destination
        return count*width + 128

    def _case_text(self, testcase, field):
        inline = testcase.get(field + "_text")
        if isinstance(inline, str):
            return inline
        return testcase["_native_" + field + "_path"].read_bytes().decode("utf-8-sig", errors="surrogateescape")

    def _run_single_testcase_impl(
        self,
        command: list[str],
        job_dir: Path,
        job: dict,
        testcase: dict,
        checker: PreparedChecker | None,
        source_hash: str,
        sandbox_container_id: str | None,
        native_files: NativeCaseFiles | None = None,
        *, prepared_native: _PreparedNativeCase | None = None,
    ) -> TestcaseRunResult:
        order = int(testcase["display_order"])
        job_id = str(job.get("judge_job_id") or "-")
        started_at = time.monotonic()
        timing = None
        guest_cpu = isolate_box_id = None
        completed = streams = None
        def outcome(result):
            if (result.status != "accepted" and "_operator_log" in job and completed is not None
                    and not getattr(completed, "execution_error", None)):
                record_streams(testcase, completed, streams)
            performance.mark("cleanup")
            return TestcaseRunResult(order, result, timing=timing,
                                     guest_cpu=guest_cpu, isolate_box_id=isolate_box_id)
        try:
            self._check_cancelled()
            case_dir = job_dir / "cases" / f"{order:03d}"
            case_dir.mkdir(parents=True, exist_ok=True)
            if prepared_native is None:
                print(f"[judge-agent] job={job_id} testcase={order} stage=read-input:start", flush=True)
                input_text = self._case_text(testcase, "input")
                print(f"[judge-agent] job={job_id} testcase={order} stage=read-input:done elapsed={time.monotonic() - started_at:.3f}s", flush=True)
                print(f"[judge-agent] job={job_id} testcase={order} stage=read-output:start", flush=True)
                expected_text = self._case_text(testcase, "output")
                print(f"[judge-agent] job={job_id} testcase={order} stage=read-output:done elapsed={time.monotonic() - started_at:.3f}s", flush=True)
                normalized_input = self._normalize_input_text(input_text)
                if native_files is not None and not native_files.prepare(expected_text,
                        **({'normalized_input':normalized_input} if checker is not None else {})):
                    native_files = None  # Confirmed unsupported, BEFORE any actor.
            else:
                if native_files is None or prepared_native.owner is not native_files:
                    quarantine('bounded_native_preparation_owner_changed')
                    raise WorkerUnhealthyError('Bounded native preparation owner is unconfirmed')
                input_text,expected_text,normalized_input=(prepared_native.input_text,
                    prepared_native.expected_text,prepared_native.normalized_input)
            case_command = command
            template = getattr(self, "_submission_template", None)
            if self.sandbox_mode == "isolate":
                # Do not expose sibling cases or checker answer files to submissions.
                artifacts = job.get("_native_artifacts")
                if artifacts is None:
                    artifacts = self._runtime_artifact_paths(job_dir, job["submission"]["language"])
                for relative in (() if template is not None else artifacts):
                    target = case_dir / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(job_dir / relative, target)
                prefix = str(job_dir) + "/"
                case_command = [str(case_dir) if part == str(job_dir)
                                else str(case_dir / part[len(prefix):]) if part.startswith(prefix)
                                else part for part in command]
            print(f"[judge-agent] job={job_id} testcase={order} stage=run:start", flush=True)
            performance.mark("isolation")
            runner = self
            if template is not None:
                runner = copy.copy(self)
                runner._case_template = template
            if reference_output(job):
                # The reference artifact retains the full output within its storage cap.
                runner = copy.copy(self)
                runner.output_limit_bytes = min(self.output_limit_bytes, MAX_REFERENCE_OUTPUT_BYTES)
                runner.output_capture_limit_bytes = MAX_REFERENCE_OUTPUT_BYTES
            if job.get("_interactor"):
                dialogue = interactive.Dialogue(runner, job["_interactor"], normalized_input,
                                                 expected_text, self._testcase_time_limit_seconds(job, testcase))
                if "_operator_log" in job:
                    streams = dialogue.capture = (Stream(), Stream())
                completed = dialogue.run(case_command, case_dir, self._testcase_memory_limit_mb(job, testcase),
                                         execution_environment(job["submission"]["language"], case_dir))
            else:
                completed = runner._run_command(
                    case_command,
                    case_dir,
                    timeout_seconds=self._testcase_time_limit_seconds(job, testcase),
                    stdin=normalized_input,
                    sandbox_container_id=sandbox_container_id,
                    sandbox_mount_root=case_dir if self.sandbox_mode == "isolate" else None,
                    memory_limit_mb=self._testcase_memory_limit_mb(job, testcase),
                    environment=execution_environment(job["submission"]["language"], case_dir),
                    **({'native_files':native_files} if native_files is not None else {}),
                )
            performance.mark('post')
            if (prepared_native is not None and not getattr(completed,'native_file_io',False)
                    and not getattr(completed,'execution_error',None)):
                native_files.unhealthy('bounded_native_completion_unconfirmed')
            print(
                f"[judge-agent] job={job_id} testcase={order} stage=run:done "
                f"returncode={completed.returncode} elapsed={time.monotonic() - started_at:.3f}s",
                flush=True,
            )
        except (CancelledError, WorkerUnhealthyError, TaskFSCapacityError):
            raise
        except Exception as error:
            message = f"testcase {order} system error: {type(error).__name__}: {error}"
            print(f"[judge-agent] job={job_id} testcase={order} status=system_error error={message}", flush=True)
            return outcome(self._execution_result("system_error", message[-4000:], order))
        timing = getattr(completed, "execution_timing", None)
        guest_cpu = getattr(completed, "guest_cpu", None)
        isolate_box_id = getattr(completed, "isolate_box_id", None)
        if timing is not None:
            print(f"[judge-agent] job={job_id} testcase={order} stage=execution-timing "
                  f"status={timing.status} timeout_origin={timing.timeout_origin} "
                  f"cpu_seconds={timing.cpu_seconds} wall_seconds={timing.wall_seconds} "
                  f"cpu_limit_seconds={timing.cpu_limit_seconds} "
                  f"wall_limit_seconds={timing.wall_limit_seconds} "
                  f"guest_cpu={guest_cpu} isolate_box_id={isolate_box_id}", flush=True)
        runtime_ms = getattr(completed, "runtime_ms", None)
        if self.sandbox_mode == "isolate" and timing is not None:
            runtime_ms = self._seconds_to_ms(timing.cpu_seconds)
        memory_kb = getattr(completed, "memory_kb", None)
        if job.get("collect_all_results") is True and job.get("submission", {}).get("submission_kind") in {"editor_verification", "operator_test"}:
            output = getattr(completed, "stdout_prefix", None)
            if output is None:
                output = (completed.stdout or "").encode("utf-8", errors="surrogateescape")[:MAX_REFERENCE_OUTPUT_BYTES if reference_output(job) else MAX_CASE_OUTPUT_BYTES]
            testcase["_editor_output"] = output
            size = getattr(completed, "stdout_size", None)
            testcase["_editor_output_total_bytes"] = size if size is not None else len((completed.stdout or "").encode("utf-8", errors="surrogateescape"))

        if getattr(completed, "execution_error", None):
            return outcome(self._execution_result("system_error", completed.execution_error, order, runtime_ms=runtime_ms, memory_kb=memory_kb))
        if getattr(completed, "interactor_rejected", False):
            return outcome(self._execution_result("wrong_answer", f"interactor rejected testcase {order}",
                                                  order, runtime_ms=runtime_ms, memory_kb=memory_kb))
        program_exit_124 = (timing is not None and timing.source == "isolate"
                            and timing.status in {"OK", "RE"} and timing.timeout_origin is None)
        if completed.returncode == 124 and not program_exit_124:
            return outcome(self._execution_result("time_limit_exceeded", f"time limit exceeded on testcase {order}", order, runtime_ms=runtime_ms, memory_kb=memory_kb))
        if getattr(completed, "output_limit_exceeded", False):
            return outcome(self._execution_result("output_limit_exceeded", f"output limit exceeded on testcase {order}", order, runtime_ms=runtime_ms, memory_kb=memory_kb))
        if completed.returncode != 0:
            file_failure = None
            if native_files is not None and getattr(completed, "native_file_io", False):
                if sample_console(job):
                    file_failure = native_files.failure_summary(completed, console_limit=SAMPLE_CONSOLE_BYTES + 1)
                else:
                    file_failure = native_files.failure_summary(completed)
            if (file_failure.memory_limit_result if file_failure is not None
                    else self._is_memory_limit_result(completed)):
                return outcome(self._execution_result("memory_limit_exceeded", f"memory limit exceeded on testcase {order}", order, runtime_ms=runtime_ms, memory_kb=memory_kb))
            detail = (file_failure.runtime_error_tail if file_failure is not None
                      else (completed.stderr or completed.stdout)[-4000:])
            if sample_console(job):
                detail = (file_failure.runtime_error_tail if file_failure is not None else completed.stderr)
                detail = (detail or f"Process exited with status {completed.returncode}")[:SAMPLE_CONSOLE_BYTES + 1]
            if job.get("_interactor"):
                detail = "interactive program exited abnormally"
            return outcome(self._execution_result("runtime_error", detail, order, runtime_ms=runtime_ms, memory_kb=memory_kb))
        if reference_output(job):
            return outcome(self._execution_result("accepted", None, runtime_ms=runtime_ms, memory_kb=memory_kb))
        performance.mark("checker")
        case_label = self._testcase_label(testcase)
        if checker:
            if (native_files is not None and getattr(completed, 'native_file_io', False)
                    and getattr(native_files, 'matched', False) is True):
                performance.count("fast_checks")
                return outcome(self._execution_result("accepted", None, runtime_ms=runtime_ms, memory_kb=memory_kb))
            checker_runner=(self._run_checker_file if native_files is not None
                            and getattr(completed,'native_file_io',False) else self._run_checker)
            performance.count("isolated_checks")
            checker_result = checker_runner(
                checker,
                case_dir,
                order,
                normalized_input,
                expected_text,
                completed.stdout,
                case_label,
                source_hash,
                sandbox_container_id=None,
                strict_errors=job.get("scoring_mode") == "ioi",
                **({'native_files':native_files} if checker_runner==self._run_checker_file else {}),
            )
            if checker_result:
                message = "interactive transcript rejected" if job.get("_interactor") else checker_result.message
                return outcome(self._execution_result(checker_result.status, message, checker_result.failed_testcase_order, runtime_ms=runtime_ms, memory_kb=memory_kb))
            return outcome(self._execution_result("accepted", None, runtime_ms=runtime_ms, memory_kb=memory_kb))
        actual_snippet = None
        if native_files is not None and getattr(completed,'native_file_io',False):
            matched,actual_snippet = native_files.compare()
        else:
            matched = self._outputs_match(expected_text, completed.stdout)
        if not matched:
            return outcome(
                self._execution_result(
                    "wrong_answer",
                    self._build_wrong_answer_message(
                        order,
                        case_label,
                        "wrong answer",
                        input_text,
                        expected_text,
                        completed.stdout,
                        str(testcase.get("input_storage_key") or ""),
                        str(testcase.get("output_storage_key") or ""),
                        source_hash,
                        **({'actual_snippet':actual_snippet} if actual_snippet is not None else {}),
                    ),
                    order,
                    runtime_ms=runtime_ms,
                    memory_kb=memory_kb,
                ),
            )
        return outcome(self._execution_result("accepted", None, runtime_ms=runtime_ms, memory_kb=memory_kb))

    def _prepare_checker(self, job_dir: Path, package_files: list[dict]) -> PreparedChecker | ExecutionResult | None:
        checker_files = [item for item in package_files if item.get("role") == "checker"]
        if not checker_files:
            return None
        item = checker_files[-1]
        language = item.get("source_language")
        try:
            profile = profile_for_language(language)
            if item.get("runtime_profile_id") != runtime_profile_id(language):
                raise ValueError("checker_runtime_profile_mismatch")
        except (ValueError, TypeError):
            return ExecutionResult("system_error", "checker_runtime_profile_mismatch")
        checker_dir = job_dir / "checker"
        checker_dir.mkdir(parents=True, exist_ok=True)
        resources = []
        for resource in package_files:
            if resource.get("role") == "package-resource":
                name = Path(resource.get("original_filename") or resource["storage_key"]).name
                value = self._package_file_bytes(resource)
                resources.append((name, value))
                (checker_dir/name).write_bytes(value)
        filename = Path(item.get("original_filename") or profile["sourceName"]).name
        content = self._package_file_bytes(item)
        if profile["artifact"] == "executable":
            self.checker_cache.prune()
            with self.checker_cache.lease():
                cached = self._ensure_cached_checker_binary(filename, Path(filename).suffix, content, resources, language=language)
                if isinstance(cached, ExecutionResult):
                    return cached
                shutil.copy2(cached, checker_dir/"checker")
            self.checker_cache.prune()
            return PreparedChecker([str(checker_dir/"checker")], checker_dir, cached_binary=cached, language=language,
                standard_tokens=len(checker_files) == 1 and standard_tokens.local_build(language, filename, content, resources))
        entrypoint = Path(filename).stem
        if profile["artifact"] == "classes":
            text = content.decode("utf-8-sig")
            match = re.search(r"public\s+(?:final\s+)?class\s+([A-Za-z_][A-Za-z0-9_]*)", text)
            name = match.group(1) if match else entrypoint
            package = re.search(r"^\s*package\s+([A-Za-z_][A-Za-z0-9_.]*)\s*;", text, re.M)
            filename = name + ".java"
            entrypoint = (package.group(1) + "." if package else "") + name
        plan = compilation_plan(language, checker_dir, source_name=filename, entrypoint=entrypoint)
        plan.source.write_bytes(content)
        prepare_compiler_files(plan)
        if plan.compile:
            compile_command = [*plan.compile, "-d", str(checker_dir)] if profile["artifact"] == "classes" else plan.compile
            with compiler_workspace(plan):
                compiled = self._run_compiler(compile_command, checker_dir, environment=plan.environment,
                                              timeout_seconds=plan.timeout_seconds, artifact_plan=plan)
            if compiled.returncode != 0 or getattr(compiled, "execution_error", None) or not python_bytecode_ready(language, checker_dir, plan.source.name):
                return ExecutionResult("system_error", "checker compile failed: " + self._compiler_message(compiled))
        return PreparedChecker(plan.run, checker_dir, language=language)

    def _prepare_job_checker(self, job_dir, job):
        if job.get('compiled_checker'):
            from .prepared_io import prepared_checker
            try:
                return prepared_checker(self, job_dir, job)
            except CancelledError:
                raise
            except Exception as error:
                print('[judge-agent] compiled checker unavailable: '+type(error).__name__, flush=True)
                self._remove_tree(Path(job_dir)/'checker')
        return self._prepare_checker(job_dir, job.get('package_files') or [])

    def _checker_cache_key_from_storage(self, checker_storage_key: str, resource_storage_keys: list[str]) -> str:
        digest = hashlib.sha256()
        digest.update(CATALOG_DIGEST.encode())
        digest.update(checker_storage_key.encode("utf-8"))
        for item in resource_storage_keys:
            digest.update(item.encode("utf-8"))
        return digest.hexdigest()

    def _package_file_bytes(self, package_file: dict) -> bytes:
        inline = package_file.get("inline_bytes_b64")
        if isinstance(inline, str) and inline:
            return base64.b64decode(inline.encode("ascii"))
        return self._read_object_bytes(package_file.get("url"), package_file["storage_key"])

    def _ensure_cached_checker_binary(
        self,
        filename: str,
        suffix: str,
        checker_bytes: bytes,
        resource_blobs: list[tuple[str, bytes]],
        language: str | None = None,
    ) -> Path | ExecutionResult:
        language = language or ("c11" if suffix == ".c" else "cpp17")
        digest = hashlib.sha256()
        digest.update(CATALOG_DIGEST.encode())
        digest.update(runtime_profile_id(language).encode())
        digest.update(filename.encode("utf-8"))
        digest.update(suffix.encode("utf-8"))
        digest.update(checker_bytes)
        for resource_name, resource_bytes in sorted(resource_blobs, key=lambda item: item[0]):
            digest.update(resource_name.encode("utf-8"))
            digest.update(resource_bytes)
        cache_key = digest.hexdigest()
        cache_dir = self.checker_cache_root / cache_key
        binary_path = cache_dir / "checker"
        cache_dir.mkdir(parents=True, exist_ok=True)
        # Separate jobs, threads, and agent processes can share this cache.
        # Never link into a published path: isolate uses a different UID per box.
        with (cache_dir / ".compile.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if binary_path.is_file():
                self.checker_cache.touch(cache_dir)
                return binary_path
            with tempfile.TemporaryDirectory(prefix=".build-", dir=cache_dir) as temporary:
                build_dir = Path(temporary)
                (build_dir / filename).write_bytes(checker_bytes)
                for resource_name, resource_bytes in resource_blobs:
                    (build_dir / resource_name).write_bytes(resource_bytes)
                plan = compilation_plan(language, build_dir, source_name=filename, output_name="checker")
                prepare_compiler_files(plan)
                compiled = self._run_compiler(plan.compile, build_dir, environment=plan.environment,
                                              timeout_seconds=plan.timeout_seconds, artifact_plan=plan)
                if compiled.returncode != 0:
                    return ExecutionResult(
                        status="system_error",
                        message="checker compile failed: " + self._compiler_message(compiled),
                    )
                built = build_dir / "checker"
                if not built.exists() or not stat.S_ISREG(built.lstat().st_mode):
                    return ExecutionResult(status="system_error", message="checker compile failed: checker binary missing")
                built.chmod(0o755)
                os.replace(built, binary_path)
                self.checker_cache.touch(cache_dir)
                return binary_path

    def _run_checker(
        self,
        checker: PreparedChecker,
        job_dir: Path,
        order: int,
        input_text: str,
        expected: str,
        actual: str,
        case_label: str,
        source_hash: str | None = None,
        sandbox_container_id: str | None = None,
        strict_errors: bool = False,
    ) -> ExecutionResult | None:
        case_dir = checker.cwd / "checker-cases" / f"{order:03d}"
        case_dir.mkdir(parents=True, exist_ok=True)
        input_path = case_dir / "input.txt"
        expected_path = case_dir / "expected.txt"
        actual_path = case_dir / "actual.txt"
        input_path.write_text(input_text, encoding="utf-8", errors="surrogateescape")
        expected_path.write_text(expected, encoding="utf-8", errors="surrogateescape")
        # Preserve arbitrary participant bytes for a typed custom checker.
        actual_path.write_text(actual, encoding="utf-8", errors="surrogateescape")
        completed=self._execute_checker(checker,(str(input_path),str(actual_path),str(expected_path)),
                                        sandbox_container_id=sandbox_container_id)
        return self._checker_result(completed,order,input_text,expected,actual,case_label,source_hash,strict_errors)

    def _run_checker_file(self,checker,job_dir,order,input_text,expected,actual,case_label,
                          source_hash=None,sandbox_container_id=None,strict_errors=False,*,native_files):
        invocation=native_files.begin_checker()
        try:
            completed=self._execute_checker(checker,invocation.metadata.arguments,
                sandbox_container_id=sandbox_container_id,checker_invocation=invocation)
            result=self._checker_result(completed,order,input_text,expected,'',case_label,source_hash,strict_errors,
                                         actual_snippet=native_files.actual_snippet)
        except (CancelledError,TaskFSCapacityError):
            native_files.end_checker()  # Resource-exit uncertainty overrides known defer/cancel.
            raise
        except WorkerUnhealthyError as error:
            native_files.unhealthy('native_checker_execution_cleanup_unconfirmed',error)
        except Exception as error:
            native_files.unhealthy('native_checker_execution_unconfirmed',error)
        native_files.end_checker()
        return result

    def _execute_checker(self,checker,paths,*,sandbox_container_id=None,checker_invocation=None):
        diagnostic_runner = copy.copy(self)
        diagnostic_runner.text_capture_limit_bytes = 16 * 1024
        diagnostic_runner.text_capture_tail = True
        return diagnostic_runner._run_command(
            # testlib checker convention:
            # argv[1]=input, argv[2]=participant output, argv[3]=jury(answer) output
            checker.command + list(paths),
            checker.cwd,
            timeout_seconds=10,
            environment=execution_environment(checker.language, checker.cwd),
            sandbox_mode_override=self.checker_sandbox_mode,
            sandbox_container_id=sandbox_container_id,
            **({'checker_invocation':checker_invocation} if checker_invocation is not None else {}),
        )

    def _checker_result(self,completed,order,input_text,expected,actual,case_label,
                         source_hash=None,strict_errors=False,*,actual_snippet=None):
        if getattr(completed, "execution_error", None):
            return ExecutionResult(
                status="system_error",
                message=f"checker execution failed on testcase {order}: {completed.execution_error}",
                failed_testcase_order=order,
            )
        if completed.returncode == 0:
            return None
        detail = (completed.stderr or completed.stdout or f"checker rejected testcase {order}")[-4000:]
        # Testlib FAIL (3), unsupported points (7), signals, missing runtimes
        # and sandbox timeouts describe the checker, not the submitted answer.
        # Keep existing ICPC dirt/unexpected-EOF rejection semantics.
        rejection_codes = {1, 2} if strict_errors else {1, 2, 4, 8}
        if completed.returncode not in rejection_codes:
            guidance = " 부분 점수 Checker 대신 테스트·서브태스크의 고정 배점을 사용하세요." if completed.returncode == 7 else ""
            return ExecutionResult(
                status="system_error",
                message=f"checker failed on testcase {order} (exit {completed.returncode}):{guidance} {detail}",
                failed_testcase_order=order,
            )
        return ExecutionResult(
            status="wrong_answer",
            message=self._build_wrong_answer_message(order, case_label, detail, input_text, expected, actual, source_hash=source_hash,
                **({'actual_snippet':actual_snippet()} if actual_snippet is not None else {})),
            failed_testcase_order=order,
        )

    def _testcase_label(self, testcase: dict) -> str:
        input_name = Path(str(testcase.get("input_storage_key") or "")).name
        output_name = Path(str(testcase.get("output_storage_key") or "")).name
        return f"{input_name} / {output_name}"

    def _read_object(self, url: str | None, storage_key: str) -> str:
        return self._read_object_bytes(
            url,
            storage_key,
            timeout=settings.object_read_timeout_seconds,
        ).decode("utf-8-sig", errors="surrogateescape")

    def _normalize_input_text(self, text: str) -> str:
        # Some uploaded testcase files include invisible characters (BOM/NBSP)
        # that can break tokenized numeric parsing in native languages.
        return text.replace("\ufeff", "").replace("\u00a0", " ")

    def _build_wrong_answer_message(
        self,
        order: int,
        case_label: str,
        summary: str,
        input_text: str,
        expected_text: str,
        actual_text: str,
        input_storage_key: str | None = None,
        output_storage_key: str | None = None,
        source_hash: str | None = None,
        *, actual_snippet: str | None = None,
    ) -> str:
        storage_hint = ""
        if input_storage_key or output_storage_key:
            storage_hint = (
                f"\n[input_storage_key] {input_storage_key or '-'}"
                f"\n[output_storage_key] {output_storage_key or '-'}"
            )
        source_hint = f"\n[source_sha256] {source_hash}" if source_hash else ""
        return (
            f"testcase #{order} ({case_label}): {summary}\n"
            f"{storage_hint}\n"
            f"{source_hint}\n"
            f"[input]\n{self._snippet(input_text)}\n"
            f"[expected]\n{self._snippet(expected_text)}\n"
            f"[actual]\n{self._snippet(actual_text) if actual_snippet is None else actual_snippet}"
        )

    def _snippet(self, text: str, limit: int = 2000) -> str:
        normalized = text.replace("\r\n", "\n")
        if len(normalized) <= limit:
            return re.sub(r"[\ud800-\udfff]", "\ufffd", normalized)
        prefix = re.sub(r"[\ud800-\udfff]", "\ufffd", normalized[:limit])
        return f"{prefix}\n...(truncated {len(normalized) - limit} chars)"

    def _read_object_bytes(self, url: str | None, storage_key: str, timeout: float = 20,
                           max_bytes: int = DEFAULT_OUTPUT_LIMIT_BYTES) -> bytes:
        def bounded_read(source):
            deadline = time.monotonic() + timeout
            buffer = io.BytesIO()
            while True:
                self._check_cancelled()
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"object read exceeded {timeout:.1f}s")
                chunk = source.read(min(1024 * 1024, max_bytes + 1 - buffer.tell()))
                if not chunk:
                    return buffer.getvalue()
                buffer.write(chunk)
                if buffer.tell() > max_bytes:
                    raise ValueError("judge artifact exceeds file limit")

        if url:
            with self._open_object_url(url, timeout=timeout, max_bytes=max_bytes) as response:
                return bounded_read(response)
        path = Path(storage_key)
        if not path.is_absolute():
            path = self.work_root / "objects" / storage_key
        with path.open('rb') as source:
            return bounded_read(source)

    def _absolute_url(self, url: str) -> str:
        return resolve_object_url(
            url, settings.internal_api_base_url, os.getenv("JUDGE_OBJECT_URL_ORIGINS", "")
        )

    def _open_object_url(self, url: str, *, timeout: float, max_bytes: int):
        prepared = getattr(self, '_prepared_bundle_reader', None)
        if prepared is not None:
            from .prepared_protocol import artifact_hash
            checksum = artifact_hash(url)
            if checksum in prepared.sizes:
                return prepared.open(checksum, max_bytes, self._check_cancelled)
        target = self._absolute_url(url)
        pool = getattr(self, "_object_http_pool", None)
        # Local-file fixtures and explicit proxy installations retain their
        # existing urllib behavior. Direct HTTP reuse is qualification-only.
        if pool is not None and urlsplit(target).scheme in {"http", "https"}:
            if not pool.has_proxy(target):
                return pool.open(target, timeout=timeout, max_bytes=max_bytes)
        return urlopen(target, timeout=timeout)

    def _problem_time_limit_seconds(self, job: dict) -> float:
        problem = job.get("problem") or {}
        language = (job.get("submission") or {}).get("language")
        language_limits = problem.get("language_resource_limits") or {}
        language_limit = language_limits.get(language) if isinstance(language_limits, dict) else None
        value = language_limit.get("time_limit_ms") if isinstance(language_limit, dict) else None
        if value is None:
            base_value = problem.get("time_limit_ms")
            value = self._language_adjusted_time_limit_ms(language, base_value)
        if value is not None:
            return max(float(value) / 1000, 0.1)
        return settings.default_time_limit_seconds

    def _testcase_time_limit_seconds(self, job: dict, testcase: dict) -> float:
        value = testcase.get("time_limit_ms_override")
        if value:
            return max(float(value) / 1000, 0.1)
        return self._problem_time_limit_seconds(job)

    def _problem_memory_limit_mb(self, job: dict) -> int:
        problem = job.get("problem") or {}
        language = (job.get("submission") or {}).get("language")
        language_limits = problem.get("language_resource_limits") or {}
        language_limit = language_limits.get(language) if isinstance(language_limits, dict) else None
        value = language_limit.get("memory_limit_mb") if isinstance(language_limit, dict) else None
        if value is None:
            base_value = problem.get("memory_limit_mb")
            value = self._language_adjusted_memory_limit_mb(language, base_value)
        if value is not None:
            return max(int(value), 16)
        return settings.sandbox_memory_mb

    def _language_adjusted_time_limit_ms(self, language: str | None, base_value: object) -> float | None:
        if base_value is None:
            return None
        value = float(base_value)
        adjustment = _LANGUAGE_TIME_LIMIT_ADJUSTMENTS.get(str(language or ""))
        if not adjustment:
            return value
        multiplier, bonus_ms = adjustment
        return value * multiplier + bonus_ms

    def _language_adjusted_memory_limit_mb(self, language: str | None, base_value: object) -> int | None:
        if base_value is None:
            return None
        value = int(base_value)
        adjustment = _LANGUAGE_MEMORY_LIMIT_ADJUSTMENTS.get(str(language or ""))
        if not adjustment:
            return value
        multiplier, bonus_mb = adjustment
        return int(value * multiplier + bonus_mb)

    def _testcase_memory_limit_mb(self, job: dict, testcase: dict) -> int:
        value = testcase.get("memory_limit_mb_override")
        if value:
            return max(int(value), 16)
        return self._problem_memory_limit_mb(job)

    @staticmethod
    def _normalized_output_lines(value: str):
        value = value.strip()
        start = 0
        while (end := value.find("\n", start)) != -1:
            yield value[start:end].rstrip()
            start = end + 1
        yield value[start:]

    def _outputs_match(self, expected: str, actual: str) -> bool:
        if expected == actual:
            return True
        # Keep existing whitespace rules without collecting all lines in memory.
        return all(
            left == right
            for left, right in itertools.zip_longest(
                self._normalized_output_lines(expected), self._normalized_output_lines(actual),
            )
        )

    def _run_command(
        self,
        command: list[str],
        cwd: Path,
        timeout_seconds: float,
        stdin: str = "",
        sandbox_mode_override: str | None = None,
        sandbox_container_id: str | None = None,
        sandbox_mount_root: Path | None = None,
        memory_limit_mb: int | None = None,
        environment: dict[str, str] | None = None,
        native_files: NativeCaseFiles | None = None,
        checker_invocation=None,
    ) -> subprocess.CompletedProcess[str]:
        mode = sandbox_mode_override or self.sandbox_mode
        if checker_invocation is not None and mode!='isolate':
            checker_invocation.parent.unhealthy('native_checker_requires_isolate')
        if mode == "isolate":
            memory_mb = memory_limit_mb or settings.sandbox_memory_mb
            with self._memory_stage(memory_mb + 512):
                return self._run_isolate_command(
                    command, cwd, timeout_seconds, stdin,
                    sandbox_mount_root or cwd, memory_mb,
                    environment=environment,
                    **({'native_files':native_files} if native_files is not None else {}),
                    **({'checker_invocation':checker_invocation} if checker_invocation is not None else {}),
                )
        effective_command = command
        watchdog_timeout_seconds = timeout_seconds
        cwd.mkdir(parents=True, exist_ok=True)
        stdin_file = tempfile.TemporaryFile()
        stdout_file = tempfile.TemporaryFile()
        stderr_file = tempfile.TemporaryFile()
        stdin_file.write(stdin.encode("utf-8", errors="surrogateescape"))
        stdin_file.seek(0)
        deadline = time.monotonic() + watchdog_timeout_seconds
        started_at = time.monotonic()
        peak_memory_kb: int | None = None
        last_memory_sample_at = 0.0
        try:
            apply_local_limits = mode == "local"
            process = subprocess.Popen(
                effective_command,
                cwd=cwd,
                stdin=stdin_file,
                stdout=stdout_file,
                stderr=stderr_file,
                env={**os.environ, **environment} if environment is not None else None,
                preexec_fn=self._local_resource_limits(
                    memory_limit_mb or settings.sandbox_memory_mb,
                )
                if apply_local_limits
                else None,
            )
            peak_memory_kb = self._max_metric(peak_memory_kb, self._memory_sample_kb(process.pid, mode, sandbox_container_id))
            while True:
                returncode = process.poll()
                now = time.monotonic()
                if now - last_memory_sample_at >= 0.05:
                    last_memory_sample_at = now
                    sample = self._memory_sample_kb(process.pid, mode, sandbox_container_id)
                    peak_memory_kb = self._max_metric(peak_memory_kb, sample)
                if self._exceeds_output_limit(stdout_file, stderr_file):
                    if returncode is None:
                        self._terminate_process(process)
                    completed = self._completed_process(command, 125, stdout_file, stderr_file, started_at, peak_memory_kb)
                    completed.output_limit_exceeded = True
                    return completed
                if returncode is not None:
                    sample = self._memory_sample_kb(process.pid, mode, sandbox_container_id)
                    peak_memory_kb = self._max_metric(peak_memory_kb, sample)
                    return self._completed_process(command, returncode, stdout_file, stderr_file, started_at, peak_memory_kb)
                if now >= deadline:
                    self._terminate_process(process)
                    sample = self._memory_sample_kb(process.pid, mode, sandbox_container_id)
                    peak_memory_kb = self._max_metric(peak_memory_kb, sample)
                    return self._completed_process(command, 124, stdout_file, stderr_file, started_at, peak_memory_kb, fallback_stderr="time limit exceeded")
                time.sleep(0.01)
        except FileNotFoundError as error:
            return subprocess.CompletedProcess(command, 127, "", str(error))
        finally:
            stdin_file.close()
            stdout_file.close()
            stderr_file.close()

    def _run_isolate_command(
        self,
        command: list[str],
        cwd: Path,
        timeout_seconds: float,
        stdin: str,
        mount_root: Path,
        memory_limit_mb: int,
        environment: dict[str, str] | None = None,
        native_files: NativeCaseFiles | None = None,
        checker_invocation=None,
    ) -> subprocess.CompletedProcess[str]:
        if self.cpu_pool:
            cpu_lease=self.cpu_pool.lease(cancelled=getattr(self, "_cancelled", None))
            if checker_invocation is not None:cpu_lease=checker_invocation.resource(cpu_lease,'cpu')
            with cpu_lease as (box_id, cpu):
                performance.acquired()
                completed = self._run_isolate_box(command, cwd, timeout_seconds, stdin, mount_root, memory_limit_mb, box_id, environment=environment,
                    **({'native_files':native_files} if native_files is not None else {}),
                    **({'checker_invocation':checker_invocation} if checker_invocation is not None else {}))
                performance.releasing()
                completed.guest_cpu, completed.isolate_box_id = cpu, box_id
                return completed
        box_id = self._next_isolate_box_id()
        completed = self._run_isolate_box(command, cwd, timeout_seconds, stdin, mount_root, memory_limit_mb, box_id, environment=environment,
            **({'native_files':native_files} if native_files is not None else {}),
            **({'checker_invocation':checker_invocation} if checker_invocation is not None else {}))
        completed.guest_cpu, completed.isolate_box_id = None, box_id
        return completed

    def _memory_stage(self, required_mib):
        if self.sandbox_mode != "isolate":
            return nullcontext()
        pool = MemoryPool(self.work_root / "memory-leases",
                          physical_budget_mib(settings.memory_budget_mb))
        return pool.stage(required_mib, cancelled=getattr(self, "_cancelled", None))

    def _check_cancelled(self):
        check_healthy()
        if getattr(self, "_cancelled", None) and self._cancelled():
            raise CancelledError("native judge lease was revoked")

    def _run_interruptible_isolate(self, command, *, timeout, check=False, **kwargs):
        if getattr(self, "_cancelled", None) is None:
            return run_redirected(command, timeout=timeout, check=check,
                                  enabled=settings.native_pidfd_wait, **kwargs)
        self._check_cancelled()
        process = subprocess.Popen(command, start_new_session=True, **kwargs)
        deadline = time.monotonic() + timeout
        waiter = None
        try:
            waiter = ProcessExitWaiter(process, enabled=settings.native_pidfd_wait and redirected_streams(kwargs))
            while True:
                self._check_cancelled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                try:
                    if settings.native_pidfd_wait and redirected_streams(kwargs):
                        waiter.wait(min(.1, remaining))
                        stdout = stderr = None
                    else:
                        stdout, stderr = process.communicate(timeout=min(.1, remaining))
                    completed = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
                    if check:
                        completed.check_returncode()
                    return completed
                except subprocess.TimeoutExpired:
                    continue
        finally:
            try:
                if process.poll() is None:
                    # Terminating the Isolate keeper lets its signal handler reap
                    # the sandbox. The box cleanup below remains unconditional.
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                        waiter.wait(2) if waiter is not None else process.wait(timeout=2)
                    except (ProcessLookupError, subprocess.TimeoutExpired):
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        waiter.wait(2) if waiter is not None else process.wait(timeout=2)
            finally:
                try:
                    if waiter is not None:
                        waiter.close()
                finally:
                    for stream in (process.stdin, process.stdout, process.stderr):
                        if stream is not None:
                            stream.close()

    def _run_isolate_box(
        self, command, cwd, timeout_seconds, stdin, mount_root, memory_limit_mb,
        box_id, environment=None, native_files=None,checker_invocation=None,
    ):
        self._check_cancelled()
        arena = None
        preserve = False
        plan = getattr(self, "_compiler_plan", None)
        pool = getattr(self, "_native_taskfs_pool", None) if plan is None else None
        lease = pool.lease() if pool is not None else None
        if checker_invocation is not None and lease is not None:
            lease=checker_invocation.resource(lease,'arena')
        leased = False
        try:
            if lease is not None:
                arena = lease.__enter__()
                leased = True
            else:
                arena = TaskFilesystem.create(self.work_root / ".taskfs",
                    extra_reserved_bytes=4*1024**3 if plan is not None else 1024**3)
                if checker_invocation is not None:checker_invocation.acquired.add('arena')
            arena.mount_shm(native_shm_bytes())
            mount_root.mkdir(parents=True, exist_ok=True)
            immutable = (Path("/opt/zoj/toolchains"), Path("/usr/local/lib/zoj-jdk"),
                         Path("/usr/local/lib/zoj-python311"))
            source = getattr(self, '_case_template', mount_root)
            stage_tree(source, arena.work, command=command, immutable_roots=immutable)
            if source != mount_root:
                performance.count("reused_templates")
            if checker_invocation is not None:checker_invocation.apply(arena,mount_root,command)
            # A configured /tmp work root needs its inside mountpoint to exist
            # within the replacement /tmp; Isolate never creates descendants
            # in an already-bound directory.
            for inside, outside in [(Path('/tmp'), arena.tmp), (Path('/box'), arena.box)]:
                if inside in mount_root.parents:
                    (outside / mount_root.relative_to(inside)).mkdir(parents=True, exist_ok=True)
            # Original inside paths retain __FILE__, compiler argv and env
            # semantics. Only the outside bind source changes to finite disk.
            completed = self._run_isolate_box_in_arena(
                command, cwd, timeout_seconds, stdin, mount_root, memory_limit_mb,
                box_id, environment=environment, arena=arena,
                **({'native_files':native_files} if native_files is not None else {}),
                **({'checker_invocation':checker_invocation} if checker_invocation is not None else {}))
            if plan is not None and completed.returncode == 0 and not getattr(completed, "execution_error", None):
                try:
                    export_compiler_artifacts(arena.work, mount_root, plan,
                                              per_file_bytes=self.output_limit_bytes)
                except CompilerArtifactLimit as error:
                    completed.returncode = 1
                    completed.stderr = str(error)
            return completed
        except TaskFSCapacityError:
            raise  # Admission retry; never a participant CE/RE/SE verdict.
        except WorkerUnhealthyError:
            preserve = True
            raise
        except TaskFSError as error:
            preserve = True
            quarantine("native_taskfs_infrastructure: " + type(error).__name__)
            raise WorkerUnhealthyError("Native taskFS identity or setup is unconfirmed") from error
        finally:
            if leased:
                lease.__exit__(*sys.exc_info())
            elif arena is not None and not preserve:
                try:
                    arena.close()
                    if checker_invocation is not None:checker_invocation.released.add('arena')
                except TaskFSCleanupError as error:
                    # main may observe the global unhealthy flag before it
                    # harvests this future. Preserve the infrastructure cause
                    # now, without recording paths or submission text.
                    causes = []
                    cause = error
                    while cause is not None and len(causes) < 6:
                        causes.append({"type": type(cause).__name__,
                                       "errno": getattr(cause, "errno", None)})
                        if isinstance(cause, TaskFSError):
                            causes[-1]["message"] = str(cause)[:240]
                        cause = cause.__cause__
                    print("[judge-agent] native taskFS cleanup cause=" +
                          json.dumps(causes, separators=(",", ":")),
                          flush=True)
                    quarantine("native_taskfs_cleanup_unconfirmed")
                    raise WorkerUnhealthyError("Native taskFS cleanup is unconfirmed") from error

    def _run_isolate_box_in_arena(
        self,
        command: list[str],
        cwd: Path,
        timeout_seconds: float,
        stdin: str,
        mount_root: Path,
        memory_limit_mb: int,
        box_id: int,
        environment: dict[str, str] | None = None,
        arena=None,
        native_files: NativeCaseFiles | None = None,
        checker_invocation=None,
    ) -> subprocess.CompletedProcess[str]:
        cwd.mkdir(parents=True, exist_ok=True)
        mount_root.mkdir(parents=True, exist_ok=True)

        meta_dir = None
        stdin_file = stdout_file = stderr_file = None
        isolate_attempted = False
        capture_ready = False
        started_at = time.monotonic()
        if hasattr(arena, "actor_cleanup_confirmed"):
            arena.actor_cleanup_confirmed = False
        try:
            if checker_invocation is not None:
                if native_files is not None:checker_invocation.parent.unhealthy('native_checker_capture_role_conflict')
                checker_invocation.assert_ready()
            meta_dir = tempfile.TemporaryDirectory(prefix="zoj-isolate-meta-")
            meta_path = Path(meta_dir.name) / "meta.txt"
            def stream(**options):
                opened = tempfile.TemporaryFile(**options)
                if native_files is not None:return native_files.track(opened)
                if checker_invocation is not None:return checker_invocation.track(opened)
                return opened
            stdin_file = stream()
            stdout_file = stream(dir=arena.streams)
            stderr_file = stream(dir=arena.streams)
            stdin_file.write(stdin.encode("utf-8", errors="surrogateescape"))
            stdin_file.seek(0)
            isolate_attempted = True
            init = self._run_interruptible_isolate(
                ["/usr/bin/isolate", "--cg", f"--box-id={box_id}", "--init"],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=5,
                check=False,
            )
            if init.returncode != 0:
                failed = subprocess.CompletedProcess(command, init.returncode, init.stdout, init.stderr)
                failed.execution_error = f"isolate:init failed (exit {init.returncode})"
                failed.execution_stage = "isolate:init"
                return failed

            # Isolate changes UID before uploaded code reopens /dev/stdin/out.
            # These inodes are private, unlinked TemporaryFiles: change only
            # the inherited stream access, without exposing a filesystem path.
            os.fchmod(stdin_file.fileno(), 0o444)
            os.fchmod(stdout_file.fileno(), 0o666)
            os.fchmod(stderr_file.fileno(), 0o666)
            effective_command = self._command_with_runtime_limits(command, memory_limit_mb)
            wall_time_seconds = getattr(self, "_dialogue_wall", self._isolate_wall_time_seconds(timeout_seconds))
            run_command = [
                "/usr/bin/isolate",
                "--cg",
                # Wrapper summaries share stderr with the submission unless
                # silenced. Execution status and diagnostics remain in meta.
                "--silent",
                f"--box-id={box_id}",
                f"--meta={meta_path}",
                f"--time={timeout_seconds}",
                f"--wall-time={wall_time_seconds}",
                "--extra-time=0",
                f"--cg-mem={memory_limit_mb * 1024}",
                # Leave space for evidence of byte N+1 even if the program catches EFBIG.
                f"--fsize={self.output_limit_bytes // 1024 + 1}",
                f"--processes={settings.sandbox_pids_limit}",
                *self._isolate_system_dir_args(command),
                f"--dir={mount_root}={arena.work}:rw",
                f"--dir=/box={arena.box}:rw",
                f"--dir=/tmp={arena.tmp}:rw",
                f"--dir=/dev/shm={arena.shm}:rw",
                f"--chdir={cwd}",
                "--env=PATH=/usr/local/bin:/usr/bin:/bin",
                "--env=LANG=C.UTF-8",
                "--env=JAVA_TOOL_OPTIONS=",
                *[f"--env={key}={value}" for key,value in (environment or {}).items()],
                "--run",
                "--",
                *effective_command,
            ]
            launch = getattr(self, "_launch_dialogue", None)
            if launch is not None:
                launch(run_command, stderr_file, stdout_file, arena.work, wall_time_seconds)
            else:
                self._run_interruptible_isolate(
                    run_command,
                    stdin=stdin_file,
                    stdout=stdout_file,
                    stderr=stderr_file,
                    timeout=wall_time_seconds + 5,
                    check=False,
                )
            meta = self._read_isolate_meta(meta_path)
            if (not meta or self._nonnegative_seconds(meta.get("time")) is None
                    or meta.get("status") not in {None, "OK", "RE", "TO", "SG"}):
                completed = self._completed_process(
                    command,
                    127,
                    stdout_file,
                    stderr_file,
                    started_at,
                    fallback_stderr="isolate failed without execution metadata",
                    **({'metadata_only':True} if native_files is not None else {}),
                )
                completed.execution_error = "채점 실행의 측정 정보가 없습니다."
                completed.execution_timing = replace(self._isolate_execution_timing(
                    meta, timeout_seconds, wall_time_seconds,
                ), timeout_origin="unknown")
                return completed
            returncode = self._isolate_returncode(meta)
            output_limit_exceeded = self._exceeds_output_limit(stdout_file, stderr_file) or (
                meta.get("status") == "SG"
                and _sigxfsz is not None
                and meta.get("exitsig") == str(int(_sigxfsz))
            )
            if output_limit_exceeded:
                returncode = 125
            completed = self._completed_process(
                command,
                returncode,
                stdout_file,
                stderr_file,
                started_at,
                memory_kb=self._isolate_memory_kb(meta),
                fallback_stderr=self._isolate_message(meta, returncode),
                measured_runtime_ms=self._isolate_runtime_ms(meta),
                **({'metadata_only':True} if native_files is not None else {}),
            )
            capture_ready = getattr(completed,'native_file_io',False) and not output_limit_exceeded
            completed.execution_timing = self._isolate_execution_timing(
                meta, timeout_seconds, wall_time_seconds,
            )
            completed.output_limit_exceeded = output_limit_exceeded
            # A program can exit 137 or send itself SIGKILL without an OOM.
            completed.isolate_oom_killed = "cg-oom-killed" in meta
            if native_files is not None and capture_ready and returncode == 0 and not completed.isolate_oom_killed:
                native_files.can_compare = True
            return completed
        except FileNotFoundError as error:
            failed = subprocess.CompletedProcess(command, 127, "", str(error))
            failed.execution_error = "isolate:binary unavailable"
            failed.execution_stage = "isolate:launch"
            return failed
        except subprocess.TimeoutExpired:
            completed = self._completed_process(
                command,
                124,
                stdout_file,
                stderr_file,
                started_at,
                fallback_stderr="time limit exceeded",
                **({'metadata_only':True} if native_files is not None else {}),
            )
            completed.execution_timing = self._isolate_execution_timing(
                {}, timeout_seconds, self._isolate_wall_time_seconds(timeout_seconds), watchdog=True,
            )
            completed.execution_error = "채점 실행 감시 시간이 초과되어 측정 결과를 확인하지 못했습니다."
            return completed
        finally:
            performance.cleanup()
            if native_files is not None:
                native_files.finish_invocation(cleanup=lambda:cleanup_isolate_box(box_id),
                    attempted=isolate_attempted,ready=capture_ready,arena=arena,
                    stdout=stdout_file,stderr=stderr_file,stdin=stdin_file,meta_dir=meta_dir)
            elif checker_invocation is not None:
                checker_invocation.finish_invocation(cleanup=lambda:cleanup_isolate_box(box_id),
                    attempted=isolate_attempted,arena=arena,stdout=stdout_file,stderr=stderr_file,
                    stdin=stdin_file,meta_dir=meta_dir)
            else:
                try:
                    if isolate_attempted:
                        cleanup_isolate_box(box_id)
                finally:
                    # Attempt every close even if setup or another close failed.
                    # A pooled disk cannot be returned with a forgotten open inode.
                    with ExitStack() as resources:
                        if meta_dir is not None:
                            resources.callback(meta_dir.cleanup)
                        for stream in (stderr_file, stdout_file, stdin_file):
                            if stream is not None:
                                resources.callback(stream.close)
                if hasattr(arena, "actor_cleanup_confirmed"):
                    arena.actor_cleanup_confirmed = True

    def _next_isolate_box_id(self) -> int:
        count = max(1, settings.isolate_box_id_count)
        seed = os.getpid() + next(_isolate_box_counter)
        return settings.isolate_box_id_base + (seed % count)

    def _read_isolate_meta(self, path: Path) -> dict[str, str]:
        if not path.exists():
            return {}
        meta: dict[str, str] = {}
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            key, _, value = line.partition(":")
            if key:
                meta[key.strip()] = value.strip()
        return meta

    def _isolate_returncode(self, meta: dict[str, str]) -> int:
        if "cg-oom-killed" in meta:
            return 137
        status = meta.get("status", "")
        if status == "TO":
            return 124
        if status == "SG":
            signal_number = int(meta.get("exitsig") or signal.SIGKILL)
            if _sigxfsz is not None and signal_number == int(_sigxfsz):
                return 125
            return 137 if signal_number == signal.SIGKILL else -signal_number
        if status and status not in {"OK", "RE"}:
            return 127
        try:
            return int(meta.get("exitcode") or 0)
        except ValueError:
            return 127

    def _isolate_runtime_ms(self, meta: dict[str, str]) -> int | None:
        return self._seconds_to_ms(self._nonnegative_seconds(meta.get("time")))

    @staticmethod
    def _nonnegative_seconds(value: object) -> float | None:
        if isinstance(value, bool) or value is None:
            return None
        try:
            parsed = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return parsed if math.isfinite(parsed) and 0 <= parsed <= 86400 else None

    @classmethod
    def _seconds_to_ms(cls, value: object) -> int | None:
        parsed = cls._nonnegative_seconds(value)
        return int(parsed * 1000) if parsed is not None else None

    def _isolate_execution_timing(
        self, meta: dict[str, str], cpu_limit_seconds: float,
        wall_limit_seconds: float, watchdog: bool = False,
    ) -> ExecutionTiming:
        cpu = self._nonnegative_seconds(meta.get("time"))
        wall = self._nonnegative_seconds(meta.get("time-wall"))
        limit = self._nonnegative_seconds(cpu_limit_seconds)
        wall_limit = self._nonnegative_seconds(wall_limit_seconds)
        status = meta.get("status")
        origin = None
        if watchdog:
            origin = "watchdog"
        elif status == "TO":
            origin = "unknown"
            if cpu is not None and limit is not None and limit > 0:
                if cpu >= limit:
                    origin = "cpu"
                elif wall is not None and wall_limit is not None and wall_limit > 0 and wall >= wall_limit:
                    origin = "wall"
        elif not meta:
            origin = "unknown"
        return ExecutionTiming(cpu, wall, limit, wall_limit, origin, status=status)

    def _isolate_memory_kb(self, meta: dict[str, str]) -> int | None:
        for key in ("cg-mem", "max-rss"):
            try:
                value = int(meta.get(key, "0"))
            except (ValueError, TypeError):
                continue
            if value > 0:
                return value
        return None

    def _isolate_message(self, meta: dict[str, str], returncode: int) -> str:
        if meta.get("status") == "TO":
            return "time limit exceeded"
        if "cg-oom-killed" in meta:
            return "memory limit exceeded"
        return meta.get("message", "")

    def _isolate_wall_time_seconds(self, timeout_seconds: float) -> float:
        # CPU time is the official limit. Wall time is only a deadlock/sleep guard,
        # so leave room for scheduler contention while parallel cases are running.
        return max(timeout_seconds * 3, timeout_seconds + 2, 0.1)

    def _is_memory_limit_result(
        self,
        completed: subprocess.CompletedProcess[str],
    ) -> bool:
        if (completed.returncode in {137, -signal.SIGKILL}
                and getattr(completed, "isolate_oom_killed", None) is not False):
            return True

        command = list(completed.args) if isinstance(completed.args, list) else []
        executable = Path(str(command[0])).name if command else ""
        if executable in {"pypy3", "python3", "python3.11", "python3.13", "python3.14"}:
            return bool(re.search(r"(?m)^MemoryError(?::.*)?$", completed.stderr or "")) or "Fatal RPython error: out of memory" in (completed.stderr or "")
        if executable in {"node", "Main"}:
            text = (completed.stderr or "") + (completed.stdout or "")
            markers = ("FATAL ERROR: Reached heap limit", "FATAL ERROR: Ineffective mark-compacts", "Out of memory.", "System.OutOfMemoryException")
            if any(marker in text for marker in markers):
                return True
        if executable != "java":
            return False

        output = "\n".join([completed.stderr or "", completed.stdout or ""])
        java_memory_errors = (
            "java.lang.OutOfMemoryError",
            "Java heap space",
            "GC overhead limit exceeded",
            "Could not reserve enough space",
            "Native memory allocation (mmap) failed",
            "There is insufficient memory for the Java Runtime Environment",
        )
        return any(marker in output for marker in java_memory_errors)

    def _command_with_runtime_limits(self, command: list[str], memory_limit_mb: int) -> list[str]:
        return with_runtime_limits(command, memory_limit_mb)

    def _java_heap_mb(self, memory_limit_mb: int) -> int:
        return jvm_heap_mb(memory_limit_mb)

    def _isolate_system_dir_args(self, command: list[str]) -> list[str]:
        executable = Path(command[0]).name if command else ""
        paths = [
            Path("/bin"),
            Path("/lib"),
            Path("/lib64"),
            Path("/usr"),
            Path("/opt/zoj/toolchains"),
        ]
        if executable in {"rustc", "go"}:
            paths.append(Path("/etc/alternatives"))
        if executable in {"java", "javac"}:
            paths.extend(
                [
                    Path("/etc/alternatives"),
                    Path("/etc/java-17-openjdk"),
                    Path("/etc/java-21-openjdk"),
                ]
            )

        args: list[str] = []
        seen: set[Path] = set()
        for path in paths:
            if path in seen or not path.exists():
                continue
            seen.add(path)
            args.append(f"--dir={path}={path}")
        return args

    def _local_resource_limits(self, memory_limit_mb: int):
        try:
            import resource
        except ImportError:
            return None

        def apply_limits() -> None:
            memory_bytes = memory_limit_mb * 1024 * 1024
            try:
                resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))
            except (ValueError, OSError):
                pass
            try:
                resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
            except (ValueError, OSError):
                pass

        return apply_limits

    def _terminate_process(self, process: subprocess.Popen[bytes]) -> None:
        try:
            process.kill()
            process.wait(timeout=2)
        except Exception:
            pass

    def _completed_process(
        self,
        command: list[str],
        returncode: int,
        stdout_file,
        stderr_file,
        started_at: float | None = None,
        memory_kb: int | None = None,
        fallback_stderr: str = "",
        measured_runtime_ms: int | None = None,
        metadata_only: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        stdout = "" if metadata_only else self._read_limited_text(stdout_file)
        stderr = fallback_stderr if metadata_only else self._read_limited_text(stderr_file) or fallback_stderr
        completed = subprocess.CompletedProcess(command, returncode, stdout, stderr)
        if metadata_only:
            completed.native_file_io = True
        stdout_file.seek(0)
        prefix = stdout_file.read(getattr(self, "output_capture_limit_bytes", MAX_CASE_OUTPUT_BYTES))
        completed.stdout_prefix = prefix.encode("utf-8") if isinstance(prefix, str) else prefix
        completed.stdout_size = self._file_size(stdout_file)
        wall_runtime_ms = max(0, int((time.monotonic() - started_at) * 1000)) if started_at is not None else None
        completed.runtime_ms = measured_runtime_ms if measured_runtime_ms is not None else wall_runtime_ms
        completed.wall_runtime_ms = wall_runtime_ms
        # RUSAGE_CHILDREN also includes earlier and concurrent executions.
        # Keep a missing measurement unknown rather than attributing another run's peak.
        completed.memory_kb = memory_kb
        return completed

    def _memory_sample_kb(self, pid: int, mode: str, sandbox_container_id: str | None) -> int | None:
        return self._process_rss_kb(pid)

    def _process_rss_kb(self, pid: int) -> int | None:
        try:
            completed = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=0.2, check=False)
            value = completed.stdout.strip().splitlines()[-1].strip() if completed.stdout.strip() else ""
            return int(value) if value else None
        except Exception:
            return None

    def _max_metric(self, current: int | None, candidate: int | None) -> int | None:
        if candidate is None:
            return current
        if current is None:
            return candidate
        return max(current, candidate)

    def _remove_tree(self, path: Path) -> None:
        for attempt in range(5):
            try:
                shutil.rmtree(path)
                return
            except FileNotFoundError:
                return
            except OSError:
                if attempt == 4:
                    shutil.rmtree(path, ignore_errors=True)
                    return
                time.sleep(0.1 * (attempt + 1))

    def _execution_result(
        self,
        status: str,
        message: str | None = None,
        failed_testcase_order: int | None = None,
        completed: subprocess.CompletedProcess[str] | None = None,
        runtime_ms: int | None = None,
        memory_kb: int | None = None,
    ) -> ExecutionResult:
        return ExecutionResult(
            status,
            re.sub(r"[\ud800-\udfff]", "\ufffd", message) if message is not None else None,
            failed_testcase_order,
            runtime_ms=self._max_metric(runtime_ms, getattr(completed, "runtime_ms", None) if completed else None),
            memory_kb=self._max_metric(memory_kb, getattr(completed, "memory_kb", None) if completed else None),
        )

    def _read_limited_text(self, file) -> str:
        limit = getattr(self, "text_capture_limit_bytes", self.output_limit_bytes)
        if getattr(self, "text_capture_tail", False):
            file.seek(0, 2)
            file.seek(max(0, file.tell() - limit))
        else:
            file.seek(0)
        data = file.read(limit)
        if isinstance(data, str):
            return data
        # Keep invalid bytes distinct from an actual Unicode replacement
        # character during judging. Only bounded display strings are sanitized.
        return data.decode("utf-8", errors="surrogateescape")

    def _file_size(self, file) -> int:
        return os.fstat(file.fileno()).st_size

    def _exceeds_output_limit(self, *files) -> bool:
        return any(self._file_size(file) > self.output_limit_bytes for file in files)
