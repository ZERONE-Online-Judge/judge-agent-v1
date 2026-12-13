"""Tool batches keep one assignment, bounded memory and isolated single CPUs."""
import base64
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import contextmanager
from io import BytesIO
import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
from threading import Barrier, Event, Lock
import time
from types import SimpleNamespace
from uuid import uuid4
import zipfile
import pytest
from app import editor_protocol as protocol, editor_executor
from app.editor_executor import EditorExecutor, UnreapedEditorSandbox
from app.memory_pool import _active_reservation, ResourceCapacityError
from app.judge_catalog import bundle_profile, runtime_profile_id


def child(n, **config):
    limits = dict(command=['program', str(n)], cpu_ms=1000, memory_mb=128,
        output_bytes=1024, wall_seconds=5, output_file='stdout', compile_language=None, export_files=[])
    limits.update(config)
    if limits['compile_language'] is not None:
        limits['language_profile_id'] = runtime_profile_id(limits['compile_language'])
    return {**bundle_profile(), 'format':protocol.FORMAT,'operation_id':'%032x'%n,'job_kind':'verify',
        'runtime':'runtime','config':limits,'files':{'.input':{'base64':'','executable':False},
        'program':{'base64':base64.b64encode(b'fixed tool input').decode(),'executable':True}}}


def batch(count=4, **config):
    return {**bundle_profile(),'format':protocol.BATCH_FORMAT,'operation_id':'f'*32,
        'job_kind':'verify','runtime':'runtime','items':[{'tool_kind':'compile'if config.get('compile_language')else'generator','payload':child(n+1,**config)}for n in range(count)]}


def result(n=0):
    return dict(status='ok',exit_code=0,cpu_ms=n,wall_ms=n,memory_kb=1,stderr='',output_base64='',artifacts={})


@pytest.fixture(autouse=True)
def no_process(monkeypatch):
    def forbidden(*args,**kwargs):pytest.fail('Actual Docker/process launch forbidden')
    monkeypatch.setattr(editor_executor.subprocess,'run',forbidden)
    monkeypatch.setattr(editor_executor.subprocess,'Popen',forbidden)


def setup(monkeypatch,tmp_path,value):
    wire=protocol.pack_batch(value)
    monkeypatch.setattr(editor_executor,'settings',SimpleNamespace(work_root=tmp_path,internal_api_base_url='http://private/api',object_read_timeout_seconds=2,memory_budget_mb=10816,total_slots=1))
    monkeypatch.setattr(editor_executor,'resolve_object_url',lambda *_:'synthetic-private-artifact')
    monkeypatch.setattr(editor_executor,'urlopen',lambda *a,**kw:BytesIO(wire))
    monkeypatch.setattr(editor_executor,'physical_budget_mib',lambda *_:10816)
    # Resource-specific tests control the disk snapshot separately. These
    # CPU/memory tests model a filesystem that can fit four finite arenas.
    monkeypatch.setattr(EditorExecutor,'_tool_batch_workers',staticmethod(lambda *_:4))
    monkeypatch.setattr(editor_executor.os,'sched_getaffinity',lambda _:{0,1,2,3})
    locks=tmp_path/'cpus';locks.mkdir()
    pool=SimpleNamespace(cpus=[1,2,3],base=100,lock_root=locks)
    monkeypatch.setattr(editor_executor,'production_pool',lambda *_:pool)
    instance=EditorExecutor.__new__(EditorExecutor);instance.capabilities=[protocol.PROTOCOL,protocol.BATCH_PROTOCOL];instance.images={'runtime':'fixed-runtime','renderer':'fixed-renderer'}
    job={**bundle_profile(),'task_type':protocol.BATCH_PROTOCOL,'runtime':'runtime','input_url':'synthetic',
        'input_sha256':hashlib.sha256(wire).hexdigest(),'submission':{'submission_id':value['operation_id']}}
    return instance,job


def rewrite(value,change):
    original=protocol.pack_batch(value)
    with zipfile.ZipFile(BytesIO(original))as source:
        manifest=json.loads(source.read('manifest.json'));change(manifest)
        target=BytesIO()
        with zipfile.ZipFile(target,'w',zipfile.ZIP_DEFLATED)as dest:
            for entry in source.infolist():dest.writestr(entry, json.dumps(manifest).encode()if entry.filename=='manifest.json'else source.read(entry.filename))
    return target.getvalue()


def test_round_trip_dedup_and_stream_split_preserve_each_v1_child():
    value=batch();wire=protocol.pack_batch(value)
    with zipfile.ZipFile(BytesIO(wire))as archive:assert len(archive.namelist())==3
    index=protocol.batch_index(BytesIO(wire));assert len(index['items'])==4
    for entry,expected in zip(index['items'],value['items']):
        with tempfile.TemporaryFile()as target:
            protocol.extract_batch_item(BytesIO(wire),entry,target)
            assert protocol.unpack(target.read())==expected['payload']


@pytest.mark.parametrize('fault',['count','duplicate','foreign_profile','role','compile_role','interactive','path','extra','missing_input','unknown_reference'])
def test_manifest_mutations_fail_before_materialization(fault):
    def mutate(v):
        c=v['items'][0]['payload']
        if fault=='count':v['items']*=2
        elif fault=='duplicate':v['items'][1]['payload']['operation_id']=c['operation_id']
        elif fault=='foreign_profile':c['runtime_profile_id']='other-profile'
        elif fault=='role':v['items'][0]['tool_kind']='grading'
        elif fault=='compile_role':v['items'][0]['tool_kind']='compile'
        elif fault=='interactive':c['config'].update(interactive=True,interactor_command=['other'])
        elif fault=='path':c['files']['../escape']=c['files'].pop('program')
        elif fault=='extra':c['config']['cpuset']='0-3'
        elif fault=='missing_input':c['files'].pop('.input')
        else:c['files']['program']['sha256']='0'*64
    with pytest.raises((ValueError,KeyError)):protocol.batch_index(BytesIO(rewrite(batch(),mutate)))


def test_global_output_budget_bounds_retained_response_and_exact_identity():
    with pytest.raises(ValueError,match='result budget'):protocol.pack_batch(batch(4,output_bytes=128*1024**2))
    v=batch(2);r=dict(format=protocol.BATCH_RESULT_FORMAT,operation_id=v['operation_id'],items=[dict(operation_id=e['payload']['operation_id'],tool_kind=e['tool_kind'],result=result())for e in v['items']])
    assert protocol.validate_batch_result(r,v)==r
    r['items'].reverse()
    with pytest.raises(ValueError,match='identity'):protocol.validate_batch_result(r,v)


def test_blob_tampering_and_unknown_archive_member_are_not_hidden():
    raw=protocol.pack_batch(batch(1))
    with zipfile.ZipFile(BytesIO(raw))as source:
        target=BytesIO()
        with zipfile.ZipFile(target,'w')as out:
            for entry in source.infolist():out.writestr(entry,b'corrupt'if entry.filename.startswith('blobs/')and source.read(entry.filename)else source.read(entry.filename))
    wire=target.getvalue();index=protocol.batch_index(BytesIO(wire))
    with tempfile.TemporaryFile()as child_zip,pytest.raises(ValueError,match='integrity'):protocol.extract_batch_item(BytesIO(wire),index['items'][0],child_zip)
    target=BytesIO(raw)
    with zipfile.ZipFile(target,'a')as out:out.writestr('unrelated',b'x')
    with pytest.raises(ValueError):protocol.batch_index(BytesIO(target.getvalue()))


@pytest.mark.parametrize('allowed', [{0,1,2,3}, {0,2,4,6}])
def test_four_children_overlap_on_distinct_cpus_and_decode_only_after_memory(monkeypatch,tmp_path,allowed):
    instance,job=setup(monkeypatch,tmp_path,batch());barrier=Barrier(4);observed=[];guard=Lock();original=editor_executor.unpack
    monkeypatch.setattr(editor_executor.os,'sched_getaffinity',lambda _:allowed)
    pool=SimpleNamespace(cpus=sorted(allowed)[1:],base=100,lock_root=tmp_path/'cpus')
    monkeypatch.setattr(editor_executor,'production_pool',lambda *_:pool)
    def decode(raw):
        assert _active_reservation.get()is not None
        return original(raw)
    monkeypatch.setattr(editor_executor,'unpack',decode)
    def run(payload,cancelled,cpu):
        assert _active_reservation.get()is not None
        with guard:observed.append(cpu)
        barrier.wait(timeout=2)
        return result(int(payload['config']['command'][1]))
    monkeypatch.setattr(instance,'_run_payload',run)
    baseline=len(list(Path('/proc/self/fd').iterdir()));out=instance.execute(job)
    assert set(observed)==allowed and len(observed)==4
    assert [x['result']['cpu_ms']for x in out['items']]==[1,2,3,4]
    assert len(list(Path('/proc/self/fd').iterdir()))==baseline


def test_existing_weighted_budget_admits_three_compiles_not_four(monkeypatch,tmp_path):
    instance,job=setup(monkeypatch,tmp_path,batch(4,compile_language='cpp17',memory_mb=2048,output_bytes=64*1024**2))
    guard=Lock();active=0;peak=0;ran=[]
    def run(payload,cancelled,cpu):
        nonlocal active,peak
        with guard:active+=1;peak=max(peak,active);ran.append(cpu)
        time.sleep(.08)
        with guard:active-=1
        return result()
    monkeypatch.setattr(instance,'_run_payload',run)
    assert len(instance.execute(job)['items'])==4
    assert peak==3 and active==0 and len(ran)==4


def test_ready_then_cancel_drains_every_child_and_leaves_no_fd_or_lock(monkeypatch,tmp_path):
    instance,job=setup(monkeypatch,tmp_path,batch());ready=Barrier(5);stop=Event();closed=[];guard=Lock()
    def run(payload,cancelled,cpu):
        try:
            ready.wait(timeout=2)
            while not cancelled():time.sleep(.002)
            raise CancelledError('cancelled after ready')
        finally:
            with guard:closed.append(cpu)
    monkeypatch.setattr(instance,'_run_payload',run)
    baseline=len(list(Path('/proc/self/fd').iterdir()))
    with ThreadPoolExecutor(max_workers=1)as caller:
        future=caller.submit(instance.execute,job,stop.is_set);ready.wait(timeout=2);stop.set()
        with pytest.raises(CancelledError):future.result(timeout=3)
    assert len(closed)==4 and len(list(Path('/proc/self/fd').iterdir()))==baseline
    # The same worker can make a fresh batch after confirmed cleanup.
    monkeypatch.setattr(instance,'_run_payload',lambda *a:result())
    assert len(instance.execute(job)['items'])==4


def test_cleanup_uncertainty_overrides_sibling_cancellation_and_waits_for_drain(monkeypatch,tmp_path):
    instance,job=setup(monkeypatch,tmp_path,batch());ready=Barrier(4);closed=[];guard=Lock()
    def run(payload,cancelled,cpu):
        try:
            ready.wait(timeout=2)
            if int(payload['config']['command'][1])==4:raise UnreapedEditorSandbox('cleanup unknown')
            while not cancelled():time.sleep(.002)
            raise CancelledError('sibling cancelled')
        finally:
            with guard:closed.append(cpu)
    monkeypatch.setattr(instance,'_run_payload',run)
    with pytest.raises(UnreapedEditorSandbox):instance.execute(job)
    assert len(closed)==4


def test_assignment_mismatch_and_pre_cancel_do_not_start_tools(monkeypatch,tmp_path):
    instance,job=setup(monkeypatch,tmp_path,batch());monkeypatch.setattr(instance,'_run_payload',lambda *a:pytest.fail('tool started'))
    bad={**job,'submission':{'submission_id':'0'*32}}
    with pytest.raises(ValueError,match='assignment'):instance.execute(bad)
    with pytest.raises(CancelledError):instance.execute(job,lambda:True)


def test_batch_is_not_admitted_when_agent_has_more_than_one_slot(monkeypatch,tmp_path):
    instance,job=setup(monkeypatch,tmp_path,batch());monkeypatch.setattr(editor_executor.settings,'total_slots',2)
    with pytest.raises(RuntimeError,match='unavailable'):instance.execute(job)


def test_batch_dispatch_never_calls_judge_executor():
    from app.main import judge_one
    from unittest.mock import Mock
    client,judge,tools=Mock(),Mock(),Mock();tools.execute.return_value={'format':protocol.BATCH_RESULT_FORMAT}
    judge_one(client,judge,{'task_type':protocol.BATCH_PROTOCOL,'judge_job_id':'task','lease_token':'lease'},tools)
    judge.judge.assert_not_called();client.report_result.assert_not_called()
    client.report_editor_result.assert_called_once_with('task','lease',result={'format':protocol.BATCH_RESULT_FORMAT})


@pytest.mark.parametrize('uncertain',[False,True])
def test_batch_reuses_separate_canonical_workspace_lifetimes(monkeypatch,tmp_path,uncertain):
    instance,job=setup(monkeypatch,tmp_path,batch());barrier=Barrier(4);guard=Lock();owners=[];closed=[];quarantines=[]
    class TaskFS:
        def __init__(self,folder,name,labels,**kw):
            self.folder,self.name=folder,name;self.labels={**labels,'owned':name};self.receipt=folder/('.taskfs-'+uuid4().hex+'.json')
            self.value={'volume':'finite-'+name}
            with guard:self.number=len(owners);owners.append(self)
        def open(self,check):check();self.receipt.write_text('{}')
        def runtime_mounts(self):return []
        def close(self):
            with guard:closed.append(self.name)
            if uncertain and self.number==0:raise RuntimeError('owner cleanup not confirmed')
            self.receipt.unlink()
    class Process:
        def __init__(self,args,**kw):
            assert args[:4]==['docker','start','-a','-i']and args[4]in created
            barrier.wait(timeout=2)
            kw['stdout'].write(json.dumps(result()).encode());kw['stdout'].flush()
        def poll(self):return 0
        def wait(self,**kw):return 0
    monkeypatch.setattr(editor_executor,'DockerTaskFilesystem',TaskFS)
    created={}
    def create(args,**kw):
        assert args[:2]==['docker','create']and '--network=none'in args and '--read-only'in args and '--cpus=1'in args
        assert any(x.startswith('--cpuset-cpus=')and x[-1]in'0123'for x in args)
        name=args[args.index('--name')+1];cid=hashlib.sha256(name.encode()).hexdigest()
        with guard:created[cid]=(args,next(x for x in owners if x.name==name))
        return SimpleNamespace(returncode=0,stdout=cid,stderr='')
    def inspect(kind,cid):
        args,fs=created[cid];memory=int(next(x for x in args if x.startswith('--memory=')).split('=')[1][:-1])*1024**2
        cpu=next(x for x in args if x.startswith('--cpuset-cpus=')).split('=')[1]
        return dict(Id=cid,Name='/'+fs.name,Image=instance.images['runtime'],Config={'Labels':fs.labels},State=dict(Status='created',Running=False,Pid=0),HostConfig=dict(NetworkMode='none',ReadonlyRootfs=True,Privileged=False,NanoCpus=10**9,Memory=memory,MemorySwap=memory,PidsLimit=128,CpusetCpus=cpu),Mounts=[dict(Type='volume',Name=fs.value['volume']if d!='/control'else'control',Destination=d,RW=True)for d in('/work','/streams','/control')])
    monkeypatch.setattr(editor_executor.subprocess,'run',create)
    monkeypatch.setattr(editor_executor,'taskfs_inspect',inspect)
    monkeypatch.setattr(editor_executor.subprocess,'Popen',Process)
    monkeypatch.setattr(editor_executor,'quarantine',quarantines.append)
    before=len(list(Path('/proc/self/fd').iterdir()))
    if uncertain:
        with pytest.raises(UnreapedEditorSandbox):instance.execute(job)
        assert len(quarantines)==1 and owners[0].receipt.exists()and owners[0].folder.exists()
        assert len(list((tmp_path/'.workspace-registry').glob('*.json')))==1
    else:
        assert len(instance.execute(job)['items'])==4
        assert not list(tmp_path.glob('editor-task-*'))
        assert not list((tmp_path/'.workspace-registry').glob('*.json'))
    assert len(owners)==len(closed)==4 and len({x.name for x in owners})==len({x.folder for x in owners})==4
    assert len(list(Path('/proc/self/fd').iterdir()))==before

@pytest.mark.parametrize('cancelled',[False,True])
def test_disk_three_worker_wave_queues_fourth_preserves_order_and_drains_cancel(monkeypatch,tmp_path,cancelled):
    instance,job=setup(monkeypatch,tmp_path,batch());monkeypatch.setattr(instance,'_tool_batch_workers',lambda *_:3)
    ready=Event();release=Event();cancel=Event();guard=Lock();state=dict(started=[],active=0,peak=0)
    def run(payload,*_):
        n=int(payload['config']['command'][-1])
        with guard:
            state['started'].append(n);state['active']+=1;state['peak']=max(state['peak'],state['active'])
            if len(state['started'])==3:ready.set()
        try:
            assert release.wait(2)
            return result(n)
        finally:
            with guard:state['active']-=1
    monkeypatch.setattr(instance,'_run_payload',run);before=len(list(Path('/proc/self/fd').iterdir()))
    with ThreadPoolExecutor(1)as parent:
        future=parent.submit(instance.execute,job,cancel.is_set);assert ready.wait(2)
        with guard:assert len(state['started'])==state['peak']==3
        if cancelled:cancel.set()
        release.set()
        if cancelled:
            with pytest.raises(CancelledError):future.result(timeout=3)
            assert len(state['started'])==3
        else:
            out=future.result(timeout=3);assert [x['result']['cpu_ms']for x in out['items']]==[1,2,3,4]
            assert len(state['started'])==4
    assert state['active']==0 and len(list(Path('/proc/self/fd').iterdir()))==before


def test_failed_decoders_do_not_retain_uploaded_buffers_after_memory_release(monkeypatch,tmp_path):
    instance,job=setup(monkeypatch,tmp_path,batch(1));captured=[]
    def run(payload,*args):captured.append(payload);raise RuntimeError('tool failure')
    monkeypatch.setattr(instance,'_run_payload',run)
    with pytest.raises(RuntimeError,match='tool failure'):instance.execute(job)
    assert len(captured)==1 and captured[0]['files']=={}
