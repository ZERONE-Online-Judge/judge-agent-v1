"""Real private ext4 I/O + fake Isolate/arenas, never privileged execution."""
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import tracemalloc
from types import SimpleNamespace

import pytest

import app.executor as module
import app.native_file_io as native
import app.memory_pool as memory
from app.disk_spool import DiskReservationCapacity, DiskReservationUnsupported, _filesystem_type
from app.owned_capture import PrivateSpool
from app.taskfs import TaskFSCapacityError, TaskFSCleanupError


@pytest.fixture
def disk():
    parent = Path('/data/project/zerone_online_judge/artifacts/judge-io-v1-20261207')
    if not parent.is_dir(): parent = Path(__file__).resolve().parents[1]/'.pytest_cache'/'native-file-io'
    parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='native-file-test-',dir=parent) as temporary:
        root = Path(temporary); root.chmod(0o700)
        (root/'.taskfs').mkdir(mode=0o700)
        job = root/'job'; job.mkdir(mode=0o755)
        fd = os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_CLOEXEC)
        try:
            try: _filesystem_type(fd)
            except DiskReservationUnsupported: pytest.skip('A real persistent ext4 fixture is required')
        finally: os.close(fd)
        yield root,job


@pytest.fixture(autouse=True)
def reset_health():
    memory._unhealthy.clear()
    yield
    memory._unhealthy.clear()


@pytest.fixture
def harness(disk,monkeypatch):
    root,job = disk
    monkeypatch.setattr(module,'settings',replace(module.settings,native_file_io=True))
    value = object.__new__(module.JudgeExecutor)
    value.work_root, value.sandbox_mode = root,'isolate'
    value.output_limit_bytes, value.testcase_parallelism = 128*1024**2,2
    value._runtime_artifact_paths = lambda *a: ()
    value._testcase_time_limit_seconds = lambda *a: 1.0
    value._testcase_memory_limit_mb = lambda *a: 128
    events, arenas, completions, calls = [],[],[],[]
    state = {'stdout':b'answer\n','stderr':b'warning','meta':{'time':'0.012','time-wall':'0.020',
             'status':'OK','exitcode':'0','cg-mem':'77'},'cancel':False,'cleanup_error':False,'reset_error':False}
    @contextmanager
    def stage(mib):
        events.append(('memory+',mib))
        try: yield
        finally: events.append(('memory-',mib))
    value._memory_stage = stage
    class CPUs:
        @contextmanager
        def lease(self,**kwargs):
            events.append('cpu+')
            try: yield (100,None)
            finally: events.append('cpu-')
    value.cpu_pool = CPUs()
    temporary = []
    def arena(root,**kwargs):
        assert kwargs == {'extra_reserved_bytes':1024**3}
        item = tempfile.TemporaryDirectory(prefix='native-file-arena-test-',dir='/dev/shm')
        temporary.append(item)
        folder = Path(item.name)
        values = {key:folder/key for key in ('work','tmp','box','streams','shm')}
        for path in values.values(): path.mkdir(mode=0o700)
        current = SimpleNamespace(**values,actor_cleanup_confirmed=True)
        current.mount_shm = lambda size:events.append('shm')
        def close():
            events.append(('arena-close',current.actor_cleanup_confirmed))
            if state['reset_error']: raise TaskFSCleanupError('synthetic reset failure')
            if (current.work/'checker-cases').exists() and state.get('checker_reset_error'):
                raise state['checker_reset_error']
        current.close = close
        arenas.append(current); return current
    monkeypatch.setattr(module.TaskFilesystem,'create',arena)
    def isolate(command,**kwargs):
        checker_run=(arenas[-1].work/'checker-cases').exists()
        if '--init' in command:
            events.append('init'); assert not arenas[-1].actor_cleanup_confirmed
            if checker_run and state.get('checker_init_cancel'):
                raise CancelledError('synthetic checker init cancellation')
            return subprocess.CompletedProcess(command,0,'','')
        assert '--run' in command
        calls.append(kwargs); events.append('run')
        assert not arenas[-1].actor_cleanup_confirmed
        if checker_run:
            state['last_checker']=True
            events.append('checker-run')
            case=arenas[-1].work/'checker-cases'/'001'
            state['checker_bytes']={name:(case/(name+'.txt')).read_bytes() for name in ('input','actual','expected')}
            state['checker_modes']={name:stat.S_IMODE((case/(name+'.txt')).stat().st_mode) for name in ('input','actual','expected')}
            os.write(kwargs['stdout'].fileno(),state.get('checker_stdout',b''))
            os.write(kwargs['stderr'].fileno(),state.get('checker_stderr',b'checker detail'))
            if state.get('checker_cancel'):raise CancelledError('synthetic checker cancellation')
            return subprocess.CompletedProcess(command,0,None,None)
        state['last_checker']=False
        os.write(kwargs['stdout'].fileno(),state['stdout'])
        os.write(kwargs['stderr'].fileno(),state['stderr'])
        if state.get('sparse_stdout') is not None:
            os.ftruncate(kwargs['stdout'].fileno(),state['sparse_stdout'])
        if state.get('sparse_stderr') is not None:
            os.ftruncate(kwargs['stderr'].fileno(),state['sparse_stderr'])
        if state.get('watchdog'): raise subprocess.TimeoutExpired(command,1)
        if state.get('run_cancel'): raise CancelledError('synthetic actor cancellation')
        return subprocess.CompletedProcess(command,0,None,None)
    value._run_interruptible_isolate = isolate
    value._read_isolate_meta = lambda _:(state.get('checker_meta',{
        'time':'0.001','time-wall':'0.003','status':'OK','exitcode':'0','cg-mem':'90'})
        if state.get('last_checker') else state['meta'])
    def cleanup(box):
        events.append('box-cleanup')
        assert box == 100 and not arenas[-1].actor_cleanup_confirmed
        if state['cleanup_error'] or ((arenas[-1].work/'checker-cases').exists() and state.get('checker_cleanup_error')):
            memory.quarantine('synthetic box cleanup failure')
            raise module.UnreapedNativeSandbox('synthetic box cleanup failure')
        if state.get('cancel_after_cleanup'): state['cancel'] = True
    monkeypatch.setattr(module,'cleanup_isolate_box',cleanup)
    value._cancelled = lambda:state['cancel']
    completed = module.JudgeExecutor._completed_process
    def result(executor,*args,**kwargs):
        item = completed(executor,*args,**kwargs); completions.append(item); return item
    monkeypatch.setattr(module.JudgeExecutor,'_completed_process',result)
    raw_read = module.JudgeExecutor._read_limited_text
    def read(executor,stream):
        events.append('full-decode')
        state.setdefault('read_policies',[]).append((getattr(executor,'text_capture_limit_bytes',None),
                                                   getattr(executor,'text_capture_tail',False)))
        return raw_read(executor,stream)
    monkeypatch.setattr(module.JudgeExecutor,'_read_limited_text',read)
    original_capture = PrivateSpool.capture
    def capture(spool,*args,**kwargs):
        events.append('capture')
        assert events[-2] == 'box-cleanup' and not arenas[-1].actor_cleanup_confirmed
        assert not args[0].closed and not args[1].closed
        if state.get('capture_capacity'): raise OSError(errno.ENOSPC,'synthetic output capacity')
        return original_capture(spool,*args,**kwargs)
    monkeypatch.setattr(PrivateSpool,'capture',capture)
    def run(expected='answer\n',**overrides):
        jobdata={'judge_job_id':'job','submission':{'language':'cpp17','submission_kind':'participant'},
                 'problem':{},'_native_artifacts':()}
        jobdata.update(overrides)
        testcase={'display_order':1,'input_text':'one\u00a0two\ufeff\n','output_text':expected}
        result = value._run_single_testcase(state.get('command',['fixture']),job,jobdata,testcase,None,'source-sha',None)
        return result,testcase
    yield SimpleNamespace(value=value,root=root,job=job,state=state,events=events,arenas=arenas,
                          completions=completions,calls=calls,run=run)
    for item in temporary: item.cleanup()


@pytest.fixture
def checker_harness(harness,monkeypatch):
    h=harness
    h.value.checker_sandbox_mode='isolate'
    directory=h.job/'checker';directory.mkdir(mode=0o755);directory.chmod(0o755)
    binary=directory/'checker';binary.write_bytes(b'not executed');binary.chmod(0o755)
    checker=module.PreparedChecker([str(binary)],directory)
    owners=[];original=native.NativeCaseFiles.__init__
    def construct(owner,*args,**kwargs):
        original(owner,*args,**kwargs);owners.append(owner)
    monkeypatch.setattr(native.NativeCaseFiles,'__init__',construct)
    def run(expected='jury\ufeff\n',strict=False):
        job={'judge_job_id':'job','submission':{'language':'cpp17','submission_kind':'participant'},
             'problem':{},'_native_artifacts':(),'scoring_mode':'ioi' if strict else 'icpc'}
        case={'display_order':1,'input_text':'one\u00a0two\ufeff\n','output_text':expected}
        return h.value._run_single_testcase(['fixture'],h.job,job,case,checker,'source-sha',None),case
    h.run_checker=run;h.checker=checker;h.owners=owners
    return h


def assert_clean(h):
    private = h.job/'.case-file-io'
    assert not private.exists() or not list(private.iterdir())
    assert not memory._unhealthy.is_set()


@pytest.mark.parametrize("native_io", [True, False])
@pytest.mark.parametrize("metrics, expected", [
    ({"cg-mem": "0", "max-rss": "2048"}, 2048),
    ({"cg-mem": "invalid", "max-rss": "2048"}, 2048),
    ({"cg-mem": "-1", "max-rss": "2048"}, 2048),
    ({"cg-mem": "0", "max-rss": "0"}, None),
    ({"max-rss": "-1"}, None),
    ({}, None),
])
def test_memory_is_scoped_to_current_case(harness, monkeypatch, native_io, metrics, expected):
    monkeypatch.setattr(module, "settings", replace(module.settings, native_file_io=native_io))
    # Simulate an unrelated large child that finished earlier on this agent.
    monkeypatch.setattr("resource.getrusage", lambda who: SimpleNamespace(ru_maxrss=131072))
    first, _ = harness.run()
    assert first.result.memory_kb == 77
    meta = harness.state["meta"]
    del meta["cg-mem"]
    meta.update(metrics, time="0.007")
    second, _ = harness.run()
    assert second.result.status == "accepted"
    assert second.result.runtime_ms == 7
    assert second.result.memory_kb == expected
    assert_clean(harness)


def test_metadata_only_success_full_capture_and_original_memory_reservation(harness):
    h = harness
    result,_ = h.run()
    assert result.result.status == 'accepted' and result.result.runtime_ms == 12 and result.result.memory_kb == 77
    completed = h.completions[-1]
    assert completed.native_file_io and completed.stdout == ''
    assert completed.stdout_prefix == b'answer\n' and completed.stdout_size == 7
    assert completed.execution_timing.cpu_seconds == .012
    assert 'full-decode' not in h.events
    assert h.events.index('box-cleanup') < h.events.index('capture') < h.events.index(('arena-close',True)) < h.events.index('cpu-')
    assert all(stream.closed for stream in (h.calls[0]['stdin'],h.calls[0]['stdout'],h.calls[0]['stderr']))
    expected = 128+512+((20*h.value.output_limit_bytes+3*__import__('sys').getsizeof('one\u00a0two\ufeff\n')
                        +3*__import__('sys').getsizeof('answer\n')+1024**2-1)//1024**2)
    assert h.events[0] == ('memory+',expected)
    assert h.events[-1] == ('memory-',expected)
    assert_clean(h)


@pytest.mark.parametrize('actual,expected',[(b'answer \n','answer'),(b'\xff','\udcff'),
    (b'\xef\xbb\xbfanswer','answer'),(b'a\r\nb','a\nb'),(b'  a\n b\t','a\n b'),
    (b'\xef\xbb\xbfanswer','\ufeffanswer'),
    (b'a\n\n b','a\n b'),('astral \U0001f60a\u00a0\n'.encode(),'astral \U0001f60a')])
def test_verdict_and_wrong_answer_message_equal_legacy(harness,monkeypatch,actual,expected):
    h = harness; h.state['stdout'] = actual
    result,_ = h.run(expected)
    monkeypatch.setattr(module,'settings',replace(module.settings,native_file_io=False))
    legacy,_ = h.run(expected)
    assert result == legacy
    assert_clean(h)


def test_long_crlf_invalid_utf8_actual_snippet_has_identical_single_truncation(harness,monkeypatch):
    h = harness; h.state['stdout'] = b'x'*1999+b'\r\n'+b'\xff'*10000
    result,_ = h.run('different')
    monkeypatch.setattr(module,'settings',replace(module.settings,native_file_io=False))
    legacy,_ = h.run('different')
    assert result == legacy and result.result.message.count('truncated') == 1
    assert '.case-file-io' not in result.result.message and 'capture-' not in result.result.message


def test_file_backed_expected_decodes_bom_once_before_inline_snapshot(harness):
    h=harness
    source=h.root/'input.raw';source.write_bytes(b'\xef\xbb\xbf1\xc2\xa02\n')
    expected=h.root/'expected.raw';expected.write_bytes(b'\xef\xbb\xbf\xef\xbb\xbfanswer')
    h.state['stdout']=b'\xef\xbb\xbfanswer'
    job={'judge_job_id':'job','submission':{'language':'cpp17','submission_kind':'participant'},
         'problem':{},'_native_artifacts':()}
    case={'display_order':1,'input_storage_key':str(source),'output_storage_key':str(expected)}
    result=h.value._run_single_testcase(['fixture'],h.job,job,case,None,'source-sha',None)
    assert result.result.status=='accepted'
    assert '_native_output_path' not in case and '_native_input_path' not in case
    assert 'full-decode' not in h.events
    assert_clean(h)


def test_collect_all_preview_is_same_bytes_and_same_budget_input(harness,monkeypatch):
    h = harness; h.state['stdout'] = b'x'*(module.MAX_CASE_OUTPUT_BYTES+123)
    submission={'language':'cpp17','submission_kind':'editor_verification'}
    result,case = h.run('different',submission=submission,collect_all_results=True)
    monkeypatch.setattr(module,'settings',replace(module.settings,native_file_io=False))
    old,oldcase = h.run('different',submission=submission,collect_all_results=True)
    assert result == old
    assert case['_editor_output'] == oldcase['_editor_output'] == b'x'*module.MAX_CASE_OUTPUT_BYTES
    assert case['_editor_output_total_bytes'] == oldcase['_editor_output_total_bytes'] == module.MAX_CASE_OUTPUT_BYTES+123
    assert_clean(h)


@pytest.mark.parametrize('mode',['re','oom','ole','bad-meta','nan-meta','watchdog','sigxfsz','exit124','exit137','cpu-tle'])
def test_valid_nonzero_capture_and_unknown_measurement_legacy_have_same_verdict(harness,monkeypatch,mode):
    h = harness
    h.state['stdout'],h.state['stderr'] = b'program stdout',b'MemoryError\n'
    if mode == 're': h.state['meta']['exitcode'] = '9'
    if mode == 'oom': h.state['meta']['cg-oom-killed'] = '1'
    if mode == 'ole':
        h.value.output_limit_bytes = 8
    if mode == 'bad-meta': h.state['meta'] = {}
    if mode == 'nan-meta': h.state['meta']['time'] = 'NaN'
    if mode == 'watchdog': h.state['watchdog'] = True
    if mode == 'sigxfsz': h.state['meta'].update(status='SG',exitsig=str(int(module._sigxfsz)))
    if mode == 'exit124': h.state['meta'].update(status='RE',exitcode='124')
    if mode == 'exit137': h.state['meta'].update(status='RE',exitcode='137')
    if mode == 'cpu-tle': h.state['meta'].update(status='TO',time='1.005')
    result,_ = h.run()
    captured = mode in {'re','oom','exit124','exit137','cpu-tle'}
    assert ('capture' in h.events) is captured
    assert h.events.count('full-decode') == 0
    assert getattr(h.completions[-1],'native_file_io',False)
    monkeypatch.setattr(module,'settings',replace(module.settings,native_file_io=False))
    old,_ = h.run()
    assert result == old
    assert_clean(h)


@pytest.mark.parametrize('executable,stderr,stdout,fallback,exitcode,status,extra',[
    ('python3.11',b'Traceback\nMemoryError\n',b'output','',1,'RE',{}),
    ('python3.13',b'MemoryError\r\n',b'output','',1,'RE',{}),
    ('python3.14',b'actual error',b'MemoryError','',1,'RE',{}),
    ('pypy3',b'Fatal RPython error: out of memory',b'','',1,'RE',{}),
    ('node',b'FATAL ERROR: Reached heap ',b'limit','',1,'RE',{}),
    ('node',b'',b'output','Out of memory.',1,'RE',{}),
    ('Main',b'System.OutOfMemoryEx',b'ception','',1,'RE',{}),
    ('java',b'Java heap',b' space','',1,'RE',{}),
    ('java',b'java.lang.OutOfMemoryError',b'output','',1,'RE',{}),
    ('fixture',b'error\r\n\xff',b'output','',137,'RE',{}),
    ('fixture',b'error',b'output','',137,'RE',{'cg-oom-killed':'1'}),
    ('python3.11',b'',b'\xef\xbb\xbf\xff\r\n','',1,'RE',{}),
])
def test_integrated_streaming_memory_classification_and_raw_tail_equal_legacy(
        harness,monkeypatch,executable,stderr,stdout,fallback,exitcode,status,extra):
    h=harness
    h.state.update(command=[executable],stderr=stderr,stdout=stdout)
    h.state['meta'].update(exitcode=str(exitcode),status=status,message=fallback,**extra)
    result,case=h.run(submission={'language':'cpp17','submission_kind':'editor_verification'},collect_all_results=True)
    assert h.completions[-1].native_file_io and 'full-decode'not in h.events
    assert 'capture'in h.events
    monkeypatch.setattr(module,'settings',replace(module.settings,native_file_io=False))
    legacy,oldcase=h.run(submission={'language':'cpp17','submission_kind':'editor_verification'},collect_all_results=True)
    assert result==legacy
    assert case['_editor_output']==oldcase['_editor_output']
    assert case['_editor_output_total_bytes']==oldcase['_editor_output_total_bytes']
    assert_clean(h)


def test_maximum_stderr_failure_does_not_materialize_full_unicode(harness):
    h=harness
    h.state.update(command=['python3.11'],stderr=b'',sparse_stderr=128*1024**2)
    h.state['meta'].update(status='RE',exitcode='1')
    tracemalloc.start()
    try:
        result,_=h.run()
        _,peak=tracemalloc.get_traced_memory()
    finally:tracemalloc.stop()
    assert result.result.status=='runtime_error'and result.result.message=='\x00'*4000
    assert h.completions[-1].native_file_io and 'full-decode'not in h.events
    assert peak<8*1024**2
    assert_clean(h)


@pytest.mark.parametrize('mode',['ole','missing-meta','watchdog'])
def test_large_fixed_error_outcome_reads_only_bounded_preview(harness,mode):
    h=harness
    size=h.value.output_limit_bytes+(1 if mode=='ole'else 0)
    h.state['sparse_stdout']=size
    if mode=='missing-meta':h.state['meta']={}
    if mode=='watchdog':h.state['watchdog']=True
    tracemalloc.start()
    try:
        result,case=h.run(submission={'language':'cpp17','submission_kind':'editor_verification'},collect_all_results=True)
        _,peak=tracemalloc.get_traced_memory()
    finally:tracemalloc.stop()
    assert result.result.status==('output_limit_exceeded'if mode=='ole'else'system_error')
    assert h.completions[-1].stdout_size==size
    assert len(case['_editor_output'])==module.MAX_CASE_OUTPUT_BYTES
    assert case['_editor_output_total_bytes']==size
    assert 'full-decode'not in h.events and 'capture'not in h.events
    assert len(h.calls)==1 and peak<8*1024**2
    assert_clean(h)


def test_failure_scan_cancellation_after_actor_return_reclaims_owned_files(harness,monkeypatch):
    h=harness;h.state.update(stderr=b'error',command=['python3.11'])
    h.state['meta'].update(status='RE',exitcode='1')
    original=native.scan_failure_files
    def scan(stdout,stderr,**options):
        read=stdout.read_at
        def cancel(*args,**kwargs):
            body=read(*args,**kwargs);h.state['cancel']=True;return body
        stdout.read_at=cancel
        return original(stdout,stderr,**options)
    monkeypatch.setattr(native,'scan_failure_files',scan)
    with pytest.raises(CancelledError):h.run()
    assert len(h.calls)==1 and h.events.index('cpu-')<h.events.index(('memory-',h.events[0][1]))
    assert_clean(h)


def test_failure_scan_identity_error_quarantines_and_preserves_workspace(harness,monkeypatch):
    from app.output_files import SnapshotError
    h=harness;h.state['meta'].update(status='RE',exitcode='1')
    def fail(*args,**kwargs):raise SnapshotError('synthetic stopped file identity error')
    monkeypatch.setattr(native,'scan_failure_files',fail)
    with pytest.raises(memory.WorkerUnhealthyError) as caught:h.run()
    owner=caught.value.native_case_owner
    assert memory._unhealthy.is_set()and owner._unsafe and owner.directory.exists()
    assert (h.job/'cases'/'001').exists()
    assert all(stream.closed for stream in owner.streams)
    assert h.arenas[0].actor_cleanup_confirmed and 'cpu-'in h.events
    with pytest.raises(memory.WorkerUnhealthyError):owner.close()
    # Explicit test-only recovery: the injected error did not change an inode.
    owner._unsafe=False;owner.close()


@pytest.mark.parametrize('reason',['unsupported','encoding','too-large'])
def test_capability_fallback_is_before_actor_and_never_replays(harness,monkeypatch,reason):
    h = harness
    expected = 'answer\n'
    if reason == 'unsupported':
        monkeypatch.setattr(native.DiskReservationSet,'reserve',lambda *a,**k:(_ for _ in ()).throw(DiskReservationUnsupported('fixture')))
    elif reason == 'encoding': expected='\ud800'
    else: monkeypatch.setattr(native,'STREAM_LIMIT_BYTES',3)
    result,_ = h.run(expected)
    assert len(h.calls) == 1 and 'capture' not in h.events and h.events.count('full-decode') == 2
    assert not getattr(h.completions[-1],'native_file_io',False)
    assert_clean(h)


def test_capacity_before_actor_defers_without_actor_or_false_result(harness,monkeypatch):
    h = harness
    monkeypatch.setattr(native.DiskReservationSet,'reserve',lambda *a,**k:(_ for _ in ()).throw(DiskReservationCapacity('fixture')))
    with pytest.raises(TaskFSCapacityError): h.run()
    assert not h.calls and 'cpu+' not in h.events
    assert_clean(h)


@pytest.mark.parametrize('when',['run_cancel','cancel_after_cleanup'])
def test_cancel_closes_every_source_then_resets_arena_before_memory_release(harness,when):
    h = harness; h.state[when] = True
    with pytest.raises(CancelledError): h.run()
    assert h.events.index('box-cleanup') < h.events.index(('arena-close',True)) < h.events.index('cpu-')
    assert all(stream.closed for stream in (h.calls[0]['stdin'],h.calls[0]['stdout'],h.calls[0]['stderr']))
    assert_clean(h)


def test_cancel_between_original_closes_still_closes_both_then_resets(harness,monkeypatch):
    h=harness
    original=native.TrackedCloseFile.close
    def close(stream):
        before=stream.confirmed
        result=original(stream)
        # stdout is the second tracked file; source adoption closes it first.
        if not before and h.calls and stream is h.calls[0]['stdout']:
            h.state['cancel']=True
        return result
    monkeypatch.setattr(native.TrackedCloseFile,'close',close)
    with pytest.raises(CancelledError): h.run()
    assert all(h.calls[0][name].closed for name in ('stdin','stdout','stderr'))
    assert ('arena-close',True) in h.events
    assert_clean(h)


def test_cancel_after_adoption_before_compare_reclaims_capture(harness,monkeypatch):
    import app.owned_capture as captures
    h=harness
    original=captures.OwnedCapture.__init__
    def construct(owner,*args,**kwargs):
        original(owner,*args,**kwargs)
        h.state['cancel']=True
    monkeypatch.setattr(captures.OwnedCapture,'__init__',construct)
    with pytest.raises(CancelledError): h.run()
    assert ('arena-close',True) in h.events and 'cpu-' in h.events
    assert_clean(h)


def test_reset_failure_still_reclaims_known_capture_owner(harness):
    h = harness; h.state['reset_error'] = True
    with pytest.raises(memory.WorkerUnhealthyError): h.run()
    assert 'capture' in h.events and memory._unhealthy.is_set()
    assert not list((h.job/'.case-file-io').iterdir())


def test_partial_capture_capacity_closes_sources_and_resets_before_defer(harness,monkeypatch):
    h = harness
    original, writes = os.write, []
    def write(fd,body):
        target = os.readlink('/proc/self/fd/'+str(fd))
        if '/capture-' in target and target.endswith('/stdout'):
            writes.append(1)
            if len(writes)>1: raise OSError(errno.ENOSPC,'synthetic partial capture capacity')
            return original(fd,body[:3])
        return original(fd,body)
    monkeypatch.setattr(os,'write',write)
    with pytest.raises(TaskFSCapacityError): h.run()
    assert len(writes)==2
    assert h.events.index('box-cleanup') < h.events.index(('arena-close',True)) < h.events.index('cpu-')
    assert all(stream.closed for stream in h.calls[0].values() if isinstance(stream,native.TrackedCloseFile))
    assert_clean(h)


def test_unknown_original_close_is_never_retried_and_preserves_workspace(harness,monkeypatch):
    h = harness
    original, files, failures = module.tempfile.TemporaryFile, [], []
    class Broken:
        def __init__(self,file): self.file=file
        def __getattr__(self,name): return getattr(self.file,name)
        def close(self):
            failures.append(1); self.file.close()
            raise OSError(errno.EIO,'synthetic close completed but failed')
    def opened(*args,**kwargs):
        result=original(*args,**kwargs); files.append(result)
        return Broken(result) if len(files)==2 else result
    monkeypatch.setattr(module.tempfile,'TemporaryFile',opened)
    with pytest.raises(memory.WorkerUnhealthyError) as caught: h.run()
    assert failures == [1] and all(file.closed for file in files)
    assert memory._unhealthy.is_set() and not h.arenas[0].actor_cleanup_confirmed
    assert not any(isinstance(event,tuple) and event[0]=='arena-close' for event in h.events)
    assert (h.job/'cases'/'001').exists()  # WorkerUnhealthy bypasses workspace removal.
    owner = caught.value.native_case_owner
    assert owner._unsafe and owner.directory.exists()
    with pytest.raises(memory.WorkerUnhealthyError): owner.close()
    # Explicit test-only recovery knows every synthetic underlying FD is gone.
    owner._unsafe=False; owner.close()


def test_unknown_box_cleanup_never_captures_or_marks_arena_ready(harness):
    h = harness; h.state['cleanup_error'] = True
    with pytest.raises(memory.WorkerUnhealthyError): h.run()
    assert 'capture' not in h.events and not h.arenas[0].actor_cleanup_confirmed
    assert all(stream.closed for stream in (h.calls[0]['stdin'],h.calls[0]['stdout'],h.calls[0]['stderr']))
    assert memory._unhealthy.is_set()


def test_repeated_cases_and_parallel_jobs_have_no_spool_or_fd_growth(harness):
    h = harness; before = len(os.listdir('/proc/self/fd'))
    for _ in range(12):
        assert h.run()[0].result.status == 'accepted'
        assert_clean(h)
    assert len(os.listdir('/proc/self/fd')) == before


def test_capture_survives_pooled_reset_override_until_case_owner_closes_it(harness):
    h = harness
    current = h.value._run_isolate_box_in_arena
    events = h.events
    # The real fresh setup creates one mock arena, then the explicit fake pool
    # invokes the same real inner execution but raises during __exit__.
    make = module.TaskFilesystem.create
    staged = make(h.root/'.taskfs',extra_reserved_bytes=1024**3)
    class Lease:
        def __enter__(self): events.append('pool+'); return staged
        def __exit__(self,*exc):
            assert staged.actor_cleanup_confirmed
            assert all(s.closed for s in h.calls[-1].values() if isinstance(s,native.TrackedCloseFile))
            events.append('pool-reset')
            memory.quarantine('synthetic pooled reset failure')
            raise memory.WorkerUnhealthyError('synthetic pooled reset failure')
    h.value._native_taskfs_pool=SimpleNamespace(lease=Lease)
    with pytest.raises(memory.WorkerUnhealthyError): h.run()
    assert events.index('capture') < events.index('pool-reset') < events.index('cpu-')
    assert not list((h.job/'.case-file-io').iterdir())


def test_flag_false_does_not_construct_owner_or_pass_optional_keyword(harness,monkeypatch):
    h=harness
    monkeypatch.setattr(module,'settings',replace(module.settings,native_file_io=False))
    monkeypatch.setattr(module,'NativeCaseFiles',lambda *a,**k:pytest.fail('Disabled path constructed an owner'))
    original=h.value._run_command
    def run(*args,**kwargs):
        assert 'native_files' not in kwargs
        return original(*args,**kwargs)
    h.value._run_command=run
    assert h.run()[0].result.status=='accepted'
    assert h.events.count('full-decode')==2 and 'capture' not in h.events
    assert not (h.job/'.case-file-io').exists()


def test_maximum_stdout_capture_and_snippet_never_materialize_full_text(harness):
    h=harness;h.state['stdout']=b'';h.state['stderr']=b''
    h.state['sparse_stdout']=native.STREAM_LIMIT_BYTES
    tracemalloc.start()
    try:
        result,_=h.run('')
        _,peak=tracemalloc.get_traced_memory()
    finally: tracemalloc.stop()
    assert result.result.status=='wrong_answer'
    assert result.result.message.endswith('...(truncated '+str(native.STREAM_LIMIT_BYTES-2000)+' chars)')
    assert h.completions[-1].stdout_size==native.STREAM_LIMIT_BYTES
    assert h.completions[-1].stdout_prefix==b'\x00'*module.MAX_CASE_OUTPUT_BYTES
    assert 'full-decode' not in h.events and peak<8*1024**2
    assert_clean(h)


def test_timeout_confirmation_replaces_preview_and_reclaims_both_case_owners(harness):
    h=harness
    original=h.value._run_interruptible_isolate
    def isolate(command,**kwargs):
        if '--run' in command:
            h.state['stdout']=b'superseded' if not h.calls else b'answer\n'
        return original(command,**kwargs)
    h.value._run_interruptible_isolate=isolate
    h.value._read_isolate_meta=lambda _: ({'time':'0.01','time-wall':'0.02','status':'TO'} if len(h.calls)==1
        else {'time':'0.012','time-wall':'0.02','status':'OK','exitcode':'0','cg-mem':'77'})
    case={'display_order':1,'input_text':'','output_text':'answer\n'}
    job={'judge_job_id':'job','submission':{'language':'cpp17','submission_kind':'editor_verification'},
         'problem':{},'collect_all_results':True}
    result=h.value._run_testcases_impl(['fixture'],h.job,job,[case],'source-sha')
    assert result.status=='accepted' and len(h.calls)==2
    evidence=result.testcase_results[0]
    assert evidence['attempts']==2 and evidence['retry_reason']=='unknown'
    assert __import__('base64').b64decode(evidence['output_base64'])==b'answer\n'
    assert '_editor_output' not in case and '_editor_output_total_bytes' not in case
    assert h.events.count('capture')==2
    assert_clean(h)


def test_parallel_case_owners_are_distinct_without_shared_executor_state(disk):
    root,_=disk
    before=len(os.listdir('/proc/self/fd'))
    def run(index):
        job=root/('job-'+str(index));job.mkdir(mode=0o755)
        with native.NativeCaseFiles(root,job,'job-'+str(index),1) as owner:
            assert owner.prepare('value-'+str(index))
            with tempfile.TemporaryDirectory(prefix='parallel-native-streams-',dir='/dev/shm') as temporary:
                streams=Path(temporary)
                stdout=owner.track(tempfile.TemporaryFile(dir=streams))
                stderr=owner.track(tempfile.TemporaryFile(dir=streams))
                stdin=owner.track(tempfile.TemporaryFile())
                stdout.write(('value-'+str(index)).encode());stdout.flush()
                arena=SimpleNamespace(streams=streams,actor_cleanup_confirmed=False)
                owner.finish_invocation(cleanup=lambda:None,attempted=True,ready=True,arena=arena,
                                        stdout=stdout,stderr=stderr,stdin=stdin,meta_dir=None)
                assert arena.actor_cleanup_confirmed and owner.compare()==(True,None)
                name=owner.directory.name
        assert not list((job/'.case-file-io').iterdir())
        return name
    with ThreadPoolExecutor(max_workers=4) as pool:
        names=list(pool.map(run,range(8)))
    assert len(set(names))==8 and len(os.listdir('/proc/self/fd'))==before


@pytest.mark.parametrize('kind',sorted(native.KINDS))
def test_known_kinds_use_native_owner_when_other_contracts_match(kind):
    value = SimpleNamespace(sandbox_mode='isolate',output_limit_bytes=128*1024**2,cpu_pool=object())
    job={'submission':{'submission_kind':kind}}
    assert native.eligible(value,job,None,True)


@pytest.mark.parametrize('change',[{'kind':'unknown'},{'reference_output':True},{'protocol':'editor-execute-v1'},
    {'task_type':'execute'},{'checker':object()},{'enabled':False},{'mode':'local'},{'compiler':object()},
    {'cpu_pool':None}])
def test_ineligible_cases_are_legacy(change):
    value = SimpleNamespace(sandbox_mode=change.get('mode','isolate'),output_limit_bytes=128*1024**2,
                            cpu_pool=change.get('cpu_pool',object()))
    if 'compiler' in change: value._compiler_plan=change['compiler']
    job={'submission':{'submission_kind':change.get('kind','participant')}}
    job.update({k:v for k,v in change.items() if k in {'reference_output','protocol','task_type'}})
    assert not native.eligible(value,job,change.get('checker'),change.get('enabled',True))


def test_checker_handoff_is_after_participant_cpu_and_uses_private_final_inodes(checker_harness):
    h=checker_harness
    result,_=h.run_checker()
    assert result.result.status=='accepted' and len(h.calls)==2
    assert h.events.index('cpu-')<h.events.index('checker-run')
    assert h.events.count('capture')==1  # Never capture diagnostic checker output.
    assert h.state['checker_bytes']=={'input':b'one two\n','actual':b'answer\n','expected':'jury\ufeff\n'.encode()}
    assert set(h.state['checker_modes'].values())=={0o444}
    assert h.state['read_policies']==[(16*1024,True),(16*1024,True)]
    owner=h.owners[-1]
    assert owner.expected_relative is None and owner._closed and owner.checker_files.cleanup_confirmed
    assert owner.checker_context is None and not owner.checker_files.case_dir.exists()
    assert h.events[0][1]>1024  # Existing whole-case process=max(participant,checker).
    assert_clean(h)


@pytest.mark.parametrize('code,strict',[(0,False),(1,False),(2,False),(4,False),(8,False),(3,False),(7,False),
    (124,False),(137,False),(-11,False),(127,False),(1,True),(2,True),(4,True),(8,True)])
def test_checker_mapping_and_every_message_match_legacy(checker_harness,monkeypatch,code,strict):
    h=checker_harness
    h.state['stdout']=b'actual\r\n'+b'\xff'*2100
    h.state['checker_stderr']=b'checker detail\xff'*800
    h.state['checker_meta']={'time':'0.001','time-wall':'0.002','status':'RE','exitcode':str(code),'cg-mem':'90'}
    result,_=h.run_checker(strict=strict)
    monkeypatch.setattr(module,'settings',replace(module.settings,native_file_io=False))
    old,_=h.run_checker(strict=strict)
    assert result==old
    assert_clean(h)


def test_missing_checker_runtime_error_matches_legacy(checker_harness,monkeypatch):
    h=checker_harness;original=h.value._run_interruptible_isolate
    def isolate(command,**kwargs):
        if '--run' in command and (h.arenas[-1].work/'checker-cases').exists():
            raise FileNotFoundError('synthetic missing runtime')
        return original(command,**kwargs)
    h.value._run_interruptible_isolate=isolate
    result,_=h.run_checker()
    monkeypatch.setattr(module,'settings',replace(module.settings,native_file_io=False))
    old,_=h.run_checker()
    assert result==old and result.result.status=='system_error'
    assert 'isolate:binary unavailable' in result.result.message
    assert_clean(h)


def test_checker_actor_cancellation_preserves_exception_after_known_cleanup(checker_harness):
    h=checker_harness;h.state['checker_cancel']=True
    with pytest.raises(CancelledError,match='checker cancellation'):h.run_checker()
    assert len(h.calls)==2 and all(stream.closed for owner in h.owners for stream in owner.streams)
    assert h.events.count('cpu-')==2 and h.events.count(('arena-close',True))==2
    assert h.owners[-1]._closed and h.owners[-1].checker_files.cleanup_confirmed
    assert_clean(h)


def _test_recover_checker(owner):
    """Fault-injection recovery only; all fake underlying streams are closed."""
    assert all(stream._stream.closed for stream in owner.streams)
    for stream in owner.streams:stream.confirmed=True
    owner._unsafe=False
    if owner.checker_invocation is not None:
        owner.checker_invocation.cleanup_unknown=False
        owner.checker_invocation.released.update(owner.checker_invocation.acquired)
    if owner.checker_context is not None:
        owner.checker_context._unsafe=False;owner.checker_files._unsafe=False
    owner.close()


@pytest.mark.parametrize('error',[TaskFSCleanupError('checker reset failure'),
    CancelledError('checker reset cancelled'),TaskFSCapacityError('checker reset capacity')])
def test_checker_reset_override_is_unknown_not_successful_context_close(checker_harness,error):
    h=checker_harness;h.state['checker_reset_error']=error
    with pytest.raises(memory.WorkerUnhealthyError) as caught:h.run_checker()
    owner=caught.value.native_case_owner
    try:
        assert owner._unsafe and owner.checker_context is not None
        assert owner.checker_context in owner.checker_files._contexts
        assert owner.checker_files.case_dir.exists() and owner.capture._spool.directory.exists()
        assert (h.job/'cases'/'001').exists() and memory._unhealthy.is_set()
        assert not owner.checker_files.cleanup_confirmed
    finally:_test_recover_checker(owner)


def test_checker_original_close_ambiguity_keeps_context_and_host_owner(checker_harness,monkeypatch):
    h=checker_harness
    original,files,failures=module.tempfile.TemporaryFile,[],[]
    class Broken:
        def __init__(self,file):self.file=file
        def __getattr__(self,name):return getattr(self.file,name)
        def close(self):
            failures.append(1);self.file.close();raise OSError(errno.EIO,'checker ambiguous stream close')
    def opened(*args,**kwargs):
        result=original(*args,**kwargs);files.append(result)
        return Broken(result) if len(files)==5 else result  # checker stdout.
    monkeypatch.setattr(module.tempfile,'TemporaryFile',opened)
    with pytest.raises(memory.WorkerUnhealthyError) as caught:h.run_checker()
    owner=caught.value.native_case_owner
    try:
        assert failures==[1] and all(file.closed for file in files)
        assert owner._unsafe and owner.checker_context in owner.checker_files._contexts
        assert not h.arenas[-1].actor_cleanup_confirmed
        assert h.events.count(('arena-close',True))==1  # Participant only.
        assert owner.checker_files.case_dir.exists()
    finally:_test_recover_checker(owner)


def test_checker_cpu_exit_override_preserves_owner_and_context(checker_harness):
    h=checker_harness
    class CPUs:
        @contextmanager
        def lease(self,**kwargs):
            h.events.append('cpu+')
            try:yield (100,None)
            finally:
                h.events.append('cpu-')
                if h.state.get('last_checker'):raise TaskFSCapacityError('synthetic CPU-exit capacity')
    h.value.cpu_pool=CPUs()
    with pytest.raises(memory.WorkerUnhealthyError) as caught:h.run_checker()
    owner=caught.value.native_case_owner
    try:
        assert owner._unsafe and owner.checker_invocation.cleanup_unknown
        assert owner.checker_context in owner.checker_files._contexts
        assert owner.capture._spool.directory.exists()
    finally:_test_recover_checker(owner)


@pytest.mark.parametrize('phase',['actual','stage','init','after-cpu'])
def test_checker_cancel_boundaries_keep_original_exception_after_confirmed_cleanup(checker_harness,monkeypatch,phase):
    from app.checker_file_staging import CheckerCaseStaging,CheckerStageContext
    h=checker_harness
    if phase=='actual':
        original=CheckerCaseStaging.write_snapshot
        def copy(owner,name,source):
            if name=='actual':h.state['cancel']=True
            return original(owner,name,source)
        monkeypatch.setattr(CheckerCaseStaging,'write_snapshot',copy)
    elif phase=='stage':
        original=CheckerStageContext.apply_after_stage
        def apply(context,*args,**kwargs):
            h.state['cancel']=True
            return original(context,*args,**kwargs)
        monkeypatch.setattr(CheckerStageContext,'apply_after_stage',apply)
    elif phase=='init':h.state['checker_init_cancel']=True
    else:
        original=h.value._execute_checker
        def execute(*args,**kwargs):
            original(*args,**kwargs)
            raise CancelledError('synthetic cancel after CPU return')
        h.value._execute_checker=execute
    with pytest.raises(CancelledError):h.run_checker()
    assert h.owners[-1]._closed and h.owners[-1].checker_context is None
    assert h.owners[-1].checker_files.cleanup_confirmed
    assert h.events.count('cpu+')==h.events.count('cpu-')
    assert_clean(h)


def test_checker_actual_partial_capacity_is_deferred_without_checker_actor(checker_harness,monkeypatch):
    h=checker_harness;original=os.pwrite;writes=[]
    def write(fd,body,offset):
        path=os.readlink('/proc/self/fd/'+str(fd))
        if path==str(h.job/'checker'/'checker-cases'/'001'/'actual.txt'):
            writes.append(1)
            if len(writes)>1:raise OSError(errno.ENOSPC,'synthetic checker actual copy capacity')
            return original(fd,body[:2],offset)
        return original(fd,body,offset)
    monkeypatch.setattr(os,'pwrite',write)
    with pytest.raises(TaskFSCapacityError):h.run_checker()
    assert len(h.calls)==1 and len(writes)==2 and 'checker-run' not in h.events
    assert h.owners[-1]._closed and h.owners[-1].checker_files.cleanup_confirmed
    assert_clean(h)


def test_checker_pooled_reset_exception_retains_host_context(checker_harness):
    h=checker_harness;make=module.TaskFilesystem.create
    class Lease:
        def __enter__(self):
            self.arena=make(h.root/'.taskfs',extra_reserved_bytes=1024**3)
            return self.arena
        def __exit__(self,*failure):
            assert self.arena.actor_cleanup_confirmed
            if (self.arena.work/'checker-cases').exists():
                raise TaskFSCapacityError('synthetic pooled checker reset capacity')
    h.value._native_taskfs_pool=SimpleNamespace(lease=Lease)
    with pytest.raises(memory.WorkerUnhealthyError) as caught:h.run_checker()
    owner=caught.value.native_case_owner
    try:
        assert owner._unsafe and owner.checker_invocation.cleanup_unknown
        assert owner.checker_context in owner.checker_files._contexts
        assert owner.capture._spool.directory.exists()
    finally:_test_recover_checker(owner)
