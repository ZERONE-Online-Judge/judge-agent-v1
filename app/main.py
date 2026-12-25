import faulthandler
import copy
import json
from app.performance import Performance
import signal
import sys
import time
import traceback
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack
from threading import Event, Thread

from app.backend_client import BackendClient, BackendError
from app.prepared_protocol import CHECKER_PROTOCOL, BUNDLE_PROTOCOL
from app import interactive
from app.executor import (FULL_VERIFICATION, ZOJ_FULL_VERIFICATION, ZOJ_SUBTASKS,
    REFERENCE_OUTPUT, REFERENCE_BATCH, REFERENCE_BATCH_CAPACITY, ReferenceBatchCapacityError,
    JudgeExecutor, cleanup_isolate_box)
from app.editor_executor import EditorExecutor, cleanup_editor_containers
from app.editor_protocol import PROTOCOL, BATCH_PROTOCOL
from app.log_forwarder import LogForwarder
from app.settings import settings
from app.workspace_registry import WorkspaceRegistry
from app.taskfs import recover as recover_taskfs, TaskFSCapacityError
from app.memory_pool import ResourceCapacityError, WorkerUnhealthyError, check_healthy

import subprocess

def cleanup_isolate_boxes() -> None:
    start = settings.isolate_box_id_base
    end = start + settings.isolate_box_id_count

    print(f"[judge-agent] cleaning isolate boxes {start}~{end - 1}")

    for box_id in range(start, end):
        cleanup_isolate_box(box_id, timeout_seconds=2)


def reference_batch_capabilities(executor):
    return ([REFERENCE_BATCH] if executor.sandbox_mode == "isolate"
            and settings.total_slots == 1 else [])


def judge_one(client: BackendClient, executor: JudgeExecutor, job: dict, editor_executor=None) -> None:
    resources = ExitStack()
    stop_keepalive = Event()
    lease_lost = Event()

    def check_lease() -> None:
        if lease_lost.is_set():
            raise BackendError(409, "lease_conflict", "채점 작업의 소유권이 만료되었거나 다른 채점기로 이동했습니다.")

    def handle_backend_error(error: RuntimeError) -> None:
        if isinstance(error, BackendError):
            if error.lease_lost:
                lease_lost.set()
                stop_keepalive.set()
            if error.permanent:
                raise error

    def keepalive() -> None:
        interval = 3.0 if job.get("task_type") in (PROTOCOL, BATCH_PROTOCOL) else 30.0
        while not stop_keepalive.wait(interval):
            try:
                client.renew_lease(
                    job_id=job["judge_job_id"],
                    lease_token=job["lease_token"],
                )
            except RuntimeError as error:
                print(f"[judge-agent] lease renew failed for {job['judge_job_id']}: {error}")
                if isinstance(error, BackendError) and error.lease_lost:
                    lease_lost.set()
                    stop_keepalive.set()

    progress_last_sent = None

    def report_progress(status: str, progress_current: int | None, progress_total: int | None,
                        progress_phase: str | None = None) -> None:
        nonlocal progress_last_sent
        check_lease()
        # Ordinary ICPC/mock jobs have no per-case evidence to batch. Keep
        # their counters current without one synchronous HTTP request per case.
        # Phase changes and boundary counts still reach Core immediately.
        if (type(progress_current) is int and type(progress_total) is int
                and 0 <= progress_current <= progress_total
                and progress_last_sent is not None):
            previous_status, previous_current, previous_total, previous_phase, sent_at = (
                progress_last_sent
            )
            if (status == previous_status and progress_total == previous_total
                    and progress_phase == previous_phase and type(previous_current) is int
                    and 0 <= previous_current <= progress_total
                    and progress_current not in (0, 1, progress_total)
                    and 0 <= progress_current - previous_current < 16
                    and time.monotonic() - sent_at < .5):
                return
        try:
            client.report_progress(
                job_id=job["judge_job_id"],
                lease_token=job["lease_token"],
                status=status,
                progress_current=progress_current,
                progress_total=progress_total,
                progress_phase=progress_phase,
            )
            # Failed reports must not postpone the next retry or phase update.
            progress_last_sent = (
                status, progress_current, progress_total, progress_phase, time.monotonic()
            )
        except RuntimeError as error:
            print(f"[judge-agent] progress report failed for {job['judge_job_id']}: {error}")
            handle_backend_error(error)

    keepalive_thread = Thread(target=keepalive, daemon=True)
    keepalive_thread.start()
    try:
        check_lease()
        if job.get('task_type') == CHECKER_PROTOCOL:
            from app.prepared_checker import build, CheckerBuildError
            runner = __import__('copy').copy(executor)
            runner._cancelled = lease_lost.is_set
            try:
                with build(runner, job) as archive:
                    for attempt in range(3):
                        check_lease()
                        try:
                            client.report_checker_build(job['judge_job_id'], job['lease_token'], archive=archive)
                            break
                        except RuntimeError as error:
                            handle_backend_error(error)
                            if attempt == 2:
                                raise
                            time.sleep(1)
            except CheckerBuildError as error:
                client.report_checker_build(job['judge_job_id'], job['lease_token'], error=str(error))
            return
        if job.get('task_type') == BUNDLE_PROTOCOL:
            from app.prepared_io import bundle_reader
            runner = __import__('copy').copy(executor)
            runner._cancelled = lease_lost.is_set
            with bundle_reader(runner, job) as ready:
                value = getattr(ready, '_prepared_bundle_reader', None) is not None
                client.report_prepared_bundle(job['judge_job_id'], job['lease_token'], value)
            return
        if job.get("task_type") in (PROTOCOL, BATCH_PROTOCOL):
            if not editor_executor:
                raise RuntimeError("Editor executor is missing")
            value = editor_executor.execute(job, cancelled=stop_keepalive.is_set)
            for attempt in range(3):
                check_lease()
                try:
                    client.report_editor_result(job["judge_job_id"], job["lease_token"], result=value)
                    break
                except RuntimeError as error:
                    handle_backend_error(error)
                    if attempt == 2:
                        raise
                    time.sleep(1)
            status = "batch-completed" if job.get("task_type") == BATCH_PROTOCOL else value["status"]
            print(f"[judge-agent] reported Editor task {job['judge_job_id']} status={status}")
            return
        pending_cases = []
        case_last_sent = time.monotonic()
        def report_case(value, current, total):
            nonlocal case_last_sent
            check_lease()
            pending_cases.append(value)
            if current != 1 and current != total and len(pending_cases) < 16 and time.monotonic() - case_last_sent < .5:
                return
            try:
                client.report_progress(job["judge_job_id"], job["lease_token"], "judging", current, total,
                                       testcase_results=list(pending_cases))
                pending_cases.clear()
                case_last_sent = time.monotonic()
            except RuntimeError as error:
                print(f"[judge-agent] testcase progress report failed: {error}")
                handle_backend_error(error)
        runner = executor
        if "reference_output_batch" in job:
            runner = resources.enter_context(executor.reference_batch(job, cancelled=lease_lost.is_set))
        measured = isinstance(runner, JudgeExecutor) and getattr(runner, "sandbox_mode", None) == "isolate"
        if measured:
            runner = copy.copy(runner)
            runner._performance = Performance()
        result = runner.judge(job, progress=report_progress, case_progress=report_case,
                                cancelled=lease_lost.is_set)
        report = dict(
            job_id=job["judge_job_id"],
            lease_token=job["lease_token"],
            final_status=result.status,
            compile_message=result.message if result.status == "compile_error" else None,
            judge_message=result.message,
            failed_testcase_order=result.failed_testcase_order,
            runtime_ms=result.runtime_ms,
            memory_kb=result.memory_kb,
            **({"testcase_results": result.testcase_results} if result.testcase_results is not None else {}),
        )
        if job.get("operator_capture") and getattr(result, "operator_cases", None):
            report["operator_cases"] = result.operator_cases
        if measured:
            details = runner._performance.result()
            report['performance'] = details
            summary = {k: v for k,v in details.items() if k != 'spans'}
            print(f"[judge-agent] job={job['judge_job_id']} stage=performance " +
                  json.dumps(summary, separators=(',', ':')), flush=True)
        attempts = 3 if result.testcase_results is not None else 1
        for attempt in range(attempts):
            check_lease()
            try:
                client.report_result(**report)
                break
            except RuntimeError as error:
                handle_backend_error(error)
                if attempt == attempts - 1:
                    raise
                time.sleep(1)
        print(f"[judge-agent] reported {job['judge_job_id']} status={result.status}")
    except ReferenceBatchCapacityError:
        # This is an operational reference-batch admission error, never a
        # participant verdict. Editor retries smaller groups, preserving every
        # original per-case limit and the original singleton fallback.
        # A sibling's later cleanup failure still takes precedence over split.
        check_healthy()
        check_lease()
        client.report_result(job_id=job["judge_job_id"], lease_token=job["lease_token"],
            final_status="system_error", compile_message=None, judge_message=REFERENCE_BATCH_CAPACITY,
            failed_testcase_order=None, runtime_ms=None, memory_kb=None)
        return
    except (TaskFSCapacityError, ResourceCapacityError):
        # No participant verdict: stop renewal and let Core lease expiry
        # perform its existing immutable-assignment retry.
        print(f"[judge-agent] admission deferred job={job['judge_job_id']}: host capacity unavailable", flush=True)
        return
    except WorkerUnhealthyError as error:
        # No participant verdict is inferred from uncertain sandbox health.
        # Stop lease renewal; Core retains ownership of expiry/retry policy.
        print(f"[judge-agent] quarantined job={job['judge_job_id']}: {error}", flush=True)
        raise
    except Exception as error:
        if lease_lost.is_set() or (isinstance(error, BackendError) and error.lease_lost):
            print(f"[judge-agent] stopped {job['judge_job_id']}: 채점 작업의 소유권을 잃어 결과 보고를 중단했습니다. {error}")
            return
        message = str(error) if isinstance(error, BackendError) else "".join(traceback.format_exception_only(type(error), error)).strip()
        try:
            check_lease()
            if job.get('task_type') == CHECKER_PROTOCOL:
                client.report_checker_build(job['judge_job_id'],job['lease_token'],error=message[-2048:])
                return
            if job.get('task_type') == BUNDLE_PROTOCOL:
                client.report_prepared_bundle(job['judge_job_id'],job['lease_token'],False)
                return
            if job.get("task_type") in (PROTOCOL, BATCH_PROTOCOL):
                client.report_editor_result(job["judge_job_id"], job["lease_token"], error=message[-4000:])
                print(f"[judge-agent] reported Editor task {job['judge_job_id']} failed")
                return
            client.report_result(
                job_id=job["judge_job_id"],
                lease_token=job["lease_token"],
                final_status="system_error",
                compile_message=None,
                judge_message=message[-4000:],
                failed_testcase_order=None,
                runtime_ms=None,
                memory_kb=None,
            )
            print(f"[judge-agent] reported {job['judge_job_id']} status=system_error error={message}")
        except Exception as report_error:
            print(f"[judge-agent] result report failed for {job['judge_job_id']}: {report_error}")
        raise
    finally:
        try:
            resources.close()
        finally:
            stop_keepalive.set()
            keepalive_thread.join(timeout=1)


def main() -> None:
    # Local mode exists for explicit developer tests, never online capability.
    if settings.sandbox_mode != "isolate" or settings.checker_sandbox_mode != "isolate":
        raise RuntimeError("online judge requires isolate for compilers and checkers")
    with WorkspaceRegistry(settings.work_root).instance():
        return _run_main()


def _run_main() -> None:
    import hashlib
    from app.runtime_policy import runtime_fingerprint
    from app.judge_catalog import PROFILES, INTERNAL_PROFILE_IDS
    faulthandler.register(signal.SIGUSR1, file=sys.stderr, all_threads=True)
    cleanup_isolate_boxes()
    cleanup_editor_containers(settings.node_name)
    filesystems = recover_taskfs(settings.work_root / ".taskfs")
    if filesystems["failed"] or filesystems["invalid"]:
        from app.memory_pool import quarantine
        quarantine("taskfs_startup_cleanup_unconfirmed")
        raise WorkerUnhealthyError("TaskFS startup cleanup is unconfirmed")
    recovered = WorkspaceRegistry(settings.work_root).sweep()
    print(f"[judge-agent] recovered workspaces {recovered}", flush=True)
    client = BackendClient()
    executor = JudgeExecutor()
    editor_executor = EditorExecutor()
    execution_revision = hashlib.sha256(((editor_executor.revision or "") + runtime_fingerprint()).encode()).hexdigest()
    while True:
        check_healthy()
        try:
            node_id = client.register_node([*editor_executor.capabilities, FULL_VERIFICATION, ZOJ_FULL_VERIFICATION, ZOJ_SUBTASKS, REFERENCE_OUTPUT, *([interactive.PROTOCOL] if interactive.supported(executor) else []), *reference_batch_capabilities(executor), CHECKER_PROTOCOL, BUNDLE_PROTOCOL, "judge-icpc-languages-v1", "judge-zoj-runtime-v1"],
                                           execution_revision,
                                           [*(p["profile_id"] for p in PROFILES.values()),
                                            *(INTERNAL_PROFILE_IDS if editor_executor.capabilities else [])])
            break
        except RuntimeError as error:
            print(f"[judge-agent] register failed: {error}")
            time.sleep(max(settings.poll_interval_seconds, 1.0))

    log_forwarder = LogForwarder(client, node_id)
    log_forwarder.start()
    try:
        print(f"[judge-agent] registered node={settings.node_name} id={node_id} slots={settings.total_slots}")

        with ThreadPoolExecutor(max_workers=settings.total_slots) as pool:
            running = set()
            last_heartbeat = 0.0
            while True:
                check_healthy()
                now = time.monotonic()
                if now - last_heartbeat >= max(settings.heartbeat_interval_seconds, 0.5):
                    try:
                        client.heartbeat(node_id, len(running))
                        last_heartbeat = now
                    except RuntimeError as error:
                        print(f"[judge-agent] heartbeat failed: {error}")

                done = set()
                if running:
                    done, running = wait(running, timeout=0, return_when=FIRST_COMPLETED)
                for future in done:
                    try:
                        future.result()
                    except WorkerUnhealthyError:
                        # Restart must confirm owned sandbox cleanup before
                        # it can register again; never claim after a leak.
                        raise
                    except Exception as error:
                        print(f"[judge-agent] job worker failed: {error}")

                free_slots = settings.total_slots - len(running)
                if free_slots > 0:
                    check_healthy()
                    try:
                        claimed = client.claim(node_id, free_slots)
                    except RuntimeError as error:
                        print(f"[judge-agent] claim failed: {error}")
                        time.sleep(settings.poll_interval_seconds)
                        continue
                    # A claim already in flight may return after another job
                    # quarantines the node. Do not execute its returned leases.
                    check_healthy()
                    for job in claimed:
                        print(f"[judge-agent] claimed {job['judge_job_id']} submission={job['submission']['submission_id']}")
                        running.add(pool.submit(judge_one, client, executor, job, editor_executor))

                    if settings.run_once and not claimed and not running:
                        print("[judge-agent] run once completed: no pending jobs")
                        return

                if settings.run_once and not running:
                    print("[judge-agent] run once completed")
                    return

                time.sleep(settings.poll_interval_seconds)
    finally:
        log_forwarder.close()


if __name__ == "__main__":
    main()
