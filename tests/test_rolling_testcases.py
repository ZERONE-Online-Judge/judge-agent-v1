"""Event-controlled scheduling checks, without running participant processes."""
from collections import Counter
from concurrent.futures import CancelledError, ThreadPoolExecutor
from dataclasses import replace
from threading import Event, Lock

import pytest

from app.executor import ExecutionResult, ExecutionTiming, JudgeExecutor, TestcaseRunResult as _TestcaseRunResult
from app.memory_pool import WorkerUnhealthyError
from app import executor as module


@pytest.fixture(autouse=True)
def explicit_rolling_opt_in(monkeypatch):
    # Event tests which depend on rolling admission opt in explicitly. The
    # production default remains the original fixed-pair scheduler.
    monkeypatch.setattr(module, "settings", replace(module.settings, native_rolling_testcases=True))


def mode(monkeypatch, enabled):
    monkeypatch.setattr(module, "settings", replace(module.settings, native_rolling_testcases=enabled))


def executor(tmp_path, monkeypatch):
    value = JudgeExecutor(tmp_path, sandbox_mode="isolate", testcase_parallelism=2)
    monkeypatch.setattr(value, "_prepare_checker", lambda *_: None)
    monkeypatch.setattr(value, "_runtime_artifact_paths", lambda *_: ())
    return value


def result(order, status="accepted", timing=None):
    return _TestcaseRunResult(order, ExecutionResult(status,
        failed_testcase_order=order if status != "accepted" else None,
        runtime_ms=order * 10, memory_kb=order), timing=timing)


def run(value, tmp_path, count=8, job=None, **callbacks):
    return value._run_testcases(["fixture"], tmp_path, job or {},
        [{"display_order": index} for index in range(1, count + 1)], "sha", **callbacks)


def test_fast_worker_starts_next_case_before_slow_peer_finishes(tmp_path, monkeypatch):
    value = executor(tmp_path, monkeypatch)
    slow_started, third_started = Event(), Event()
    lock = Lock()
    active, peak = 0, 0

    def execute(*args):
        nonlocal active, peak
        order = args[3]["display_order"]
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            if order == 1:
                slow_started.set()
                assert third_started.wait(2), "A completed worker remained behind the fixed batch barrier"
            elif order == 2:
                assert slow_started.wait(2)
            elif order == 3:
                third_started.set()
            return result(order)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(value, "_run_single_testcase", execute)
    outcome = run(value, tmp_path)
    assert outcome.status == "accepted" and third_started.is_set()
    assert peak == value.testcase_parallelism == 2 and active == 0


def test_reorder_window_bounds_output_retention_behind_a_slow_first_case(tmp_path, monkeypatch):
    value = executor(tmp_path, monkeypatch)
    fourth_started, fifth_started, release_first = Event(), Event(), Event()
    seen = []

    def execute(*args):
        testcase = args[3]
        order = testcase["display_order"]
        seen.append(order)
        testcase["_editor_output"] = bytes([order]) * 16
        testcase["_editor_output_total_bytes"] = 16
        if order == 1:
            assert release_first.wait(3)
        elif order == 4:
            fourth_started.set()
        elif order == 5:
            fifth_started.set()
        return result(order)

    monkeypatch.setattr(value, "_run_single_testcase", execute)
    observations = []
    with ThreadPoolExecutor(max_workers=1) as caller:
        future = caller.submit(run, value, tmp_path, job={"collect_all_results": True,
            "submission": {"submission_kind": "editor_verification"}},
            case_progress=lambda row, *_: observations.append(row))
        try:
            assert fourth_started.wait(2)
            assert not fifth_started.wait(0.1), "Completed output captures exceeded the bounded reorder window"
        finally:
            release_first.set()
        outcome = future.result(timeout=3)
    assert outcome.status == "accepted"
    assert [row["index"] for row in observations] == list(range(1, 9))
    assert len(seen) == 8


def test_first_failure_remains_display_ordered_when_a_later_case_finishes_first(tmp_path, monkeypatch):
    value = executor(tmp_path, monkeypatch)
    later_failed = Event()
    calls = []

    def execute(*args):
        order = args[3]["display_order"]
        calls.append(order)
        if order == 1:
            assert later_failed.wait(2)
            return result(order, "runtime_error")
        if order == 3:
            later_failed.set()
            return result(order, "wrong_answer")
        return result(order)

    monkeypatch.setattr(value, "_run_single_testcase", execute)
    outcome = run(value, tmp_path)
    assert outcome.status == "runtime_error" and outcome.failed_testcase_order == 1
    assert outcome.runtime_ms == 10
    assert sorted(calls) == [1, 2, 3]


@pytest.mark.parametrize("rolling", [False, True])
def test_known_failure_stops_new_admission_until_earlier_cases_complete(tmp_path, monkeypatch, rolling):
    mode(monkeypatch, rolling)
    value = executor(tmp_path, monkeypatch)
    first_started, second_returning, third_started, release_first = Event(), Event(), Event(), Event()

    def execute(*args):
        order = args[3]["display_order"]
        if order == 1:
            first_started.set()
            assert release_first.wait(3)
        elif order == 2:
            assert first_started.wait(2)
            second_returning.set()
            return result(order, "wrong_answer")
        else:
            third_started.set()
        return result(order)

    monkeypatch.setattr(value, "_run_single_testcase", execute)
    with ThreadPoolExecutor(max_workers=1) as caller:
        future = caller.submit(run, value, tmp_path)
        try:
            assert second_returning.wait(2)
            assert not third_started.wait(0.1)
        finally:
            release_first.set()
        outcome = future.result(timeout=3)
    assert outcome.failed_testcase_order == 2 and not third_started.is_set()


@pytest.mark.parametrize("rolling", [False, True])
def test_wall_timeout_confirmation_waits_for_all_other_actors_to_exit(tmp_path, monkeypatch, rolling):
    mode(monkeypatch, rolling)
    value = executor(tmp_path, monkeypatch)
    second_started, first_returning, retry_started, release_second = Event(), Event(), Event(), Event()
    attempts = Counter()
    lock = Lock()
    active = 0

    def execute(*args):
        nonlocal active
        order = args[3]["display_order"]
        with lock:
            active += 1
            attempts[order] += 1
            attempt = attempts[order]
        try:
            if order == 2:
                second_started.set()
                assert release_second.wait(3)
            elif order == 1 and attempt == 1:
                assert second_started.wait(2)
                first_returning.set()
                return result(order, "time_limit_exceeded", ExecutionTiming(.1, 3.0, 1.0, 3.0, "wall", status="TO"))
            elif order == 1:
                with lock:
                    assert active == 1, "TLE confirmation overlapped another actor"
                retry_started.set()
            return result(order)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(value, "_run_single_testcase", execute)
    with ThreadPoolExecutor(max_workers=1) as caller:
        future = caller.submit(run, value, tmp_path, count=5)
        try:
            assert first_returning.wait(2)
            assert not retry_started.wait(0.1)
        finally:
            release_second.set()
        outcome = future.result(timeout=3)
    assert outcome.status == "accepted" and attempts == Counter({1: 2, 2: 1, 3: 1, 4: 1, 5: 1})
    assert retry_started.is_set() and active == 0


def test_collect_all_results_progress_and_output_budget_remain_ordered(tmp_path, monkeypatch):
    value = executor(tmp_path, monkeypatch)
    third_started = Event()
    monkeypatch.setattr("app.executor.MAX_RUN_OUTPUT_BYTES", 3)

    def execute(*args):
        testcase = args[3]
        order = testcase["display_order"]
        if order == 1:
            assert third_started.wait(2)
        elif order == 3:
            third_started.set()
        testcase["_editor_output"] = b"xy"
        testcase["_editor_output_total_bytes"] = 2
        return result(order, "wrong_answer" if order == 2 else "system_error" if order == 3 else "accepted")

    monkeypatch.setattr(value, "_run_single_testcase", execute)
    events = []
    outcome = run(value, tmp_path, count=5, job={"scoring_mode": "ioi", "collect_all_results": True,
        "submission": {"submission_kind": "operator_test"}},
        case_progress=lambda row, current, total: events.append((row, current, total)))
    assert outcome.status == "system_error" and outcome.failed_testcase_order == 3
    assert [row["index"] for row in outcome.testcase_results] == [1, 2, 3, 4, 5]
    assert [event[1:] for event in events] == [(i, 5) for i in range(1, 6)]
    assert [row["output_base64"] for row in outcome.testcase_results] == ["eHk=", "eA==", "", "", ""]
    assert [row["output_truncated"] for row in outcome.testcase_results] == [False, True, True, True, True]


def test_lease_cancellation_admits_no_more_cases_and_drains_existing_work(tmp_path, monkeypatch):
    value = executor(tmp_path, monkeypatch)
    cancelled = Event()
    value._cancelled = cancelled.is_set
    calls = []

    def execute(*args):
        order = args[3]["display_order"]
        calls.append(order)
        if order == 1:
            assert cancelled.wait(2)
        elif order == 2:
            cancelled.set()
        return result(order)

    monkeypatch.setattr(value, "_run_single_testcase", execute)
    with pytest.raises(CancelledError):
        run(value, tmp_path)
    assert sorted(calls) == [1, 2]


@pytest.mark.parametrize("rolling", [False, True])
def test_worker_failure_waits_for_other_inflight_cleanup_before_propagating(tmp_path, monkeypatch, rolling):
    mode(monkeypatch, rolling)
    value = executor(tmp_path, monkeypatch)
    second_started, first_failed, release_second, second_stopped = Event(), Event(), Event(), Event()
    calls = []

    def execute(*args):
        order = args[3]["display_order"]
        calls.append(order)
        if order == 1:
            assert second_started.wait(2)
            first_failed.set()
            raise WorkerUnhealthyError("fixture")
        if order == 2:
            second_started.set()
            try:
                assert release_second.wait(3)
            finally:
                second_stopped.set()
        return result(order)

    monkeypatch.setattr(value, "_run_single_testcase", execute)
    with ThreadPoolExecutor(max_workers=1) as caller:
        future = caller.submit(run, value, tmp_path)
        try:
            assert first_failed.wait(2)
            assert not future.done()
        finally:
            release_second.set()
        with pytest.raises(WorkerUnhealthyError):
            future.result(timeout=3)
    assert second_stopped.is_set() and sorted(calls) == [1, 2]


def test_disabled_rolling_keeps_original_fixed_pair_barrier(tmp_path, monkeypatch):
    mode(monkeypatch, False)
    value = executor(tmp_path, monkeypatch)
    second_finished, third_started, release_first = Event(), Event(), Event()
    active, peak = 0, 0
    lock = Lock()

    def execute(*args):
        nonlocal active, peak
        order = args[3]["display_order"]
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            if order == 1:
                assert release_first.wait(3)
            elif order == 2:
                second_finished.set()
            elif order == 3:
                third_started.set()
            return result(order)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(value, "_run_single_testcase", execute)
    with ThreadPoolExecutor(max_workers=1) as caller:
        future = caller.submit(run, value, tmp_path)
        try:
            assert second_finished.wait(2)
            assert not third_started.wait(.1), "Disabled rolling changed the original pair barrier"
        finally:
            release_first.set()
        outcome = future.result(timeout=3)
    assert outcome.status == "accepted" and third_started.is_set()
    assert peak == 2 and active == 0


@pytest.mark.parametrize("rolling", [False, True])
def test_both_schedulers_preserve_verdict_evidence_and_output_budget(tmp_path, monkeypatch, rolling):
    mode(monkeypatch, rolling)
    value = executor(tmp_path, monkeypatch)
    monkeypatch.setattr(module, "MAX_RUN_OUTPUT_BYTES", 3)
    def execute(*args):
        testcase = args[3]
        order = testcase["display_order"]
        testcase["_editor_output"] = b"xy"
        testcase["_editor_output_total_bytes"] = 2
        return result(order, "wrong_answer" if order == 2 else "system_error" if order == 3 else "accepted")
    monkeypatch.setattr(value, "_run_single_testcase", execute)
    events = []
    outcome = run(value, tmp_path, count=5, job={"scoring_mode": "ioi", "collect_all_results": True,
        "submission": {"submission_kind": "operator_test"}},
        case_progress=lambda row, current, total: events.append((row, current, total)))
    assert outcome.status == "system_error" and outcome.failed_testcase_order == 3
    assert outcome.runtime_ms == 50 and outcome.memory_kb == 5
    assert [row["index"] for row in outcome.testcase_results] == [1, 2, 3, 4, 5]
    assert [event[1:] for event in events] == [(i, 5) for i in range(1, 6)]
    assert [row["output_base64"] for row in outcome.testcase_results] == ["eHk=", "eA==", "", "", ""]
