"""Bounded admission with real private file ownership and fake sandbox actors."""
from concurrent.futures import CancelledError
from contextlib import contextmanager
from dataclasses import replace
import fcntl
import math
import os
from pathlib import Path
import subprocess
import sys
import tracemalloc
from types import MethodType
import weakref

import pytest

import app.executor as module
import app.native_file_io as native
import app.memory_pool as memory
from app.disk_spool import DiskReservationCapacity, DiskReservationUnsupported
from app.taskfs import TaskFSCapacityError
from test_native_file_io import disk, harness as base_harness, checker_harness, reset_health, assert_clean


@pytest.fixture(autouse=True)
def opt_in(monkeypatch):
    monkeypatch.setattr(module,'settings',replace(module.settings,
        native_file_io=True,native_file_io_bounded_memory=True))


@pytest.fixture
def harness(base_harness,monkeypatch):
    """Model MemoryPool.stage: smaller nested requests never acquire a lease."""
    h=base_harness;original=h.value._memory_stage;active=[]
    @contextmanager
    def stage(amount):
        if active:
            assert amount<=active[-1]
            yield;return
        with original(amount):
            active.append(amount)
            try:yield
            finally:active.pop()
    monkeypatch.setattr(h.value,'_memory_stage',stage)
    return h


def amounts(h,expected='answer\n',checker=False):
    process=max(128,module.settings.sandbox_memory_mb if checker else 0)
    text=3*sys.getsizeof('one\u00a0two\ufeff\n')+3*sys.getsizeof(expected)
    bounded=process+512+math.ceil(((12 if checker else 7)*h.value.output_limit_bytes+64*1024**2+text)/1024**2)
    legacy=process+512+math.ceil((20*h.value.output_limit_bytes+text)/1024**2)
    return bounded,legacy


def test_success_has_one_whole_case_reservation_and_one_prepare(harness,monkeypatch):
    h=harness;prepares=[];original=native.NativeCaseFiles.prepare
    def prepare(owner,*args,**kwargs):
        assert not h.calls and 'cpu+'not in h.events
        prepares.append(weakref.ref(owner));return original(owner,*args,**kwargs)
    monkeypatch.setattr(native.NativeCaseFiles,'prepare',prepare)
    result,_=h.run();bounded,legacy=amounts(h)
    assert result.result.status=='accepted'and bounded<legacy
    assert h.events[0]==('memory+',bounded)and h.events[-1]==('memory-',bounded)
    assert len([e for e in h.events if isinstance(e,tuple)and e[0]=='memory+'])==1
    assert len(prepares)==len(h.calls)==1 and prepares[0]()is None
    assert 'full-decode'not in h.events
    assert_clean(h)


def test_flag_off_is_exact_original_20l_reservation(harness,monkeypatch):
    h=harness
    monkeypatch.setattr(module,'settings',replace(module.settings,native_file_io_bounded_memory=False))
    result,_=h.run();_,legacy=amounts(h)
    assert result.result.status=='accepted'and h.events[0]==('memory+',legacy)
    assert h.events[-1]==('memory-',legacy)and h.completions[-1].native_file_io
    assert_clean(h)


@pytest.mark.parametrize('reason',['disabled_file_io','reference','capture_override'])
def test_ineligible_cases_never_enter_bounded_prepare(harness,monkeypatch,reason):
    h=harness
    monkeypatch.setattr(h.value,'_try_bounded_native_case',lambda *a:pytest.fail('No bounded preparation'))
    if reason=='disabled_file_io':
        monkeypatch.setattr(module,'settings',replace(module.settings,native_file_io=False))
    if reason=='capture_override':h.value.output_capture_limit_bytes=module.MAX_CASE_OUTPUT_BYTES+1
    result,_=h.run(**({'reference_output':True}if reason=='reference'else{}))
    assert result.result.status=='accepted'and h.events[0]==('memory+',amounts(h)[1])
    assert_clean(h)


@pytest.mark.parametrize('reason',['unsupported','encoding','too_large'])
def test_fallback_drops_first_lease_before_original_20l_and_runs_once(harness,monkeypatch,reason):
    h=harness;expected='answer\n';prepares=[];original=native.NativeCaseFiles.prepare
    def prepare(owner,*args,**kwargs):
        prepares.append(weakref.ref(owner));assert not h.calls
        return original(owner,*args,**kwargs)
    monkeypatch.setattr(native.NativeCaseFiles,'prepare',prepare)
    if reason=='unsupported':
        monkeypatch.setattr(native.DiskReservationSet,'reserve',lambda *a,**k:(_ for _ in()).throw(DiskReservationUnsupported('fixture')))
    elif reason=='encoding':expected='\ud800'
    else:
        block=b'x'*(64*1024)
        monkeypatch.setattr(native,'_encoded_chunks',lambda *a:(block for _ in range(native.STREAM_LIMIT_BYTES//len(block)+1)))
    result,_=h.run(expected);bounded,legacy=amounts(h,expected)
    memory_events=[e for e in h.events if isinstance(e,tuple)and e[0].startswith('memory')]
    assert memory_events==[('memory+',bounded),('memory-',bounded),('memory+',legacy),('memory-',legacy)]
    assert result.result.status in {'accepted','wrong_answer','output_limit_exceeded'}and len(h.calls)==len(prepares)==1
    assert prepares[0]()is None and h.events.count('full-decode')==2 and 'capture'not in h.events
    assert h.events.index(('memory+',legacy))<h.events.index('cpu+')
    assert_clean(h)


@pytest.mark.parametrize('limit',[1,8,1024**2,8*1024**2,64*1024**2,128*1024**2-1])
def test_other_output_caps_keep_native_files_and_exact_20l_budget(harness,monkeypatch,limit):
    h=harness;h.value.output_limit_bytes=limit;h.state['stdout']=h.state['stderr']=b''
    monkeypatch.setattr(h.value,'_try_bounded_native_case',lambda *a:pytest.fail('No unqualified output cap'))
    result,_=h.run('');_,legacy=amounts(h,'')
    assert result.result.status=='accepted'and h.completions[-1].native_file_io
    assert h.events[0]==('memory+',legacy)and h.events[-1]==('memory-',legacy)
    assert len([e for e in h.events if isinstance(e,tuple)and e[0]=='memory+'])==1
    assert 'full-decode'not in h.events
    assert_clean(h)


def test_fallback_enum_carries_no_owner_strings_frame_or_old_lease(harness,monkeypatch):
    h=harness;references=[];owners=[];stages=[];calls=[]
    class Decoded(str):pass
    def read(case,field):
        value=Decoded('one two\n'if field=='input'else'answer\n')
        references.append(weakref.ref(value));return value
    monkeypatch.setattr(h.value,'_case_text',read)
    original_init=native.NativeCaseFiles.__init__
    def init(owner,*args,**kwargs):
        owners.append(weakref.ref(owner));original_init(owner,*args,**kwargs)
    monkeypatch.setattr(native.NativeCaseFiles,'__init__',init)
    monkeypatch.setattr(native.DiskReservationSet,'reserve',lambda *a,**k:(_ for _ in()).throw(DiskReservationUnsupported('fixture')))
    original_try=h.value._try_bounded_native_case
    def attempt(*args):
        value=original_try(*args);calls.append(value);return value
    monkeypatch.setattr(h.value,'_try_bounded_native_case',attempt)
    @contextmanager
    def stage(amount):
        if stages and stages[-1][0]=='held':
            assert amount<=stages[-1][1]
            yield;return
        if stages:
            assert all(ref()is None for ref in references+owners)
            assert calls==[module._CasePreparation.LEGACY_FALLBACK]
            assert not h.calls
        stages.append(('held',amount))
        try:yield
        finally:stages.append(('released',amount))
    monkeypatch.setattr(h.value,'_memory_stage',stage)
    assert h.run()[0].result.status=='accepted'
    assert len(stages)==4 and all(ref()is None for ref in references+owners)
    assert_clean(h)


def test_real_memory_pool_fallback_releases_every_unit_before_new_acquire(harness,monkeypatch):
    h=harness;leases=[];original=memory.MemoryPool.lease
    monkeypatch.setattr(module,'settings',replace(module.settings,memory_budget_mb=10816))
    monkeypatch.setattr(h.value,'_memory_stage',MethodType(module.JudgeExecutor._memory_stage,h.value))
    monkeypatch.setattr(native.DiskReservationSet,'reserve',lambda *a,**k:(_ for _ in()).throw(DiskReservationUnsupported('fixture')))
    @contextmanager
    def lease(pool,amount,cancelled=None):
        assert memory._active_reservation.get()is None
        for path in pool.root.glob('unit-*.lock'):
            with path.open('a+b')as stream:
                fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
        leases.append(amount)
        with original(pool,amount,cancelled):yield
    monkeypatch.setattr(memory.MemoryPool,'lease',lease)
    assert h.run()[0].result.status=='accepted'
    assert leases==list(amounts(h))and memory._active_reservation.get()is None
    assert len(h.calls)==1
    assert_clean(h)


def test_input_read_error_preserves_system_error_without_actor(harness,monkeypatch):
    h=harness
    def fail(*args):raise ValueError('synthetic read failure')
    monkeypatch.setattr(h.value,'_case_text',fail)
    result,_=h.run()
    assert result.result.status=='system_error'and result.result.message=='testcase 1 system error: ValueError: synthetic read failure'
    assert not h.calls and len([e for e in h.events if isinstance(e,tuple)and e[0]=='memory+'])==1
    assert_clean(h)


def test_private_preparation_token_cannot_be_used_with_another_owner(harness):
    h=harness;wrong=module._PreparedNativeCase(object(),'','answer','')
    with pytest.raises(memory.WorkerUnhealthyError,match='preparation owner'):
        h.value._run_single_testcase_impl(['fixture'],h.job,{'judge_job_id':'job'},
            {'display_order':1},None,'source',None,native_files=object(),prepared_native=wrong)
    assert not h.calls and memory._unhealthy.is_set()


@pytest.mark.parametrize('failure',['cancel','capacity','unknown'])
def test_non_fallback_preparation_errors_never_take_legacy_lease_or_actor(harness,monkeypatch,failure):
    h=harness
    def fail(*args,**kwargs):
        if failure=='cancel':raise CancelledError('fixture')
        if failure=='capacity':raise DiskReservationCapacity('fixture')
        raise OSError('unconfirmed fixture')
    monkeypatch.setattr(native.DiskReservationSet,'reserve',fail)
    kind=CancelledError if failure=='cancel'else TaskFSCapacityError if failure=='capacity'else memory.WorkerUnhealthyError
    with pytest.raises(kind)as caught:h.run()
    assert not h.calls and 'cpu+'not in h.events
    assert len([e for e in h.events if isinstance(e,tuple)and e[0]=='memory+'])==1
    if failure=='unknown':
        owner=caught.value.native_case_owner;assert owner._unsafe and memory._unhealthy.is_set()
        owner._unsafe=False;owner.close()
    else:assert_clean(h)


def test_unknown_fallback_owner_close_quarantines_instead_of_reacquiring(harness,monkeypatch):
    h=harness;original=native.NativeCaseFiles.close
    monkeypatch.setattr(native.NativeCaseFiles,'prepare',lambda *a,**k:False)
    def close(owner):
        original(owner);owner.unhealthy('fixture_unknown_close')
    monkeypatch.setattr(native.NativeCaseFiles,'close',close)
    with pytest.raises(memory.WorkerUnhealthyError):h.run()
    assert not h.calls and len([e for e in h.events if isinstance(e,tuple)and e[0]=='memory+'])==1
    assert memory._unhealthy.is_set()


@pytest.mark.parametrize('kind',['wa','re','ole','bad_meta','watchdog','sigxfsz'])
def test_every_completion_branch_stays_file_backed_and_matches_20l(harness,monkeypatch,kind):
    h=harness
    if kind=='wa':h.state['stdout']=b'wrong\xff\r\n'
    elif kind=='re':h.state['meta'].update(status='RE',exitcode='1');h.state['stderr']=b'MemoryError\n'
    elif kind=='ole':h.state['sparse_stdout']=h.value.output_limit_bytes+1
    elif kind=='bad_meta':h.state['meta']={}
    elif kind=='watchdog':h.state['watchdog']=True
    else:h.state['meta'].update(status='SG',exitsig=str(int(module._sigxfsz)))
    bounded,_=h.run();assert h.events.count('full-decode')==0
    assert h.completions[-1].native_file_io and len(h.completions[-1].stdout_prefix)<=module.MAX_CASE_OUTPUT_BYTES
    monkeypatch.setattr(module,'settings',replace(module.settings,native_file_io_bounded_memory=False))
    legacy,_=h.run();assert bounded==legacy
    assert_clean(h)


@pytest.mark.parametrize('failure',['init','binary'])
def test_bounded_setup_failures_keep_original_result_without_legacy_execution(harness,monkeypatch,failure):
    h=harness;original=h.value._run_interruptible_isolate
    def run(command,**kwargs):
        if '--init'in command:
            if failure=='binary':raise FileNotFoundError('missing fixture')
            return subprocess.CompletedProcess(command,1,'','init fixture')
        return original(command,**kwargs)
    monkeypatch.setattr(h.value,'_run_interruptible_isolate',run)
    result,_=h.run()
    assert result.result.status=='system_error'and not h.calls
    assert h.events[0][1]==amounts(h)[0]and len([e for e in h.events if isinstance(e,tuple)and e[0]=='memory+'])==1
    assert_clean(h)


def test_unexpected_completion_cannot_turn_into_legacy_comparison(harness,monkeypatch):
    h=harness;original=h.value._run_command
    def run(*args,**kwargs):
        completed=original(*args,**kwargs);del completed.native_file_io;return completed
    monkeypatch.setattr(h.value,'_run_command',run)
    monkeypatch.setattr(h.value,'_outputs_match',lambda *a:pytest.fail('No legacy comparator'))
    with pytest.raises(memory.WorkerUnhealthyError)as caught:h.run()
    assert len(h.calls)==1 and memory._unhealthy.is_set()
    owner=caught.value.native_case_owner;owner._unsafe=False;owner.close()


@pytest.mark.parametrize('code',[0,1,3,7,137])
def test_checker_keeps_process_maximum_and_bounded_diagnostics(checker_harness,monkeypatch,code):
    h=checker_harness;h.state['checker_meta']={'time':'0.001','time-wall':'0.002','status':'RE','exitcode':str(code),'cg-mem':'90'}
    bounded,_=h.run_checker();amount=amounts(h,'jury\ufeff\n',checker=True)[0]
    assert h.events[0]==('memory+',amount)and h.events[-1]==('memory-',amount)
    assert h.state['read_policies']==[(16*1024,True),(16*1024,True)]
    assert len(h.calls)==2 and h.events.index('cpu-')<h.events.index('checker-run')
    monkeypatch.setattr(module,'settings',replace(module.settings,native_file_io_bounded_memory=False))
    legacy,_=h.run_checker();assert bounded==legacy
    assert_clean(h)


def test_maximum_sparse_unicode_output_has_bounded_python_heap(harness):
    h=harness;h.state['stdout']=('\U0001f60a'*16384).encode();h.state['stderr']=b''
    h.state['sparse_stdout']=native.STREAM_LIMIT_BYTES
    tracemalloc.start()
    try:
        result,_=h.run('');_,peak=tracemalloc.get_traced_memory()
    finally:tracemalloc.stop()
    assert result.result.status=='wrong_answer'and peak<16*1024**2
    assert h.completions[-1].stdout_size==native.STREAM_LIMIT_BYTES and 'full-decode'not in h.events
    # This excludes OS file cache: it supports the heap term, never total RSS.
    assert module.NATIVE_FILE_OUTPUT_HEAP_BYTES>=4*peak
    assert_clean(h)


def test_bounded_flag_is_default_off_in_new_process():
    env={k:v for k,v in os.environ.items()if k!='JUDGE_NATIVE_FILE_IO_BOUNDED_MEMORY'}
    env['PYTHONPATH']=str(Path(__file__).resolve().parents[1])
    result=subprocess.check_output([sys.executable,'-P','-B','-c',
        'from app.settings import settings;print(int(settings.native_file_io_bounded_memory))'],env=env)
    assert result.strip()==b'0'


def test_bounded_policy_changes_native_fingerprint_without_enabling_file_io(monkeypatch):
    from app import settings as sm,runtime_policy as rp,taskfs_flush
    monkeypatch.setattr(rp,'verify_go_cache_helper',lambda:None)
    monkeypatch.setattr(rp,'verify_go_telemetry_config',lambda:None)
    monkeypatch.setattr(taskfs_flush,'verify_flush_helper',lambda:{'binary_sha256':'fixed'})
    monkeypatch.setattr(rp,'TOOLS',{})
    monkeypatch.setattr(sm,'settings',replace(sm.settings,native_file_io_bounded_memory=False,native_file_io=False))
    before=rp.runtime_fingerprint()
    monkeypatch.setattr(sm,'settings',replace(sm.settings,native_file_io_bounded_memory=True))
    assert rp.runtime_fingerprint()!=before and sm.settings.native_file_io is False
