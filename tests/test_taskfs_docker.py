"""No privileged commands: exercise real receipts and strict Docker lifetimes."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
import pytest
from app import taskfs_docker as client
from app import taskfs
from app.workspace_registry import WorkspaceRegistry


@pytest.fixture
def direct(tmp_path,monkeypatch):
    work=tmp_path/('editor-task-'+uuid4().hex)
    work.mkdir(mode=0o700)
    events=[];objects={}
    class Arena:
        def __init__(self,root,**kw):
            self.root=Path(root);self.token=kw['token'];self.kw=kw;self.uuid=str(uuid4())
        def status(self,**kwargs):
            folder=self.root/('task-'+self.token)
            return {'token':self.token,'stage':'mounted','size_bytes':client.DISK_BYTES,
                'inode_limit':client.DISK_INODES,'extra_reserved_bytes':client.OPAQUE_EXTRA_BYTES,
                'loop_device':'/dev/loop191','loop_rdev':os.makedev(7,191),'filesystem_uuid':self.uuid,
                'folder':str(folder),'mount_root':str(folder/'view'),
                **{name:str(folder/'view'/name) for name in ['work','box','tmp','streams']}}
        def close(self): events.append('arena-close')
    def create(root,**kw):
        assert kw['extra_reserved_bytes']==3*1024**3
        assert kw['size_bytes']==4*1024**3 and kw['inode_limit']==65536
        events.append('arena-create');return Arena(root,**kw)
    monkeypatch.setattr(taskfs.TaskFilesystem,'create',create)
    monkeypatch.setattr(client,'inspect',lambda kind,name:objects.get((kind,name)))
    def docker(*args,**kw):
        events.append(args[:2])
        if args[:2]==('volume','create'):
            name=args[-1];labels={};options={}
            for i,value in enumerate(args):
                if value=='--label':
                    k,v=args[i+1].split('=',1);labels[k]=v
                if value=='--opt':
                    k,v=args[i+1].split('=',1);options[k]=v
            objects['volume',name]={'Name':name,'Driver':'local','Labels':labels,'Options':options}
            return name
        if args[:2]==('volume','rm'):
            del objects['volume',args[-1]];return args[-1]
        if args[:2]==('container','rm'):
            del objects['container',args[-1]];return args[-1]
        if args[:2]==('container','stop'):
            objects['container',args[-1]]['State']['Running']=False;return args[-1]
        raise AssertionError(args)
    monkeypatch.setattr(client,'docker',docker)
    manager=client.DockerTaskFilesystem(work,'zoj-editor-task-'+uuid4().hex,{'zoj.editor.node':'test'},pool_root=tmp_path/'.taskfs')
    return manager,objects,events


def test_receipt_precedes_all_external_mutations_and_has_private_mode(direct):
    manager,objects,events=direct
    assert manager.receipt.exists() and not events
    assert manager.receipt.stat().st_mode&0o777==0o600
    assert json.loads(manager.receipt.read_text())['ready'] is None
    manager.open()
    assert json.loads(manager.receipt.read_text())['ready']['loop_device']=='/dev/loop191'
    manager.close()
    assert not manager.receipt.exists() and objects=={}


def test_disk_and_ram_regions_keep_distinct_fixed_limits(direct):
    manager,_,_=direct;manager.open();args=manager.runtime_mounts()
    assert 'type=volume,src='+manager.value['volume']+',dst=/work,volume-subpath=work,volume-nocopy' in args
    assert 'type=volume,src='+manager.value['volume']+',dst=/streams,volume-subpath=streams,volume-nocopy' in args
    assert '/control' in args
    assert '/tmp:rw,nosuid,nodev,size=128m,nr_inodes=65536,mode=1777' in args
    assert '/dev/shm:rw,nosuid,nodev,noexec,size=64m,nr_inodes=65536,mode=1777' in args
    assert 'ZOJ_TASKFS_BYTES='+str(4*1024**3) in args
    manager.close()


def test_actor_then_volume_then_loop_cleanup_order(direct):
    manager,objects,events=direct;manager.open()
    objects['container',manager.value['actor']]={'Name':'/'+manager.value['actor'],'Config':{'Labels':manager.labels}}
    manager.close()
    assert events.index(('container','rm'))<events.index(('volume','rm'))<events.index('arena-close')


def test_actor_removal_failure_preserves_volume_loop_and_receipt(direct,monkeypatch):
    manager,objects,events=direct;manager.open()
    objects['container',manager.value['actor']]={'Name':'/'+manager.value['actor'],'Config':{'Labels':manager.labels}}
    original=client.docker
    def failed(*args,**kw):
        if args[:2]==('container','rm'):raise client.DockerTaskFSError('synthetic actor still live')
        return original(*args,**kw)
    monkeypatch.setattr(client,'docker',failed)
    with pytest.raises(client.DockerTaskFSError,match='still live'):manager.close()
    assert manager.receipt.exists() and ('volume',manager.value['volume']) in objects
    assert 'arena-close' not in events


def test_volume_reference_failure_never_detaches_loop(direct,monkeypatch):
    manager,_,events=direct;manager.open();original=client.docker
    def failed(*args,**kw):
        if args[:2]==('volume','rm'):raise client.DockerTaskFSError('synthetic active volume')
        return original(*args,**kw)
    monkeypatch.setattr(client,'docker',failed)
    with pytest.raises(client.DockerTaskFSError,match='active volume'):manager.close()
    assert manager.receipt.exists() and 'arena-close' not in events


def test_loop_cleanup_failure_retains_receipt_for_recovery(direct):
    manager,_,_=direct;manager.open()
    def failed():raise taskfs.TaskFSCleanupError('synthetic association remains')
    manager.arena.close=failed
    with pytest.raises(taskfs.TaskFSCleanupError):manager.close()
    assert manager.receipt.exists()


@pytest.mark.parametrize('change',['labels','device','driver','name'])
def test_changed_volume_identity_is_preserved_without_destructive_cleanup(direct,change):
    manager,objects,events=direct;manager.open();volume=objects['volume',manager.value['volume']]
    if change=='labels':volume['Labels']={}
    elif change=='device':volume['Options']['device']='/dev/loop192'
    elif change=='driver':volume['Driver']='foreign'
    else:volume['Name']='another-volume'
    with pytest.raises(client.DockerTaskFSError):manager.close()
    assert manager.receipt.exists() and ('volume','rm') not in events and 'arena-close' not in events


@pytest.mark.parametrize('field,value',[('token','0'*32),('loop_device','/dev/sda'),('loop_rdev',os.makedev(8,0)),
    ('size_bytes',8*1024**3),('inode_limit',999999),('extra_reserved_bytes',0),('filesystem_uuid','bad'),('work','/host')])
def test_ready_identity_or_geometry_mismatch_cannot_reach_actor(direct,field,value):
    manager,_,events=direct
    original=taskfs.TaskFilesystem.create
    def create(*args,**kw):
        arena=original(*args,**kw);status=arena.status()
        status[field]=value;arena.status=lambda **kwargs:status;return arena
    taskfs.TaskFilesystem.create=create
    try:
        with pytest.raises(client.DockerTaskFSError):manager.open()
        assert ('volume','create') not in events
        if field in {'size_bytes','inode_limit','extra_reserved_bytes'}:
            with pytest.raises(client.DockerTaskFSError):manager.close()
            assert manager.receipt.exists()
        else:
            manager.close()
    finally:taskfs.TaskFilesystem.create=original


def test_receipt_path_and_private_owner_are_checked_before_recovery(direct):
    manager,_,_=direct;manager.open()
    recovered=client.DockerTaskFilesystem.from_receipt(manager.receipt)
    assert recovered.token==manager.token
    value=json.loads(manager.receipt.read_text());value['volume']='foreign-volume'
    manager.receipt.write_text(json.dumps(value))
    with pytest.raises(client.DockerTaskFSError):client.DockerTaskFilesystem.from_receipt(manager.receipt)


def test_receipt_symlink_is_never_followed(direct,tmp_path):
    manager,_,_=direct
    target=tmp_path/'private';target.write_text(manager.receipt.read_text())
    manager.receipt.unlink();manager.receipt.symlink_to(target)
    with pytest.raises(client.DockerTaskFSError):client.DockerTaskFilesystem.from_receipt(manager.receipt)


def test_active_registry_owner_and_unmarked_legacy_are_not_recovered(tmp_path,monkeypatch):
    root=tmp_path/'pool';registry=WorkspaceRegistry(root);calls=[]
    monkeypatch.setattr(client,'recover_workspace',lambda path:calls.append(path))
    active=root/('editor-task-'+uuid4().hex)
    with registry.lease(active,'editor'):
        active.mkdir();client.recover_registered_workspaces(root)
        assert calls==[]
    legacy=root/('editor-task-'+uuid4().hex);legacy.mkdir()
    client.recover_registered_workspaces(root)
    assert calls==[active] and legacy.exists()


def test_helper_pool_is_shared_across_invocations_not_workspaces(tmp_path):
    a,b=tmp_path/'editor-a',tmp_path/'editor-b';a.mkdir();b.mkdir()
    image='sha256:'+'a'*64
    one=client.DockerTaskFilesystem(a,'editor-run-a',{},helper_image=image)
    two=client.DockerTaskFilesystem(b,'editor-run-b',{},helper_image=image)
    assert one.value['pool_volume']==two.value['pool_volume']
    assert one.value['helper']!=two.value['helper'] and one.value['volume']!=two.value['volume']


def test_helper_cli_geometry_and_reservation_are_server_fixed(tmp_path):
    manager=client.DockerTaskFilesystem(tmp_path,'editor-run-a',{},helper_image='sha256:'+'a'*64)
    for action in ['serve','status','close']:
        args=manager._helper_args(action)
        assert args[args.index('--root')+1]=='/state/.taskfs'
        assert args[args.index('--extra-reserved-bytes')+1]==str(3*1024**3)
        assert args[args.index('--bytes')+1]==str(4*1024**3)


@pytest.fixture
def helper(direct,monkeypatch,tmp_path):
    _,objects,events=direct
    workspace=tmp_path/'editor-local';workspace.mkdir()
    manager=client.DockerTaskFilesystem(workspace,'editor-run-'+uuid4().hex,
        {'zoj.editor.api.workspace':'synthetic'},helper_image='sha256:'+'b'*64)
    original=client.docker
    objects['image',manager.value['helper_image']]={'Id':manager.value['helper_image'],'Config':{'Labels':{'zoj.taskfs.protocol':'v1',**{'zoj.taskfs.source.'+k.removesuffix('.py'):v for k,v in manager.value['helper_sources'].items()}}}}
    folder=Path('/state/.taskfs')/('task-'+manager.token)
    ready={'ready':True,'token':manager.token,'stage':'mounted','size_bytes':client.DISK_BYTES,
        'inode_limit':client.DISK_INODES,'extra_reserved_bytes':client.OPAQUE_EXTRA_BYTES,
        'loop_device':'/dev/loop191','loop_rdev':os.makedev(7,191),'filesystem_uuid':str(uuid4()),
        'folder':str(folder),'mount_root':str(folder/'view'),
        **{name:str(folder/'view'/name) for name in ['work','box','tmp','streams']}}
    def docker(*args,**kw):
        if args[0]=='run':
            events.append(args)
            assert '/var/run/docker.sock' not in ' '.join(args)
            name=args[args.index('--name')+1]
            objects['container',name]={'Name':'/'+name,'Image':manager.value['helper_image'],
                'Config':{'Labels':manager.labels},'State':{'Running':True,'ExitCode':0}}
            if 'close' in args:
                objects['container',name]['State']['Running']=False
                return json.dumps({'closed':True,'token':manager.token})
            return 'a'*64
        if args[0]=='logs':return json.dumps(ready)
        if args[0]=='exec':
            events.append(args)
            assert args[args.index('app.taskfs')+1]=='close'
            objects['container',manager.value['helper']]['State']['Running']=False
            return json.dumps({'closed':True,'token':manager.token})
        return original(*args,**kw)
    monkeypatch.setattr(client,'docker',docker)
    return manager,objects,events,ready


def test_helper_is_owned_immutable_networkless_and_has_no_docker_socket(helper):
    manager,objects,events,_=helper;manager.open()
    launches=[event for event in events if isinstance(event,tuple) and event[0]=='run']
    assert len(launches)==1
    launch=launches[0]
    assert '--init' in launch and '--privileged' in launch and '--network=none' in launch and '--read-only' in launch
    assert manager.value['helper_image'] in launch
    assert 'type=volume,src='+manager.value['pool_volume']+',dst=/state,volume-nocopy' in launch
    assert '--extra-reserved-bytes' in launch
    manager.close()
    assert not manager.receipt.exists() and ('container',manager.value['helper']) not in objects
    # Persistent pool remains shared; invocation work volume does not.
    assert ('volume',manager.value['pool_volume']) in objects
    assert ('volume',manager.value['volume']) not in objects
    assert events.index(('volume','rm'))<next(i for i,e in enumerate(events) if isinstance(e,tuple) and e[0]=='exec')


def test_stopped_helper_is_closed_in_recovery_namespace_without_reallocating(helper):
    manager,objects,events,_=helper;manager.open()
    objects['container',manager.value['helper']]['State']['Running']=False
    manager.close()
    launches=[event for event in events if isinstance(event,tuple) and event[0]=='run']
    assert len(launches)==2
    assert launches[1][launches[1].index('app.taskfs')+1]=='close'
    assert 'serve' not in launches[1] and not manager.receipt.exists()


def test_close_after_crash_receipt_revalidates_shared_pool_before_new_mount(helper):
    manager,objects,events,_=helper;manager.open()
    objects['container',manager.value['helper']]['State']['Running']=False
    objects['volume',manager.value['pool_volume']]['Options']={'device':'/dev/sda'}
    with pytest.raises(client.DockerTaskFSError,match='persistent pool'):manager.close()
    launches=[event for event in events if isinstance(event,tuple) and event[0]=='run']
    assert len(launches)==1 and manager.receipt.exists()


def test_capacity_admission_is_typed_and_not_a_user_execution_result(helper):
    manager,_,_,ready=helper
    ready.clear();ready.update(ready=False,error='capacity')
    with pytest.raises(taskfs.TaskFSCapacityError):manager.open()
    assert manager.value['ready'] is None
    manager.close()
    assert not manager.receipt.exists()


def test_unsafe_helper_image_or_helper_identity_never_becomes_user_runtime(helper):
    manager,objects,_,_=helper;manager.open()
    objects['container',manager.value['helper']]['Image']='sha256:'+'c'*64
    with pytest.raises(client.DockerTaskFSError,match='image changed'):manager.close()
    assert manager.receipt.exists()


def test_helper_source_and_mapping_changes_change_execution_identity(tmp_path,monkeypatch):
    actual=client.policy_fingerprint()
    assert len(actual)==64
    original=client.DISK_INODES
    monkeypatch.setattr(client,'DISK_INODES',original-1)
    assert client.policy_fingerprint()!=actual


def test_missing_work_volume_is_rejected_before_docker_can_autocreate_it(direct):
    manager,objects,events=direct;manager.open()
    del objects['volume',manager.value['volume']]
    before=list(events)
    with pytest.raises(client.DockerTaskFSError,match='disappeared'):manager.runtime_mounts()
    assert events==before
    manager.close()


def test_old_helper_tag_cannot_silently_create_a_new_task_filesystem(helper):
    manager,objects,events,_=helper
    objects['image',manager.value['helper_image']]['Config']['Labels']['zoj.taskfs.source.taskfs']='0'*64
    with pytest.raises(client.DockerTaskFSError,match='canonical source mismatch'):manager.open()
    assert not any(isinstance(e,tuple) and e[0]=='run' for e in events)
    manager.close()


def test_cancelled_setup_stops_helper_namespace_before_exact_recovery(helper):
    manager,objects,events,_=helper
    # Reproduce a client cancelled after helper launch, before ready is read.
    original=client.docker
    def cancel(*args,**kw):
        if args[0]=='logs':raise RuntimeError('synthetic cancellation during create')
        return original(*args,**kw)
    client.docker=cancel
    try:
        with pytest.raises(RuntimeError,match='during create'):manager.open()
    finally:client.docker=original
    assert manager.value['ready'] is None
    manager.close()
    stop=events.index(('container','stop'))
    closes=[i for i,e in enumerate(events) if isinstance(e,tuple) and e[0]=='run' and 'close' in e]
    assert len(closes)==1 and stop<closes[0] and not manager.receipt.exists()


def test_canonical_engine_and_controller_match_vendored_provenance():
    import hashlib
    root=Path(client.__file__).resolve().parent
    for name in ['taskfs.py','taskfs_docker.py']:
        record=json.loads((root/name.replace('.py','.provenance.json')).read_text())
        assert hashlib.sha256((root/name).read_bytes()).hexdigest()==record['sha256']


def test_dead_helper_is_rejected_before_actor_can_start(helper):
    manager,objects,_,_=helper;manager.open()
    objects['container',manager.value['helper']]['State']['Running']=False
    with pytest.raises(client.DockerTaskFSError,match='not alive'):manager.runtime_mounts()
    manager.close()


def test_live_helper_lease_release_is_confirmed_before_container_removal(helper,monkeypatch):
    manager,objects,events,_=helper;manager.open()
    original=client.docker
    def still_active(*args,**kw):
        output=original(*args,**kw)
        if args[0]=='exec':objects['container',manager.value['helper']]['State']['Running']=True
        return output
    monkeypatch.setattr(client,'docker',still_active)
    clock=iter([0,6]);monkeypatch.setattr(client.time,'monotonic',lambda:next(clock))
    with pytest.raises(client.DockerTaskFSError,match='lease release remains active'):manager.close()
    assert ('container',manager.value['helper']) in objects and manager.receipt.exists()
    assert not any(e==('container','rm') for e in events)
