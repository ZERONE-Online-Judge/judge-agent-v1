"""Reference batching extends no participant verdict or measured limit."""
import base64
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import contextmanager
import copy
from pathlib import Path
from threading import Event, Lock
import time
from types import MethodType, SimpleNamespace
from unittest.mock import Mock
import pytest
from app import executor as module
from app.executor import (JudgeExecutor, ExecutionResult, TestcaseRunResult as CaseRun,
    ExecutionTiming, ReferenceBatchCapacityError, REFERENCE_BATCH_CAPACITY,
    reference_output, reference_output_batch)
from app.memory_pool import MemoryPool
from app.judge_catalog import assignment_profile


def job(count=4):
    return {**assignment_profile('cpp17'),'judge_job_id':'reference-batch-owned',
        'reference_output':True,'reference_output_batch':True,'collect_all_results':True,
        'submission':{'submission_kind':'editor_verification','language':'cpp17','source_code':'int main(){}'},
        'problem':{'time_limit_ms':1000,'memory_limit_mb':512},
        'testcases':[{'display_order':n+1,'input_text':'','output_text':''}for n in range(count)]}


@pytest.fixture
def runner(monkeypatch,tmp_path):
    monkeypatch.setattr(module,'settings',SimpleNamespace(total_slots=1,memory_budget_mb=10816,
        native_taskfs_reuse=False,native_rolling_testcases=False,parallel_cpu_tle_confirmation=True))
    monkeypatch.setattr(module,'physical_budget_mib',lambda *_:10816)
    m=JudgeExecutor.__new__(JudgeExecutor);m.work_root=tmp_path;m.sandbox_mode=m.checker_sandbox_mode='isolate'
    m.cpu_pool=None;m.testcase_parallelism=3;m.output_limit_bytes=128*1024**2
    return m


def test_existing_single_reference_and_participant_predicates_are_unchanged():
    single=job(1);single.pop('reference_output_batch');assert reference_output(single)
    multiple=job();multiple.pop('reference_output_batch');assert not reference_output(multiple)
    normal=job();normal['submission']['submission_kind']='participant';assert not reference_output_batch(normal)
    assert module.MAX_REFERENCE_OUTPUT_BYTES==128*1024**2


@pytest.mark.parametrize('fault',['flag','count','duplicate','type','purpose','collect','task_type','slots'])
def test_bad_reference_batch_fails_before_workspace_or_memory(runner,monkeypatch,fault):
    value=job()
    if fault=='flag':value['reference_output_batch']=False
    elif fault=='count':value['testcases']*=2
    elif fault=='duplicate':value['testcases'][1]['display_order']=1
    elif fault=='type':value['testcases'][0]['display_order']=True
    elif fault=='purpose':value['submission']['submission_kind']='participant'
    elif fault=='collect':value['collect_all_results']=False
    elif fault=='task_type':value['task_type']='editor-execute-v1'
    else:monkeypatch.setattr(module.settings,'total_slots',2)
    with pytest.raises(ValueError):
        with runner.reference_batch(value):pytest.fail('invalid batch admitted')
    assert not list(runner.work_root.iterdir())


def test_retention_plus_case_failure_is_typed_before_wait_and_smaller_group_fits(runner):
    with runner.reference_batch(job())as limited:
        with pytest.raises(ReferenceBatchCapacityError,match=REFERENCE_BATCH_CAPACITY):
            with limited._memory_stage(8192):pytest.fail('would wait forever')
    # No limit or reservation formula was lowered: a smaller group and the
    # original singleton can both admit the exact same 8192MiB request.
    with runner.reference_batch(job(2))as limited:
        with limited._memory_stage(8192):pass
    with runner._memory_stage(8192):pass


def test_original_scheduler_compiles_once_and_memory_caps_reference_workers_at_two(runner,monkeypatch):
    active=peak=compiled=0;guard=Lock();observed=[]
    def prepare(self,path,language,source):
        nonlocal compiled
        with self._memory_stage(2560):compiled+=1
        return ['program']
    def execute(self,command,path,value,test,checker,source_hash,container):
        nonlocal active,peak
        assert checker is None and value['problem']['time_limit_ms']==1000
        with self._memory_stage(3584):
            with guard:active+=1;peak=max(peak,active)
            time.sleep(.04)
            test['_editor_output']=b'full-reference-'+str(test['display_order']).encode()
            test['_editor_output_total_bytes']=len(test['_editor_output'])
            with guard:observed.append(test['display_order']);active-=1
            return CaseRun(test['display_order'],ExecutionResult('accepted',runtime_ms=10,memory_kb=1))
    monkeypatch.setattr(JudgeExecutor,'_prepare_command',prepare)
    monkeypatch.setattr(JudgeExecutor,'_run_single_testcase',execute)
    monkeypatch.setattr(JudgeExecutor,'_prepare_checker',lambda *a:pytest.fail('reference reached checker'))
    value=job()
    with runner.reference_batch(value)as limited:result=limited.judge(value)
    assert compiled==1 and peak==2 and len(observed)==4
    assert result.status=='accepted'and [r['index']for r in result.testcase_results]==[1,2,3,4]
    assert [base64.b64decode(r['output_base64'])for r in result.testcase_results]==[b'full-reference-'+str(n).encode()for n in range(1,5)]
    assert not list(runner.work_root.glob('reference-batch-owned'))


def test_total_output_budget_is_per_case_for_trusted_batch_only(runner,monkeypatch):
    monkeypatch.setattr(module,'MAX_REFERENCE_OUTPUT_BYTES',4)
    def execute(self,command,path,value,test,*_):
        test['_editor_output']=b'1234';test['_editor_output_total_bytes']=4
        return CaseRun(test['display_order'],ExecutionResult('accepted'))
    monkeypatch.setattr(JudgeExecutor,'_run_single_testcase',execute)
    with runner.reference_batch(job())as limited:
        result=limited._run_testcases_impl(['program'],runner.work_root,job(),job()['testcases'],'source')
    assert all(base64.b64decode(r['output_base64'])==b'1234'and r['output_truncated']is False for r in result.testcase_results)


def test_same_cpu_TLE_confirmation_waits_for_original_case_wave_drain(runner,monkeypatch):
    active=0;calls={};guard=Lock();confirmed=[]
    class Pool:
        def __init__(self,cpus=(1,2,3)):self.cpus=list(cpus);self.base=100+self.cpus[0]-1
        def single_cpu(self,cpu):return Pool([cpu])
    runner.cpu_pool=Pool()
    def execute(self,command,path,value,test,*_):
        nonlocal active
        order=test['display_order'];cpu=(order-1)%3+1
        with guard:previous=calls.get(order,0);calls[order]=previous+1
        if previous:
            assert active==0 and self.cpu_pool.cpus==[cpu]
            confirmed.append(order)
        with self._memory_stage(3584):
            with guard:active+=1
            time.sleep(.01)
            test['_editor_output']=b'x';test['_editor_output_total_bytes']=1
            with guard:active-=1
        tle=order==2 and previous==0
        timing=ExecutionTiming(cpu_seconds=1.01 if tle else .9,wall_seconds=1.01,cpu_limit_seconds=1,
            wall_limit_seconds=5,timeout_origin='cpu'if tle else None,source='isolate',status='TO'if tle else'OK')
        return CaseRun(order,ExecutionResult('time_limit_exceeded'if tle else'accepted'),timing=timing,guest_cpu=cpu,isolate_box_id=99+cpu)
    monkeypatch.setattr(JudgeExecutor,'_run_single_testcase',execute)
    value=job(3)
    with runner.reference_batch(value)as limited:
        result=limited._run_testcases_impl(['program'],runner.work_root,value,value['testcases'],'source')
    assert result.status=='accepted'and confirmed==[2]
    row=result.testcase_results[1];assert row['attempts']==2 and row['confirmation_affinity']=='same_guest_cpu'
    assert row['initial_attempt']['cpu_limit_ms']==row['confirmation_attempt']['cpu_limit_ms']==1000


@pytest.mark.parametrize('capacity',[False,True])
def test_reference_retention_lease_lasts_through_Core_report(runner,monkeypatch,capacity):
    from app.main import judge_one
    held=0;original=MemoryPool.lease
    @contextmanager
    def track(self,required,cancelled=None):
        nonlocal held
        with original(self,required,cancelled):
            held+=1
            try:yield
            finally:held-=1
    monkeypatch.setattr(MemoryPool,'lease',track)
    def execute(self,*args,**kwargs):
        if capacity:
            with self._memory_stage(8192):pytest.fail('invalid capacity entered')
        return ExecutionResult('accepted')
    monkeypatch.setattr(JudgeExecutor,'judge',execute)
    client=Mock();reports=[]
    def report(**kw):assert held==1;reports.append(kw)
    client.report_result.side_effect=report
    value=job();value['lease_token']='lease'
    judge_one(client,runner,value)
    assert held==0 and len(reports)==1
    assert reports[0]['final_status']==('system_error'if capacity else'accepted')
    if capacity:assert reports[0]['judge_message']==REFERENCE_BATCH_CAPACITY and reports[0]['runtime_ms']is None


@pytest.mark.parametrize('mode,slots,advertised',[('isolate',1,True),('isolate',2,False),('local',1,False),('docker',1,False)])
def test_capability_advertises_only_the_executable_isolate_single_slot_policy(monkeypatch,mode,slots,advertised):
    from app import main
    monkeypatch.setattr(main,'settings',SimpleNamespace(total_slots=slots))
    assert bool(main.reference_batch_capabilities(SimpleNamespace(sandbox_mode=mode)))is advertised


def test_cancelled_reference_waiters_drain_before_retention_release(runner,monkeypatch):
    stop=Event();ready=Event();guard=Lock();active=0;finished=0
    def prepare(self,*args):return ['program']
    def execute(self,command,path,value,test,*_):
        nonlocal active,finished
        with self._memory_stage(3584):
            self._check_cancelled()
            with guard:
                active+=1
                if active==2:ready.set()
            try:
                while not stop.is_set():time.sleep(.002)
                self._check_cancelled()
                raise AssertionError('cancellation ignored')
            finally:
                with guard:active-=1;finished+=1
    monkeypatch.setattr(JudgeExecutor,'_prepare_command',prepare)
    monkeypatch.setattr(JudgeExecutor,'_run_single_testcase',execute)
    def run():
        value=job()
        with runner.reference_batch(value,cancelled=stop.is_set)as limited:
            return limited.judge(value,cancelled=stop.is_set)
    with ThreadPoolExecutor(max_workers=1)as caller:
        future=caller.submit(run)
        assert ready.wait(2)
        stop.set()
        with pytest.raises(CancelledError):future.result(timeout=3)
    assert active==0 and finished==2
    with MemoryPool(runner.work_root/'memory-leases',10816).lease(10816):pass
    assert not(runner.work_root/'reference-batch-owned').exists()


def test_late_sibling_cleanup_uncertainty_cannot_be_promoted_to_capacity_split(runner,monkeypatch):
    from app import main
    from app.memory_pool import WorkerUnhealthyError
    def execute(self,*args,**kwargs):raise ReferenceBatchCapacityError(REFERENCE_BATCH_CAPACITY)
    monkeypatch.setattr(JudgeExecutor,'judge',execute)
    monkeypatch.setattr(main,'check_healthy',lambda:(_ for _ in()).throw(WorkerUnhealthyError('sibling cleanup unknown')))
    client=Mock();value=job();value['lease_token']='lease'
    with pytest.raises(WorkerUnhealthyError):main.judge_one(client,runner,value)
    client.report_result.assert_not_called()
    with MemoryPool(runner.work_root/'memory-leases',10816).lease(10816):pass
