from concurrent.futures import CancelledError
from pathlib import Path
from threading import Event, Timer
import subprocess
import sys
import time
import pytest

from app.executor import JudgeExecutor
from app.cpu_pool import CpuPool


def test_native_process_cancellation_stops_before_execution_timeout(tmp_path):
    executor = JudgeExecutor(tmp_path, sandbox_mode='local')
    cancelled = Event()
    executor._cancelled = cancelled.is_set
    timer = Timer(.15, cancelled.set)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(CancelledError):
            executor._run_interruptible_isolate([sys.executable, '-c', 'import time;time.sleep(10)'],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=12, check=False)
    finally:
        timer.cancel()
    assert time.monotonic() - started < 3


def test_cpu_lease_wait_observes_cancellation_without_acquiring_box(tmp_path):
    pool = CpuPool(100, 1, tmp_path, cpus=[0,1])
    with pool.lease():
        with pytest.raises(CancelledError):
            with pool.lease(cancelled=lambda:True):
                pytest.fail('cancelled task acquired a box')


def test_cancelled_job_does_not_hydrate_or_create_workspace(tmp_path, monkeypatch):
    from catalog_test_fixtures import versioned
    executor = JudgeExecutor(tmp_path, sandbox_mode='local')
    monkeypatch.setattr(executor, '_hydrate_job_bundle', lambda *_:pytest.fail('cancelled job hydrated'))
    job = versioned({'judge_job_id':'cancelled','submission':{'language':'python313','source_code':'print(42)'}})
    with pytest.raises(CancelledError):
        executor.judge(job, cancelled=lambda:True)
    assert not (tmp_path/'cancelled').exists()
