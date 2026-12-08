from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
import json
import subprocess
import pytest
from app import memory_pool,editor_executor,main
from app.editor_executor import EditorExecutor,UnreapedEditorSandbox
from app.memory_pool import MemoryPool,WorkerUnhealthyError


@pytest.fixture(autouse=True)
def isolated_health(monkeypatch):
    monkeypatch.setattr(memory_pool,'_unhealthy',Event())
    monkeypatch.setattr(memory_pool,'_unhealthy_reason','')


def test_failed_taskfs_cleanup_reaps_cli_and_preserves_receipt(tmp_path,monkeypatch):
    monkeypatch.setattr(editor_executor,'settings',SimpleNamespace(work_root=tmp_path,node_name='owned-stage'))
    state={'wait':0,'kill':0}
    class Proc:
        def poll(self):return 0
        def wait(self,**kwargs):state['wait']+=1;return 0
        def kill(self):state['kill']+=1
    def launch(args,stdin,stdout,stderr):
        stdout.write(json.dumps({'status':'ok','exit_code':0,'cpu_ms':1,'wall_ms':2,'memory_kb':3,
            'stderr':'','output_base64':'','artifacts':{}}).encode());stdout.flush();return Proc()
    monkeypatch.setattr(editor_executor.subprocess,'Popen',launch)
    from app.taskfs_docker import DockerTaskFSError
    class UnconfirmedTaskFS:
        def __init__(self,folder,name,labels,**kwargs):
            self.labels=labels
            state['name']=name;state['labels']=labels;self.value={'volume':'finite'}
            self.receipt=folder/('.taskfs-'+'a'*32+'.json')
            self.receipt.write_text('synthetic durable identity')
        def open(self,check):check()
        def runtime_mounts(self):return []
        def close(self):raise DockerTaskFSError('synthetic actor/volume removal timeout')
    monkeypatch.setattr(editor_executor,'DockerTaskFilesystem',UnconfirmedTaskFS)
    monkeypatch.setattr(editor_executor.subprocess,'run',lambda *_a,**_k:SimpleNamespace(returncode=0,stdout='c'*64,stderr=''))
    monkeypatch.setattr(editor_executor,'taskfs_inspect',lambda *_:dict(Id='c'*64,Name='/'+state['name'],Image='sha256:'+'a'*64,
        Config={'Labels':state['labels']},State=dict(Status='created',Running=False,Pid=0),
        HostConfig=dict(NetworkMode='none',ReadonlyRootfs=True,Privileged=False,NanoCpus=10**9,Memory=385*1024**2,MemorySwap=385*1024**2,PidsLimit=128,CpusetCpus=''),
        Mounts=[dict(Type='volume',Name='control'if d=='/control'else'finite',Destination=d,RW=True)for d in('/work','/streams','/control')]))
    instance=EditorExecutor.__new__(EditorExecutor);instance.images={'runtime':'sha256:'+'a'*64}
    payload={'runtime':'runtime','catalog_id':'fixture','catalog_digest':'fixture','runtime_profile_id':'fixture',
        'files':{},'config':{'memory_mb':128,'output_bytes':1024,'wall_seconds':1,'compile_language':None,
        'export_files':[],'output_file':'stdout'}}
    with pytest.raises(UnreapedEditorSandbox):instance._run_payload(payload,lambda:False)
    assert state['wait']==1
    [work]=list(tmp_path.glob('editor-task-*'))
    assert (work/('.taskfs-'+'a'*32+'.json')).read_text()=='synthetic durable identity'
    assert list((tmp_path/'.workspace-registry').glob('*.json')), 'Unconfirmed workspace marker was lost'
    with pytest.raises(WorkerUnhealthyError):
        with MemoryPool(tmp_path/'memory-leases',256).lease(64):pytest.fail('new memory work after unconfirmed orphan')


def test_absent_container_is_independently_confirmed_after_failed_remove(monkeypatch):
    calls=[]
    def docker(args,**kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=1 if args[1]=='rm' else 0,stdout='')
    monkeypatch.setattr(editor_executor.subprocess,'run',docker)
    editor_executor.remove_owned_editor_container('a'*12)
    assert calls[1][-1]=='id='+'a'*12
    memory_pool.check_healthy()


@pytest.mark.parametrize('error',[OSError('daemon unavailable'),subprocess.TimeoutExpired(['docker','ps'],10)])
def test_startup_unknown_container_inventory_blocks_registration(monkeypatch,error):
    monkeypatch.setattr(editor_executor.subprocess,'run',lambda *_a,**_k:(_ for _ in ()).throw(error))
    with pytest.raises(UnreapedEditorSandbox):editor_executor.cleanup_editor_containers('owned-stage')
    with pytest.raises(WorkerUnhealthyError):memory_pool.check_healthy()


def test_worker_health_is_not_reported_as_a_participant_verdict():
    client=Mock();editor=Mock();editor.execute.side_effect=UnreapedEditorSandbox('owned cleanup unconfirmed')
    with pytest.raises(WorkerUnhealthyError):
        main.judge_one(client,Mock(),{'judge_job_id':'synthetic','lease_token':'lease','task_type':'editor-execute-v1'},editor)
    client.report_result.assert_not_called();client.report_editor_result.assert_not_called()


def test_unhealthy_startup_never_constructs_a_backend_client(monkeypatch):
    monkeypatch.setattr(main.faulthandler,'register',lambda *_a,**_k:None)
    monkeypatch.setattr(main,'cleanup_isolate_boxes',lambda:None)
    monkeypatch.setattr(main,'cleanup_editor_containers',lambda *_:(_ for _ in ()).throw(UnreapedEditorSandbox('unconfirmed')))
    monkeypatch.setattr(main,'BackendClient',lambda:pytest.fail('unhealthy worker attempted registration'))
    with pytest.raises(UnreapedEditorSandbox):main._run_main()
