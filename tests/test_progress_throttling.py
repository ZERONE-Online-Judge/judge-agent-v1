"""Counter coalescing must preserve ownership, phases and full-case evidence."""
from unittest.mock import Mock

import pytest

from app import main
from app.backend_client import BackendError
from app.executor import ExecutionResult


JOB = {"judge_job_id": "progress-fixture", "lease_token": "fixture-lease"}


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 100.0

        def advance(self, seconds):
            self.now += seconds

    class DormantThread:
        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

        def join(self, **kwargs):
            pass

    value = Clock()
    monkeypatch.setattr(main.time, "monotonic", lambda: value.now)
    monkeypatch.setattr(main, "Thread", DormantThread)
    return value


def execute(callback, job=None, result=None):
    client, executor = Mock(), Mock()

    def run(job, progress, case_progress, cancelled):
        callback(client, progress, case_progress, cancelled)
        return result or ExecutionResult("accepted", runtime_ms=12, memory_kb=34)

    executor.judge.side_effect = run
    main.judge_one(client, executor, job or JOB)
    return client


@pytest.mark.parametrize("kind", ["participant", "mock_judging"])
def test_fast_121_case_counters_are_bounded_and_keep_boundaries(clock, kind):
    def callbacks(client, progress, *_):
        progress("preparing", 0, 121)
        for current in range(122):
            progress("judging", current, 121)

    client = execute(callbacks, {**JOB, "submission": {"submission_kind": kind}})
    updates = client.report_progress.call_args_list
    assert [(call.kwargs["status"], call.kwargs["progress_current"]) for call in updates] == [
        ("preparing", 0), *(('judging', count) for count in [0, 1, 17, 33, 49, 65, 81, 97, 113, 121]),
    ]
    assert all(call.kwargs["progress_total"] == 121 for call in updates)
    assert all("testcase_results" not in call.kwargs for call in updates)
    client.report_result.assert_called_once()
    assert client.report_result.call_args.kwargs["final_status"] == "accepted"


def test_elapsed_limit_uses_the_latest_counter_and_successful_send_time(clock):
    def callbacks(client, progress, *_):
        # Model a synchronous HTTP request taking .25 seconds. The next window
        # begins after success, not before the network operation.
        client.report_progress.side_effect = lambda **kwargs: clock.advance(.25)
        progress("judging", 0, 20)
        progress("judging", 1, 20)
        clock.advance(.25)
        progress("judging", 2, 20)
        clock.advance(.25)
        progress("judging", 3, 20)
        progress("judging", 20, 20)

    client = execute(callbacks)
    assert [call.kwargs["progress_current"] for call in client.report_progress.call_args_list] == [0, 1, 3, 20]


def test_status_total_and_tle_confirmation_transitions_are_immediate(clock):
    events = [
        ("preparing", 0, 50, None),
        ("judging", 0, 50, None),
        ("judging", 1, 50, None),
        ("judging", 2, 50, None),  # Counter only: coalesced.
        ("judging", 2, 50, "tle_confirmation"),
        ("judging", 2, 50, None),
        ("judging", 3, 50, None),  # Counter only: coalesced.
        ("judging", 3, 51, None),
        ("preparing", 3, 51, None),
        ("judging", 4, 51, None),
        ("judging", 3, 51, None),  # A reset must not be hidden.
    ]

    def callbacks(client, progress, *_):
        for status, current, total, phase in events:
            progress(status, current, total, progress_phase=phase)

    client = execute(callbacks)
    assert [(call.kwargs["status"], call.kwargs["progress_current"],
             call.kwargs["progress_total"], call.kwargs["progress_phase"])
            for call in client.report_progress.call_args_list] == [
                event for index, event in enumerate(events) if index not in (3, 6)
            ]


@pytest.mark.parametrize("current,total", [(None, None), (None, 10), (2, None), (-1, 10), (11, 10)])
def test_non_counter_reports_are_never_coalesced(clock, current, total):
    def callbacks(client, progress, *_):
        for _ in range(3):
            progress("preparing", current, total)

    client = execute(callbacks)
    assert client.report_progress.call_count == 3


@pytest.mark.parametrize("error", [RuntimeError("temporary outage"), BackendError(503, "unavailable", "temporary outage")])
def test_failed_counter_send_retries_on_the_next_eligible_callback(clock, error):
    def callbacks(client, progress, *_):
        client.report_progress.side_effect = [None, None, error, None, None]
        for current in [0, 1, 2, 17, 18, 20]:
            progress("judging", current, 20)

    client = execute(callbacks)
    assert [call.kwargs["progress_current"] for call in client.report_progress.call_args_list] == [0, 1, 17, 18, 20]
    assert client.report_result.call_args.kwargs["final_status"] == "accepted"


def test_skipped_counter_still_observes_lost_lease(clock, monkeypatch):
    events = []
    original_event = main.Event

    def event():
        value = original_event()
        events.append(value)
        return value

    monkeypatch.setattr(main, "Event", event)

    def callbacks(client, progress, case_progress, cancelled):
        progress("judging", 1, 100)
        events[1].set()  # The keepalive's lease_lost event.
        assert cancelled()
        progress("judging", 2, 100)  # Normally skipped, but ownership is first.
        pytest.fail("A skipped counter ignored ownership loss")

    client = execute(callbacks)
    assert client.report_progress.call_count == 1
    client.report_result.assert_not_called()


@pytest.mark.parametrize("status,code", [(403, "forbidden"), (404, "not_found"), (409, "lease_conflict")])
def test_immediate_transition_keeps_permanent_lease_failure_behavior(clock, status, code):
    def callbacks(client, progress, *_):
        client.report_progress.side_effect = [None, BackendError(status, code, "ownership lost")]
        progress("judging", 1, 100)
        progress("judging", 2, 100)  # Skipped.
        progress("judging", 2, 100, progress_phase="tle_confirmation")
        pytest.fail("Ownership failure did not interrupt the executor")

    client = execute(callbacks)
    assert client.report_progress.call_count == 2
    client.report_result.assert_not_called()


def test_full_case_batching_and_final_evidence_are_unchanged(clock):
    cases = [{"index": index, "final_status": "accepted", "output_base64": "NQo="}
             for index in range(1, 20)]

    def callbacks(client, progress, case_progress, cancelled):
        for current, case in enumerate(cases, 1):
            case_progress(case, current, len(cases))

    client = execute(callbacks, result=ExecutionResult("accepted", testcase_results=cases))
    updates = client.report_progress.call_args_list
    assert [call.args[3] for call in updates] == [1, 17, 19]
    batches = [call.kwargs["testcase_results"] for call in updates]
    assert [len(batch) for batch in batches] == [1, 16, 2]
    assert [row for batch in batches for row in batch] == cases
    assert client.report_result.call_args.kwargs["testcase_results"] == cases
