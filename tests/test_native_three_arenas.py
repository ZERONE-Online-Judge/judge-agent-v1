"""Three local model leases, real memory/CPU locks; no actor/mount/VM work."""
from collections import Counter
from concurrent.futures import CancelledError, ThreadPoolExecutor
from dataclasses import replace
from threading import Event, Lock
import time
from types import SimpleNamespace

import pytest

from app import executor as module, memory_pool
from app.cpu_pool import CpuPool
from app.executor import ExecutionResult, ExecutionTiming, TestcaseRunResult as Case
from app.memory_pool import MemoryPool, WorkerUnhealthyError
from app.native_taskfs_pool import NativeTaskFSPool
from app.taskfs import TaskFSError
from test_native_taskfs_pool import filesystem_model, healthy_worker


@pytest.mark.parametrize('bad',[0,-1,4,True,1.5])
def test_only_one_to_three_arenas_are_allowed_and_default_stays_two(tmp_path,bad):
    assert NativeTaskFSPool(tmp_path).max_arenas==2
    with pytest.raises(TaskFSError):NativeTaskFSPool(tmp_path,max_arenas=bad)


def test_three_simultaneous_leases_cancel_fourth_without_creating_fourth_arena(tmp_path,filesystem_model):
    created,state=filesystem_model;release,cancel,all_entered,fourth_entered=Event(),Event(),Event(),Event()
    lock=Lock();active=0
    with NativeTaskFSPool(tmp_path/'pool',max_arenas=3,cancelled=cancel.is_set)as pool:
        def hold():
            nonlocal active
            with pool.lease()as invocation:
                invocation.mount_shm(1024)
                with lock:
                    active+=1
                    if active==3:all_entered.set()
                try:assert release.wait(4)
                finally:
                    with lock:active-=1
        def fourth():
            with pool.lease():fourth_entered.set()
        with ThreadPoolExecutor(max_workers=4)as workers:
            running=[workers.submit(hold)for _ in range(3)]
            try:
                assert all_entered.wait(3)
                pending=workers.submit(fourth)
                assert not fourth_entered.wait(.1)
                cancel.set()
                with pytest.raises(CancelledError):pending.result(timeout=2)
            finally:release.set()
            for future in running:future.result(timeout=3)
        assert len(created)==state.peak==pool.stats['peak_arenas']==3
        assert pool.stats['leases']==pool.stats['resets']==state.flushes==3
    assert state.active==0 and all(a.closed for a in created)


@pytest.mark.parametrize('required,wanted',[(3521,3),(4097,2),(6145,1)])
def test_unchanged_10816_memory_budget_limits_cpu_and_arena_admission(tmp_path,filesystem_model,required,wanted):
    created,state=filesystem_model;memory=MemoryPool(tmp_path/'memory',10816)
    cpu=CpuPool(100,3,tmp_path/'cpu',cpus=[0,1,2,3]);release,reached,overflow=Event(),Event(),Event()
    lock=Lock();active=peak=0;leases=[]
    with NativeTaskFSPool(tmp_path/'pool',max_arenas=3)as pool:
        def work():
            nonlocal active,peak
            # Same acquisition order: a waiting memory stage owns no CPU/arena.
            with memory.stage(required):
                with cpu.lease()as lease:
                    with pool.lease():
                        with lock:
                            active+=1;peak=max(peak,active);leases.append(lease)
                            if active==wanted:reached.set()
                            if active>wanted:overflow.set()
                        try:assert release.wait(4)
                        finally:
                            with lock:active-=1
        with ThreadPoolExecutor(max_workers=3)as workers:
            running=[workers.submit(work)for _ in range(3)]
            try:
                assert reached.wait(3)and not overflow.wait(.12)
                assert len(pool._busy)==wanted and len(created)==wanted
            finally:release.set()
            for future in running:future.result(timeout=4)
        assert peak==state.peak==wanted and len(leases)==3
        assert pool.stats['leases']==pool.stats['resets']==state.flushes==3
        if wanted==3:assert set(leases)=={(100,1),(101,2),(102,3)}
    assert active==state.active==0 and memory.capacity_mib==10816


def test_cancelled_third_memory_wait_owns_no_cpu_or_arena(tmp_path,filesystem_model):
    created,state=filesystem_model;memory=MemoryPool(tmp_path/'memory',10816)
    cpu=CpuPool(100,3,tmp_path/'cpu',cpus=[0,1,2,3]);cancel,release,reached,attempted=Event(),Event(),Event(),Event()
    lock=Lock();active=0
    with NativeTaskFSPool(tmp_path/'pool',max_arenas=3)as pool:
        def hold():
            nonlocal active
            with memory.stage(4097):
                with cpu.lease():
                    with pool.lease():
                        with lock:
                            active+=1
                            if active==2:reached.set()
                        try:assert release.wait(4)
                        finally:
                            with lock:active-=1
        def waiting():
            attempted.set()
            with memory.stage(4097,cancelled=cancel.is_set):pytest.fail('Third memory stage bypassed its budget')
        with ThreadPoolExecutor(max_workers=3)as workers:
            running=[workers.submit(hold)for _ in range(2)]
            try:
                assert reached.wait(3)
                pending=workers.submit(waiting);assert attempted.wait(2)
                deadline=time.monotonic()+.5
                with cpu.single_cpu(3).lease(cancelled=lambda:time.monotonic()>=deadline)as actual:
                    assert actual==(102,3)
                assert len(pool._busy)==len(created)==2
                cancel.set()
                with pytest.raises(CancelledError):pending.result(timeout=2)
            finally:release.set()
            for future in running:future.result(timeout=3)
        assert pool.stats['leases']==pool.stats['resets']==2
    assert active==state.active==0


@pytest.mark.parametrize('cpus,parallelism,cases,wanted',[
    ([0,1,2],3,8,2),([0,1,2,3],3,8,3),([0,1,2,3],2,8,2),
    ([0,1,2,3],9,8,3),([0,1,2,3],3,1,1),([0],3,8,1),(None,3,8,2)])
def test_executor_uses_actual_case_cpu_count_without_changing_shared_executor(
        tmp_path,monkeypatch,cpus,parallelism,cases,wanted):
    value=object.__new__(module.JudgeExecutor)
    value.work_root=tmp_path;value.sandbox_mode='isolate';value.testcase_parallelism=parallelism
    value.cpu_pool=None if cpus is None else CpuPool(100,8,tmp_path/'cpu',cpus=cpus)
    monkeypatch.setattr(module,'settings',replace(module.settings,native_taskfs_reuse=True))
    seen=[]
    class Pool:
        def __init__(self,root,**kwargs):assert kwargs['max_arenas']==wanted;seen.append(self)
        def __enter__(self):return self
        def __exit__(self,*_):pass
    def run(runner,*_):
        assert runner is not value and runner.cpu_pool is value.cpu_pool
        assert runner._native_taskfs_pool is seen[-1]
        return 'original result'
    monkeypatch.setattr(module,'NativeTaskFSPool',Pool)
    monkeypatch.setattr(module.JudgeExecutor,'_run_testcases_impl',run)
    assert value._run_testcases([],tmp_path,{},[{}]*cases,'public')=='original result'
    assert not hasattr(value,'_native_taskfs_pool')


@pytest.mark.parametrize('rolling',[False,True])
@pytest.mark.parametrize('failure',[None,'cancel','unknown_cleanup'])
def test_third_cpu_tle_drains_all_three_before_same_cpu_confirmation(
        tmp_path,monkeypatch,filesystem_model,rolling,failure):
    created,state=filesystem_model
    monkeypatch.setattr(module,'settings',replace(module.settings,native_taskfs_reuse=True,
        native_taskfs_kernel_probes=False,native_taskfs_shm_journal=False,
        native_rolling_testcases=rolling,parallel_cpu_tle_confirmation=True))
    value=object.__new__(module.JudgeExecutor)
    value.work_root=tmp_path;value.sandbox_mode='isolate';value.testcase_parallelism=3
    value.cpu_pool=CpuPool(100,3,tmp_path/'cpu',cpus=[0,1,2,3]);original_pool=value.cpu_pool
    config=tmp_path/'isolate';config.write_text('num_boxes = 103\n');value.cpu_pool.configure_isolate(config)
    before=config.read_bytes();value._prepare_checker=lambda *_:None;value._runtime_artifact_paths=lambda *_:()
    cancel=Event();value._cancelled=cancel.is_set
    first,second,timed_out,retry,fourth,release_first,release_second=(Event()for _ in range(7))
    lock=Lock();calls=Counter();active=0
    def execute(runner,command,directory,job,testcase,*_):
        nonlocal active
        order=testcase['display_order']
        with lock:calls[order]+=1;attempt=calls[order]
        if order==2:assert first.wait(3)
        if order==3 and attempt==1:assert second.wait(3)
        if order==4:assert retry.is_set();fourth.set()
        with runner.cpu_pool.lease()as(box,cpu):
            with runner._native_taskfs_pool.lease()as invocation:
                with lock:active+=1
                try:
                    if order==1:first.set();assert release_first.wait(4)
                    elif order==2:
                        second.set();assert release_second.wait(4)
                        if failure=='unknown_cleanup':invocation.actor_cleanup_confirmed=False
                    elif order==3 and attempt==1:
                        assert(box,cpu)==(102,3);timed_out.set()
                        return Case(order,ExecutionResult('time_limit_exceeded',runtime_ms=1020),
                            timing=ExecutionTiming(1.02,1.1,1.,3.,'cpu',status='TO'),guest_cpu=cpu,isolate_box_id=box)
                    elif order==3:
                        with lock:assert active==1
                        assert runner is not value and runner.cpu_pool.cpus==[3]and(box,cpu)==(102,3)
                        retry.set()
                    return Case(order,ExecutionResult('accepted',runtime_ms=1200 if order==3 else 10),
                        guest_cpu=cpu,isolate_box_id=box)
                finally:
                    with lock:active-=1
    monkeypatch.setattr(module.JudgeExecutor,'_run_single_testcase',execute)
    job=dict(judge_job_id='public-three-case',scoring_mode='ioi',collect_all_results=True)
    with ThreadPoolExecutor(max_workers=1)as caller:
        future=caller.submit(value._run_testcases,['public'],tmp_path,job,
            [{'display_order':i}for i in range(1,5)],'public-hash')
        try:
            assert timed_out.wait(3)and not retry.wait(.1)and not fourth.is_set()
            release_first.set()
            assert not retry.wait(.1)and not fourth.is_set()
            if failure=='cancel':cancel.set()
        finally:release_first.set();release_second.set()
        if failure is not None:
            with pytest.raises(CancelledError if failure=='cancel'else WorkerUnhealthyError):future.result(timeout=5)
            assert calls[3]==1 and not retry.is_set()and not fourth.is_set()
        else:
            result=future.result(timeout=5)
            assert result.status=='accepted'and calls==Counter({3:2,1:1,2:1,4:1})
            row=next(r for r in result.testcase_results if r['index']==3)
            assert row['attempts']==2 and row['confirmation_affinity']=='same_guest_cpu'
            assert row['runtime_ms']==1200 and row['initial_attempt']['guest_cpu']==row['confirmation_attempt']['guest_cpu']==3
            assert row['initial_attempt']['isolate_box_id']==row['confirmation_attempt']['isolate_box_id']==102
    assert config.read_bytes()==before and original_pool.cpus==[1,2,3]and active==0
    if failure!='unknown_cleanup':assert state.active==0 and all(a.closed for a in created)
