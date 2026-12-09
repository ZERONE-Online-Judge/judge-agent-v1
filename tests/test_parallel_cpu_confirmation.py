"""Serial CPU-TLE confirmation preserves barriers, CPU identity and evidence."""
from collections import Counter
from concurrent.futures import CancelledError, ThreadPoolExecutor
from dataclasses import replace
import json
import os
import subprocess
import sys
from threading import Event, Lock

import pytest

from app import executor as module
from app.cpu_pool import CpuPool
from app.executor import ExecutionResult, ExecutionTiming, JudgeExecutor, TestcaseRunResult as Case
from app.memory_pool import WorkerUnhealthyError


def evidence(origin="cpu", cpu=1.013):
    return ExecutionTiming(cpu if origin == "cpu" else .1, 3.1, 1., 3., origin, status="TO")


def result(order=1, status="accepted", *, timing=None, cpu=None, box=None, runtime=12):
    return Case(order, ExecutionResult(status, failed_testcase_order=None if status == "accepted" else order,
                                      runtime_ms=runtime, memory_kb=1024), timing=timing,
                guest_cpu=cpu, isolate_box_id=box)


@pytest.fixture(autouse=True)
def opt_in(monkeypatch):
    monkeypatch.setattr(module, "settings", replace(module.settings, parallel_cpu_tle_confirmation=True))


def executor(tmp_path, monkeypatch, *, rolling=False, parallelism=2):
    monkeypatch.setattr(module, "settings", replace(module.settings, native_rolling_testcases=rolling))
    value = JudgeExecutor(tmp_path, sandbox_mode="isolate", testcase_parallelism=parallelism)
    monkeypatch.setattr(value, "_prepare_checker", lambda *_: None)
    return value


def run(value, tmp_path, *, count=4, collect=False, **callbacks):
    job = {"judge_job_id": "public-cpu-confirmation"}
    if collect:
        job.update(scoring_mode="ioi", collect_all_results=True)
    return value._run_testcases(["public-fixture"], tmp_path, job,
                               [{"display_order": index} for index in range(1, count + 1)],
                               "public-source-hash", **callbacks)


def test_flag_defaults_off_without_environment():
    env = {key: value for key, value in os.environ.items() if key != "JUDGE_PARALLEL_CPU_TLE_CONFIRMATION"}
    output = subprocess.check_output([sys.executable, "-B", "-c",
        "from app.settings import settings; print(int(settings.parallel_cpu_tle_confirmation))"], env=env)
    assert output.strip() == b"0"


def test_flag_changes_fingerprint_without_changing_other_policy(monkeypatch):
    from app import runtime_policy as policy, settings as settings_module, taskfs_flush
    monkeypatch.setattr(policy, "verify_go_cache_helper", lambda: None)
    monkeypatch.setattr(policy, "verify_go_telemetry_config", lambda: None)
    monkeypatch.setattr(taskfs_flush, "verify_flush_helper", lambda: {"binary_sha256": "fixed"})
    monkeypatch.setattr(policy, "TOOLS", {})
    before_settings = replace(settings_module.settings, parallel_cpu_tle_confirmation=False)
    monkeypatch.setattr(settings_module, "settings", before_settings)
    before = policy.runtime_fingerprint()
    monkeypatch.setattr(settings_module, "settings", replace(before_settings, parallel_cpu_tle_confirmation=True))
    assert policy.runtime_fingerprint() != before
    assert before_settings.testcase_parallelism == settings_module.settings.testcase_parallelism
    assert before_settings.memory_budget_mb == settings_module.settings.memory_budget_mb


@pytest.mark.parametrize("enabled,workers,expected", [(False, 2, False), (True, 1, False), (True, 2, True)])
def test_only_enabled_parallel_cpu_timeouts_extend_existing_predicate(tmp_path, monkeypatch, enabled, workers, expected):
    value = executor(tmp_path, monkeypatch)
    monkeypatch.setattr(module, "settings", replace(module.settings, parallel_cpu_tle_confirmation=enabled))
    initial = result(status="time_limit_exceeded", timing=evidence())
    assert value._needs_timeout_confirmation(initial, worker_count=workers) is expected
    assert not value._needs_timeout_confirmation(replace(initial, attempts=2), worker_count=workers)
    for origin in ("wall", "unknown", "watchdog"):
        assert value._needs_timeout_confirmation(replace(initial, timing=evidence(origin)), worker_count=workers)
    for status in ("accepted", "wrong_answer", "runtime_error", "memory_limit_exceeded", "output_limit_exceeded"):
        assert not value._needs_timeout_confirmation(replace(initial, result=replace(initial.result, status=status)),
                                                    worker_count=workers)


@pytest.mark.parametrize("limit,cpu,expected", [
    (1., 1., True), (1., 1.001, True), (1., 1.089999, True), (1., 1.09, True),
    (1., 1.090001, False), (1., 1.4, False), (1., 10., False),
    (.3, .39, True), (.3, .390001, False),
    (5., 5.09, True), (5., 5.091, False),
])
def test_cpu_confirmation_only_rechecks_within_90ms_of_applied_limit(tmp_path, monkeypatch, limit, cpu, expected):
    value = executor(tmp_path, monkeypatch)
    initial = result(status="time_limit_exceeded", runtime=999999,
                     timing=ExecutionTiming(cpu, 50., limit, 60., "cpu", status="TO"))
    assert value._needs_timeout_confirmation(initial, worker_count=2) is expected
    assert initial.result.status == "time_limit_exceeded"


@pytest.mark.parametrize("rolling", [False, True])
@pytest.mark.parametrize("collect", [False, True])
def test_clear_cpu_tle_is_final_without_a_second_invocation(tmp_path, monkeypatch, rolling, collect):
    value = executor(tmp_path, monkeypatch, rolling=rolling)
    calls, phases = Counter(), []
    def execute(*args):
        order = args[3]["display_order"]
        calls[order] += 1
        return (result(order, "time_limit_exceeded", timing=evidence(cpu=1.1), runtime=1100)
                if order == 1 else result(order))
    monkeypatch.setattr(value, "_run_single_testcase", execute)
    def progress(*args, **kwargs):
        phases.append(kwargs.get("progress_phase"))
    final = run(value, tmp_path, collect=collect, progress=progress)
    assert final.status == "time_limit_exceeded" and final.runtime_ms == 1100
    assert calls[1] == 1 and "tle_confirmation" not in phases
    if collect:
        assert len(final.testcase_results) == 4
        assert final.testcase_results[0]["attempts"] == 1
        assert "initial_attempt" not in final.testcase_results[0]


def test_narrow_pool_reuses_original_box_lock_and_does_not_reconfigure(tmp_path):
    pool = CpuPool(100, 2, tmp_path / "locks", cpus=[0, 1, 2])
    config = tmp_path / "isolate"
    config.write_text("num_boxes = 102\n")
    pool.configure_isolate(config)
    before = config.read_bytes()
    narrow = pool.single_cpu(2)
    assert narrow.base == 101 and narrow.cpus == [2] and narrow.lock_root == pool.lock_root
    assert pool.base == 100 and pool.cpus == [1, 2] and config.read_bytes() == before
    with pool.lease() as first:
        with pool.lease() as second:
            assert first == (100, 1) and second == (101, 2)
            cancelled, entering, acquired = Event(), Event(), Event()
            with ThreadPoolExecutor(max_workers=1) as worker:
                def lease():
                    entering.set()
                    with narrow.lease(cancelled=cancelled.is_set):
                        acquired.set()
                        pytest.fail("Narrow pool bypassed the original CPU lock")
                future = worker.submit(lease)
                try:
                    assert entering.wait(2)
                    assert not acquired.wait(.1)
                finally:
                    cancelled.set()
                with pytest.raises(CancelledError):
                    future.result(timeout=2)
    with narrow.lease() as actual:
        assert actual == (101, 2)


@pytest.mark.parametrize("cpu", [None, True, "2", -1, 0, 3])
def test_narrow_pool_rejects_unknown_cpu_mapping(tmp_path, cpu):
    pool = CpuPool(100, 2, tmp_path, cpus=[0, 1, 2])
    with pytest.raises(RuntimeError, match="original pool"):
        pool.single_cpu(cpu)


def test_completed_and_case_record_actual_submission_lease_not_checker_cpu(tmp_path, monkeypatch):
    value = executor(tmp_path, monkeypatch)
    value.cpu_pool = CpuPool(100, 2, tmp_path / "locks", cpus=[0, 1, 2])
    completed = subprocess.CompletedProcess(["fixture"], 0, "ok\n", "")
    completed.execution_timing = ExecutionTiming(.12, .2, 1., 3., status="OK")
    completed.runtime_ms, completed.memory_kb = 120, 1024
    monkeypatch.setattr(value, "_run_isolate_box", lambda *args, **kwargs: completed)
    with value.cpu_pool.lease():
        actual = value._run_isolate_command(["fixture"], tmp_path, 1., "", tmp_path, 64)
    assert actual.guest_cpu == 2 and actual.isolate_box_id == 101
    monkeypatch.setattr(value, "_run_command", lambda *args, **kwargs: actual)
    monkeypatch.setattr(value, "_runtime_artifact_paths", lambda *_: ())
    monkeypatch.setattr(value, "_case_text", lambda case, kind: "ok\n" if kind == "output" else "")
    def checker(*args, **kwargs):
        # A later checker lease must never overwrite the submission's identity.
        actual.guest_cpu, actual.isolate_box_id = 1, 100
        return ExecutionResult("accepted")
    monkeypatch.setattr(value, "_run_checker", checker)
    case = value._run_single_testcase_impl(["fixture"], tmp_path,
        {"submission": {"language": "cpp17"}}, {"display_order": 1, "input": "", "output": "ok\n"},
        object(), "sha", None)
    assert case.guest_cpu == 2 and case.isolate_box_id == 101 and case.result.status == "accepted"


@pytest.mark.parametrize("rolling", [False, True])
@pytest.mark.parametrize("collect", [False, True])
def test_cpu_confirmation_drains_all_actors_and_pauses_admission(tmp_path, monkeypatch, rolling, collect):
    value = executor(tmp_path, monkeypatch, rolling=rolling)
    second_started, first_returned, release_second, retry_started, third_started = (Event() for _ in range(5))
    calls, lock, active = Counter(), Lock(), 0

    def execute(*args):
        nonlocal active
        order = args[3]["display_order"]
        with lock:
            calls[order] += 1
            attempt = calls[order]
            active += 1
        try:
            if order == 2:
                second_started.set()
                assert release_second.wait(3)
            elif order == 1 and attempt == 1:
                assert second_started.wait(2)
                first_returned.set()
                return result(order, "time_limit_exceeded", timing=evidence())
            elif order == 1:
                with lock:
                    assert active == 1
                assert release_second.is_set()
                retry_started.set()
            elif order == 3:
                assert retry_started.is_set()
                third_started.set()
            return result(order)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(value, "_run_single_testcase", execute)
    with ThreadPoolExecutor(max_workers=1) as caller:
        future = caller.submit(run, value, tmp_path, collect=collect)
        try:
            assert first_returned.wait(2)
            assert not retry_started.wait(.1) and not third_started.is_set()
        finally:
            release_second.set()
        final = future.result(timeout=4)
    assert final.status == "accepted" and calls == Counter({1: 2, 2: 1, 3: 1, 4: 1}) and active == 0


@pytest.mark.parametrize("rolling", [False, True])
@pytest.mark.parametrize("final_status", ["accepted", "time_limit_exceeded", "runtime_error", "unknown_tle"])
@pytest.mark.parametrize("final_runtime", [520, 1020])
def test_confirmation_uses_same_cpu_and_records_both_attempts_without_min_selection(
        tmp_path, monkeypatch, capsys, rolling, final_status, final_runtime):
    value = executor(tmp_path, monkeypatch, rolling=rolling)
    original_pool = value.cpu_pool = CpuPool(100, 2, tmp_path / "locks", cpus=[0, 1, 2])
    calls, pools = Counter(), []

    def execute(self, command, directory, job, testcase, *rest):
        order = testcase["display_order"]
        calls[order] += 1
        if order != 1:
            return result(order)
        pools.append(self.cpu_pool)
        if calls[order] == 1:
            return result(order, "time_limit_exceeded", timing=evidence(), cpu=2, box=101, runtime=1013)
        assert self is not value and self.cpu_pool is not original_pool
        with self.cpu_pool.lease() as (box, cpu):
            assert (box, cpu) == (101, 2)
        status = "time_limit_exceeded" if final_status == "unknown_tle" else final_status
        return result(order, status, timing=evidence("unknown") if final_status == "unknown_tle"
                      else evidence(cpu=1.02) if status == "time_limit_exceeded"
                      else ExecutionTiming(.52, .8, 1., 3., status="OK"), cpu=cpu, box=box, runtime=final_runtime)

    monkeypatch.setattr(JudgeExecutor, "_run_single_testcase", execute)
    outcome = run(value, tmp_path, collect=True)
    expected = "system_error" if final_status == "unknown_tle" else final_status
    assert outcome.status == expected and calls[1] == 2 and outcome.runtime_ms == final_runtime
    row = outcome.testcase_results[0]
    assert row["final_status"] == expected and row["runtime_ms"] == final_runtime
    assert row["initial_attempt"]["status"] == "time_limit_exceeded"
    assert row["initial_attempt"]["cpu_seconds"] == 1.013
    assert row["initial_attempt"]["runtime_ms"] == 1013
    assert row["confirmation_attempt"]["status"] == expected
    assert row["confirmation_attempt"]["runtime_ms"] == final_runtime
    assert row["confirmation_affinity"] == "same_guest_cpu"
    assert all(row[key]["guest_cpu"] == 2 and row[key]["isolate_box_id"] == 101
               for key in ("initial_attempt", "confirmation_attempt"))
    assert pools[0] is original_pool and value.cpu_pool is original_pool
    line = next(line for line in capsys.readouterr().out.splitlines() if "stage=tle-confirmation:measurements " in line)
    logged = json.loads(line.split("stage=tle-confirmation:measurements ", 1)[1])
    assert logged["initial_attempt"] == row["initial_attempt"]
    assert logged["confirmation_attempt"] == row["confirmation_attempt"]


def test_unknown_cpu_uses_existing_serial_path_and_ordinary_log(tmp_path, monkeypatch, capsys):
    value = executor(tmp_path, monkeypatch)
    calls = Counter()
    def execute(*args):
        order = args[3]["display_order"]
        calls[order] += 1
        return (result(order, "time_limit_exceeded", timing=evidence()) if order == 1 and calls[order] == 1
                else result(order))
    monkeypatch.setattr(value, "_run_single_testcase", execute)
    assert run(value, tmp_path).status == "accepted"
    line = next(line for line in capsys.readouterr().out.splitlines() if "stage=tle-confirmation:measurements " in line)
    logged = json.loads(line.split("stage=tle-confirmation:measurements ", 1)[1])
    assert logged["confirmation_affinity"] == "unknown"
    assert logged["initial_attempt"]["guest_cpu"] is None
    assert logged["confirmation_attempt"]["guest_cpu"] is None


@pytest.mark.parametrize("rolling", [False, True])
def test_cancellation_at_confirmation_never_launches_second_attempt(tmp_path, monkeypatch, rolling):
    value = executor(tmp_path, monkeypatch, rolling=rolling)
    calls, cancelled = Counter(), Event()
    value._cancelled = cancelled.is_set
    def execute(*args):
        order = args[3]["display_order"]
        calls[order] += 1
        return result(order, "time_limit_exceeded", timing=evidence())
    monkeypatch.setattr(value, "_run_single_testcase", execute)
    def progress(*args, **kwargs):
        if kwargs.get("progress_phase") == "tle_confirmation":
            cancelled.set()
    with pytest.raises(CancelledError):
        run(value, tmp_path, progress=progress)
    assert calls and max(calls.values()) == 1


@pytest.mark.parametrize("rolling", [False, True])
def test_unconfirmed_peer_cleanup_blocks_confirmation_after_drain(tmp_path, monkeypatch, rolling):
    value = executor(tmp_path, monkeypatch, rolling=rolling)
    calls, first_returned = Counter(), Event()
    def execute(*args):
        order = args[3]["display_order"]
        calls[order] += 1
        if order == 2:
            assert first_returned.wait(2)
            raise WorkerUnhealthyError("Public fixture cleanup is unconfirmed")
        first_returned.set()
        return result(order, "time_limit_exceeded", timing=evidence())
    monkeypatch.setattr(value, "_run_single_testcase", execute)
    with pytest.raises(WorkerUnhealthyError):
        run(value, tmp_path)
    assert calls[1] == 1 and calls[2] == 1


def test_known_cpu_box_mismatch_never_selects_another_core(tmp_path, monkeypatch):
    value = executor(tmp_path, monkeypatch)
    value.cpu_pool = CpuPool(100, 2, tmp_path / "locks", cpus=[0, 1, 2])
    reasons, calls = [], Counter()
    monkeypatch.setattr(module, "quarantine", reasons.append)
    def execute(*args):
        order = args[3]["display_order"]
        calls[order] += 1
        return result(order, "time_limit_exceeded", timing=evidence(), cpu=2, box=100)
    monkeypatch.setattr(value, "_run_single_testcase", execute)
    with pytest.raises(WorkerUnhealthyError, match="CPU/box"):
        run(value, tmp_path)
    assert reasons == ["confirmation_cpu_box_changed"] and max(calls.values()) == 1


def test_same_cpu_lease_change_is_unconfirmed_not_a_fast_core_fallback(tmp_path, monkeypatch):
    value = executor(tmp_path, monkeypatch)
    value.cpu_pool = CpuPool(100, 2, tmp_path / "locks", cpus=[0, 1, 2])
    reasons, calls = [], Counter()
    monkeypatch.setattr(module, "quarantine", reasons.append)
    def execute(self, command, directory, job, testcase, *rest):
        order = testcase["display_order"]
        calls[order] += 1
        if order != 1:
            return result(order)
        if calls[order] == 1:
            return result(order, "time_limit_exceeded", timing=evidence(), cpu=2, box=101)
        return result(order, cpu=1, box=100)
    monkeypatch.setattr(JudgeExecutor, "_run_single_testcase", execute)
    with pytest.raises(WorkerUnhealthyError, match="lease is unconfirmed"):
        run(value, tmp_path)
    assert reasons == ["confirmation_cpu_lease_changed"] and calls[1] == 2


def test_without_cpu_pinning_completed_explicitly_records_unknown_cpu(tmp_path, monkeypatch):
    value = executor(tmp_path, monkeypatch)
    value.cpu_pool = None
    monkeypatch.setattr(value, "_next_isolate_box_id", lambda: 177)
    monkeypatch.setattr(value, "_run_isolate_box", lambda *args, **kwargs:
                        subprocess.CompletedProcess(["fixture"], 0, "", ""))
    actual = value._run_isolate_command(["fixture"], tmp_path, 1., "", tmp_path, 64)
    assert actual.guest_cpu is None and actual.isolate_box_id == 177
