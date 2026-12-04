from concurrent.futures import CancelledError
import multiprocessing
from pathlib import Path
import time
import pytest
from app.memory_pool import MemoryPool,ResourceCapacityError,physical_budget_mib


def test_oversize_never_waits_and_preserves_declared_requirement(tmp_path):
    pool=MemoryPool(tmp_path,256)
    started=time.monotonic()
    with pytest.raises(ResourceCapacityError,match='requested 257MiB'):
        with pool.lease(257):pytest.fail('oversized reservation admitted')
    assert time.monotonic()-started < .5


def test_partial_reservation_is_released_before_wait_or_cancel(tmp_path):
    pool=MemoryPool(tmp_path,256)
    with pool.lease(128):
        attempts=[]
        def cancel():
            attempts.append(1)
            return len(attempts)>1
        with pytest.raises(CancelledError):
            with pool.lease(192,cancelled=cancel):pytest.fail('overbooked')
        # The failed192MiB reservation must not retain the remaining128MiB.
        with pool.lease(128,cancelled=lambda:False):pass
    with pool.lease(256):pass


def _crashed_lease(root,ready):
    import os
    with MemoryPool(root,256).lease(256):
        ready.set()
        os._exit(0)


def test_process_death_releases_kernel_locks_without_pid_namespace_records(tmp_path):
    context=multiprocessing.get_context('fork')
    ready=context.Event();child=context.Process(target=_crashed_lease,args=(str(tmp_path),ready))
    child.start();assert ready.wait(2);child.join(2);assert child.exitcode==0
    with MemoryPool(tmp_path,256).lease(256):pass


def test_budget_reserves_os_and_checks_override(tmp_path):
    info=tmp_path/'meminfo';info.write_text('MemTotal:       8388608 kB\n')
    assert physical_budget_mib(meminfo=info)==6144
    assert physical_budget_mib(4096,meminfo=info)==4096
    with pytest.raises(ResourceCapacityError):physical_budget_mib(6145,meminfo=info)


def test_nested_stage_reuses_reservation_and_rejects_upgrade(tmp_path):
    pool=MemoryPool(tmp_path,256)
    with pool.stage(128):
        with pool.stage(64):pass
        with pytest.raises(ResourceCapacityError,match='nested stage'):
            with pool.stage(192):pytest.fail('nested hold-and-wait upgrade')
        with pool.lease(128):pass
