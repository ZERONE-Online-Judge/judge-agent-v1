"""Admission and Docker-create races without a daemon or child process."""
import copy
import fcntl
import hashlib
import json
from pathlib import Path
from threading import Event
from concurrent.futures import ThreadPoolExecutor, CancelledError
from types import SimpleNamespace
import pytest
from app import editor_executor as module, taskfs
from app.editor_executor import EditorExecutor, UnreapedEditorSandbox
from app.editor_protocol import config, MAX_WIRE_BYTES
from app.judge_catalog import bundle_profile
from app.workspace_registry import WorkspaceRegistry

GiB=1024**3
MiB=1024**2

def disk_index(output_bytes=1024,compile_language=None,count=4):
 return {'items':[{'payload':{'config':dict(output_bytes=output_bytes,compile_language=compile_language)}}for _ in range(count)]}

@pytest.mark.parametrize('free,claimed,wanted',[(9.5,0,1),(16.5,0,2),(23,0,2),(23.5,0,3),(30,0,3),(30.5,0,4),(100,0,4),(30,3,3),(23.5,7,2)])
def test_disk_wave_preserves_recovery_and_existing_opaque_reservations(monkeypatch,tmp_path,free,claimed,wanted):
 monkeypatch.setattr(module,'settings',SimpleNamespace(work_root=tmp_path))
 monkeypatch.setattr(taskfs,'_extra_reservations',lambda root:int(claimed*GiB))
 monkeypatch.setattr(module.os,'fstatvfs',lambda fd:SimpleNamespace(f_bavail=int(free*GiB),f_frsize=1))
 assert EditorExecutor._tool_batch_workers(lambda:False,disk_index())==wanted

def test_disk_admission_uses_smaller_end_snapshot_and_never_forces_one(monkeypatch,tmp_path):
 monkeypatch.setattr(module,'settings',SimpleNamespace(work_root=tmp_path))
 monkeypatch.setattr(taskfs,'_extra_reservations',lambda root:0)
 values=iter([31*GiB,int(23.5*GiB)]);monkeypatch.setattr(module.os,'fstatvfs',lambda fd:SimpleNamespace(f_bavail=next(values),f_frsize=1))
 assert EditorExecutor._tool_batch_workers(lambda:False,disk_index())==3
 monkeypatch.setattr(module.os,'fstatvfs',lambda fd:SimpleNamespace(f_bavail=9*GiB-1,f_frsize=1))
 with pytest.raises(taskfs.TaskFSCapacityError):EditorExecutor._tool_batch_workers(lambda:False,disk_index())

def test_completed_result_spool_cannot_break_the_next_child_admission(monkeypatch,tmp_path):
 monkeypatch.setattr(module,'settings',SimpleNamespace(work_root=tmp_path))
 monkeypatch.setattr(taskfs,'_extra_reservations',lambda root:0)
 free=23*GiB;monkeypatch.setattr(module.os,'fstatvfs',lambda fd:SimpleNamespace(f_bavail=free,f_frsize=1))
 workers=EditorExecutor._tool_batch_workers(lambda:False,disk_index())
 # Canonical create needs its 4GiB backing plus 2GiB recovery and 3GiB
 # per live/new child. Completed output remains after its backing is freed.
 def next_child_margin(active):
  available=free-active*4*GiB+4*GiB-1024
  needed=4*GiB+2*GiB+active*3*GiB
  return available-needed
 assert next_child_margin(3)==-1024
 assert workers==2 and next_child_margin(workers)>0

@pytest.mark.parametrize('free,output,language,count,wanted',[
 (23.5,1024,None,4,3),(23.5,64*MiB,None,4,2),
 (9.15,1024,'cpp17',1,1),(9.15,1024,'csharp',1,0),
 (30.5,64*MiB,None,4,3),(30.75,96*MiB,None,4,4),
])
def test_result_retention_covers_output_compiler_artifact_and_wire_cap(monkeypatch,tmp_path,free,output,language,count,wanted):
 monkeypatch.setattr(module,'settings',SimpleNamespace(work_root=tmp_path))
 monkeypatch.setattr(taskfs,'_extra_reservations',lambda root:0)
 monkeypatch.setattr(module.os,'fstatvfs',lambda fd:SimpleNamespace(f_bavail=int(free*GiB),f_frsize=1))
 if wanted:
  assert EditorExecutor._tool_batch_workers(lambda:False,disk_index(output,language,count))==wanted
 else:
  with pytest.raises(taskfs.TaskFSCapacityError):EditorExecutor._tool_batch_workers(lambda:False,disk_index(output,language,count))
 assert MAX_WIRE_BYTES==768*MiB

def test_allocation_lock_wait_can_be_cancelled_without_snapshot(monkeypatch,tmp_path):
 monkeypatch.setattr(module,'settings',SimpleNamespace(work_root=tmp_path))
 monkeypatch.setattr(taskfs,'_extra_reservations',lambda root:pytest.fail('read outside allocation lock'))
 registry=WorkspaceRegistry(tmp_path/'.taskfs');cancel=Event();entered=Event()
 with registry._open_lock('allocation.lock')as lock,ThreadPoolExecutor(1)as pool:
  fcntl.flock(lock,fcntl.LOCK_EX)
  def stopped():entered.set();return cancel.is_set()
  result=pool.submit(EditorExecutor._tool_batch_workers,stopped,disk_index());assert entered.wait(1);cancel.set()
  with pytest.raises(CancelledError):result.result(timeout=1)

@pytest.fixture
def runtime(monkeypatch,tmp_path):
 root=tmp_path/'work';root.mkdir();cancel=Event();state=SimpleNamespace(fs=[],create=0,start=0,closed=0,quarantine=[],scenario='ok',args=None)
 monkeypatch.setattr(module,'settings',SimpleNamespace(work_root=root,node_name='test-node'))
 monkeypatch.setattr(module,'quarantine',state.quarantine.append)
 class FS:
  def __init__(self,folder,name,labels,**kw):
   self.folder,self.name=folder,name;self.labels={**labels,'zoj.taskfs.owner':hashlib.sha256(str(folder).encode()).hexdigest()};self.value={'volume':'finite-'+name};self.receipt=folder/'.taskfs-owned.json';self.receipt.write_text('{}');state.fs.append(self)
  def open(self,check):
   check()
   if state.scenario=='cancel_after_open':cancel.set()
  def runtime_mounts(self):return []
  def close(self):state.closed+=1;self.receipt.unlink()
 def create(args,**kw):
  assert args[:2]==['docker','create'] and '--network=none'in args and '--read-only'in args and '--cpus=1'in args
  assert '--cpuset-cpus=2'in args
  state.create+=1;state.args=args
  record=json.loads((state.fs[-1].folder/module.EDITOR_CREATE_RECORD).read_bytes());assert record['state']=='pending'and record['cid']is None
  if state.scenario=='unknown':raise module.subprocess.TimeoutExpired(args,30)
  if state.scenario=='cancel_after_create':cancel.set()
  return SimpleNamespace(returncode=0,stdout='c'*64+'\n',stderr='')
 def inspect(kind,cid):
  assert kind=='container'and cid=='c'*64
  if state.scenario=='bad_ack':return None
  fs=state.fs[-1];memory=int(next(x for x in state.args if x.startswith('--memory=')).removeprefix('--memory=').removesuffix('m'))*1024**2
  return dict(Id=cid,Name='/'+fs.name,Image='sha256:'+'a'*64,Config={'Labels':fs.labels},State=dict(Status='created',Pid=0,Running=False),HostConfig=dict(NetworkMode='none',ReadonlyRootfs=True,Privileged=False,NanoCpus=10**9,Memory=memory,MemorySwap=memory,PidsLimit=128,CpusetCpus='2'),Mounts=[dict(Type='volume',Name=fs.value['volume']if d!='/control'else'control',Destination=d,RW=True)for d in('/work','/streams','/control')])
 class Process:
  def __init__(self,args,**kw):
   assert args==['docker','start','-a','-i','c'*64]
   record=json.loads((state.fs[-1].folder/module.EDITOR_CREATE_RECORD).read_bytes());assert record['state']=='confirmed'and record['cid']=='c'*64
   state.start+=1;kw['stdout'].write(json.dumps(dict(status='ok',exit_code=0,cpu_ms=1,wall_ms=2,memory_kb=3,stderr='',output_base64='',artifacts={})).encode());kw['stdout'].flush()
  def poll(self):return 0
  def wait(self,**kw):return 0
 monkeypatch.setattr(module,'DockerTaskFilesystem',FS);monkeypatch.setattr(module,'taskfs_inspect',inspect);monkeypatch.setattr(module.subprocess,'run',create);monkeypatch.setattr(module.subprocess,'Popen',Process)
 runner=EditorExecutor.__new__(EditorExecutor);runner.images={'runtime':'sha256:'+'a'*64}
 payload=dict(**bundle_profile(),runtime='runtime',config=config(dict(command=['./program'],cpu_ms=1000,memory_mb=128,wall_seconds=5,output_bytes=1024,output_file='stdout',compile_language=None,export_files=[])),files={})
 return runner,payload,cancel,state,root

def test_only_confirmed_CID_can_start_and_normal_cleanup_removes_checkpoint(runtime):
 r,p,c,s,root=runtime;assert r._run_payload(p,c.is_set,2)['status']=='ok'
 assert(s.create,s.start,s.closed)==(1,1,1)and not s.quarantine
 assert not list(root.glob('editor-task-*'))and not list((root/'.workspace-registry').glob('*.json'))

@pytest.mark.parametrize('scenario,creates',[('cancel_after_open',0),('cancel_after_create',1)])
def test_known_cancel_never_starts_and_finishes_filesystem_cleanup(runtime,scenario,creates):
 r,p,c,s,root=runtime;s.scenario=scenario
 with pytest.raises(RuntimeError):r._run_payload(p,c.is_set,2)
 assert(s.create,s.start,s.closed)==(creates,0,1)and not s.quarantine
 assert not list(root.glob('editor-task-*'))

@pytest.mark.parametrize('scenario',['unknown','bad_ack'])
def test_unknown_create_retains_receipt_and_durable_restart_barrier(runtime,scenario):
 r,p,c,s,root=runtime;s.scenario=scenario
 with pytest.raises(UnreapedEditorSandbox):r._run_payload(p,c.is_set,2)
 assert(s.create,s.start,s.closed)==(1,0,0)and s.quarantine
 folder=s.fs[0].folder;assert s.fs[0].receipt.exists()and json.loads((folder/module.EDITOR_CREATE_RECORD).read_bytes())['state']=='pending'
 assert len(list((root/'.workspace-registry').glob('*.json')))==1
 # Absence now cannot complete an unanswered daemon request. Restart must
 # refuse SDK/arena cleanup before any Docker inventory or mutation.
 with pytest.raises(RuntimeError,match='unresolved'):module._guard_editor_creates(root)
 module.subprocess.run=lambda *a,**kw:pytest.fail('restart crossed unresolved create barrier')
 with pytest.raises(UnreapedEditorSandbox):module.cleanup_editor_containers('test-node')

def test_confirmed_private_checkpoint_is_valid_but_identity_mutation_is_not(runtime):
 r,p,c,s,root=runtime;s.scenario='unknown'
 with pytest.raises(UnreapedEditorSandbox):r._run_payload(p,c.is_set,2)
 folder=s.fs[0].folder;path=folder/module.EDITOR_CREATE_RECORD;pending=json.loads(path.read_bytes())
 confirmed={**pending,'state':'confirmed','cid':'c'*64}
 module._write_editor_create(folder,confirmed,replace=True);module._guard_editor_creates(root)
 for key,value in [('version',True),('name','foreign'),('image','mutable:latest'),('cid',True),('labels',{'zoj.editor.node':'foreign'})]:
  module._write_editor_create(folder,{**confirmed,key:value},replace=True)
  with pytest.raises(RuntimeError):module._guard_editor_creates(root)
 module._write_editor_create(folder,confirmed,replace=True)
 import os
 os.link(path,path.with_name('foreign-alias'))
 with pytest.raises(RuntimeError,match='unsafe'):module._guard_editor_creates(root)
