"""Real bounded metadata I/O; mount/loop/actor operations are models only."""
from concurrent.futures import ThreadPoolExecutor
import errno
import fcntl
import json
import os
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app import taskfs

NATIVE_MOUNT_QUERY = taskfs.NativeJournalTaskFilesystem._mount_at


def make(root, token=None):
    arena = taskfs.NativeJournalTaskFilesystem(root, token or uuid4().hex)
    arena.folder.mkdir(mode=0o700); arena.mount_root.mkdir(mode=0o700)
    arena._state = dict(version=1, token=arena.token, size_bytes=taskfs.DEFAULT_BYTES,
        inode_limit=taskfs.DEFAULT_INODES, extra_reserved_bytes=1024**3,
        filesystem_uuid=str(uuid4()), image_identity=None, loop_device=None, loop_rdev=None,
        namespace=os.readlink('/proc/self/ns/mnt'), shm=None, stage='mounted')
    taskfs.TaskFilesystem._write(arena)
    arena._activate_journal()
    return arena


@pytest.fixture
def model(tmp_path, monkeypatch):
    arena = make(tmp_path)
    mounts, calls = {}, []
    real_vfs = os.statvfs
    def command(tool, *args, **kwargs):
        calls.append((tool,args))
        if tool == 'mount':
            mounts[str(args[-1])] = dict(source=args[-2],fstype='tmpfs',options='rw,nodev,nosuid')
        elif tool == 'umount':
            mounts.pop(str(args[0]))
    monkeypatch.setattr(taskfs, '_call', command)
    monkeypatch.setattr(taskfs, '_private_namespace', lambda:os.readlink('/proc/self/ns/mnt'))
    monkeypatch.setattr(arena, '_mount_at', lambda path: mounts.get(str(path)))
    monkeypatch.setattr(taskfs.NativeJournalTaskFilesystem, '_mount_at', lambda self,path: mounts.get(str(path)))
    monkeypatch.setattr(os,'statvfs',lambda path: SimpleNamespace(f_blocks=256,f_frsize=4096,f_files=65536)
                        if Path(path)==arena.shm and str(path) in mounts else real_vfs(path))
    try:
        yield arena,mounts,calls
    finally:
        # Test-only FD recovery must not claim production cleanup on faults.
        if arena._journal_fd is not None:
            os.close(arena._journal_fd); arena._journal_fd=None


def test_native_cycle_has_three_durable_phases_and_static_bare_inode(model, monkeypatch):
    arena,mounts,calls=model
    bare=arena.shm.stat().st_ino; before=len(os.listdir('/proc/self/fd'))
    original, syncs = os.fsync, []
    def sync(fd):
        syncs.append((fd,arena._journal_phase,json.loads(json.dumps(arena._state['shm']))))
        return original(fd)
    monkeypatch.setattr(os,'fsync',sync)
    arena.mount_shm(1024**2); arena._close_shm()
    assert [phase for _,phase,_ in syncs]==['I','A','C']
    assert all(fd==arena._journal_fd for fd,_,_ in syncs)
    assert [x[0] for x in calls]==['mount','umount'] and not mounts
    assert syncs[0][2]['device'] is None and syncs[1][2]['device'] is not None and syncs[2][2] is None
    assert arena.shm.stat().st_ino==bare and not list(arena.shm.iterdir())
    assert len(os.listdir('/proc/self/fd'))==before
    restored=taskfs.TaskFilesystem.from_state(arena.registry.root,arena.token)
    assert isinstance(restored,taskfs.NativeJournalTaskFilesystem)
    assert restored._state==arena._state and restored._journal_fd is None
    assert restored._journal_phase=='C'
    with pytest.raises(taskfs.TaskFSIdentityError):restored.mount_shm(1024**2)


@pytest.mark.parametrize('boundary',['I','A','C'])
def test_crash_boundaries_restore_exact_phase_without_admitting_an_actor(model,boundary):
    arena,mounts,calls=model
    if boundary=='I':
        arena._journal_generation=1;arena._journal_phase='I'
        arena._state['shm']=dict(size_bytes=1024**2,inode_limit=65536,
            source='zoj-taskfs-'+arena.token+'-shm',device=None)
        arena._write()
    else:
        arena.mount_shm(1024**2)
        if boundary=='C':arena._close_shm()
    restored=taskfs.TaskFilesystem.from_state(arena.registry.root,arena.token)
    assert restored._journal_phase==boundary and restored._state==arena._state
    with pytest.raises(taskfs.TaskFSIdentityError):restored.mount_shm(1024**2)


@pytest.mark.parametrize('slot',[0,1])
@pytest.mark.parametrize('fault',['checksum','truncate','generation','envelope','sequence'])
def test_any_corrupt_slot_refuses_previous_closed_fallback(model,slot,fault):
    arena,_,_=model;fd=arena._journal_fd
    if fault=='truncate':os.ftruncate(fd,8191)
    elif fault=='checksum':os.pwrite(fd,b'bad',slot*4096+10)
    else:
        old_env=arena._journal_envelope
        sequence=slot
        if fault=='generation':record=arena._record(sequence,7,'C')
        elif fault=='sequence':record=arena._record(sequence+4,0,'C')
        else:
            arena._journal_envelope={**old_env,'token':'b'*32}
            record=arena._record(sequence,0,'C');arena._journal_envelope=old_env
        os.pwrite(fd,record,slot*4096)
    snapshot=(arena.folder/'state.json').read_bytes()
    with pytest.raises(taskfs.TaskFSCleanupError):taskfs.TaskFilesystem.from_state(arena.registry.root,arena.token)
    assert (arena.folder/arena.UNCERTAIN).exists()
    with pytest.raises(taskfs.TaskFSError):arena.close()
    assert (arena.folder/'state.json').read_bytes()==snapshot and (arena.folder/arena.JOURNAL).exists()


@pytest.mark.parametrize('phase',['I','A','C'])
def test_sync_failure_retains_whole_arena_and_blocks_recovery(model,monkeypatch,phase):
    arena,mounts,_=model;original=os.fsync
    def sync(fd):
        if fd==arena._journal_fd and arena._journal_phase==phase:raise OSError(errno.EIO,'synthetic sync failure')
        return original(fd)
    if phase=='C':arena.mount_shm(1024**2)
    monkeypatch.setattr(os,'fsync',sync)
    with pytest.raises(taskfs.TaskFSError):
        arena._close_shm() if phase=='C' else arena.mount_shm(1024**2)
    assert arena._journal_uncertain and (arena.folder/arena.UNCERTAIN).exists()
    assert arena.folder.exists() and arena.shm.exists() and arena.state_path.exists()
    with pytest.raises(taskfs.TaskFSCleanupError):taskfs.TaskFilesystem.from_state(arena.registry.root,arena.token)
    with pytest.raises(taskfs.TaskFSError):arena.close()


def test_busy_normal_unmount_never_records_C_or_reuses_arena(model,monkeypatch):
    arena,mounts,calls=model;arena.mount_shm(1024**2)
    sequence=arena._journal_sequence;original=taskfs._call
    def busy(tool,*args,**kwargs):
        if tool=='umount':raise taskfs.TaskFSCommandError('umount',32)
        return original(tool,*args,**kwargs)
    monkeypatch.setattr(taskfs,'_call',busy)
    with pytest.raises(taskfs.TaskFSError):arena._close_shm()
    assert arena._journal_sequence==sequence and arena._journal_phase=='A' and mounts
    assert arena._journal_uncertain
    with pytest.raises(taskfs.TaskFSError):arena.mount_shm(1024**2)


@pytest.mark.parametrize('fault',['source','device','idle-mount','bare-inode','header'])
def test_foreign_mount_anchor_and_header_are_preserved(model,fault):
    arena,mounts,calls=model
    if fault in ('source','device'):
        arena.mount_shm(1024**2)
        if fault=='source':mounts[str(arena.shm)]['source']='foreign'
        else:arena._state['shm']['device']+=1
    elif fault=='idle-mount':mounts[str(arena.shm)]=dict(source='foreign',fstype='tmpfs',options='rw,nodev,nosuid')
    elif fault=='bare-inode':arena.shm.rename(arena.folder/'foreign-preserved');arena.shm.mkdir(mode=0o700)
    else:
        value=json.loads(arena.state_path.read_text());value['token']='b'*32
        arena.state_path.write_text(json.dumps(value))
    before=len(calls)
    with pytest.raises(taskfs.TaskFSError):arena._close_shm()
    assert len(calls)==before and arena.folder.exists() and arena.state_path.exists()
    assert arena._journal_uncertain


def test_mixed_v1_v2_allocator_readers_are_bounded_and_do_not_leak_FDs(tmp_path,model):
    arena,_,_=model
    legacy=taskfs.TaskFilesystem(arena.registry.root,'b'*32)
    legacy.folder.mkdir(mode=0o700)
    legacy._state={**arena._journal_envelope['state'],'token':legacy.token,'filesystem_uuid':str(uuid4()),'extra_reserved_bytes':3*1024**3}
    legacy._write()
    before=len(os.listdir('/proc/self/fd'))
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(value==4*1024**3 for value in pool.map(lambda _:taskfs._extra_reservations(arena.registry.root),range(32)))
    assert len(os.listdir('/proc/self/fd'))==before
    assert type(taskfs.TaskFilesystem.from_state(arena.registry.root,legacy.token)) is taskfs.TaskFilesystem


def test_shared_reader_waits_for_writer_before_observing_both_slots(model):
    arena,_,_=model;started,finished=Event(),Event()
    def read():
        started.set();value=taskfs._extra_reservations(arena.registry.root);finished.set();return value
    with arena._journal_lock(arena._journal_fd,True),ThreadPoolExecutor(max_workers=1) as pool:
        future=pool.submit(read);assert started.wait(1)
        assert not finished.wait(.05)
        # Release inside the executor lifetime to avoid waiting under our lock.
        fcntl.flock(arena._journal_fd,fcntl.LOCK_UN)
        assert future.result(2)==1024**3


def test_final_metadata_cleanup_closes_journal_before_removing_any_control_file(model,monkeypatch):
    arena,_,_=model
    monkeypatch.setattr(arena,'_mount',lambda:None)
    arena.close();arena.close()
    assert not arena.folder.exists() and arena._journal_fd is None


def test_unknown_final_close_retains_envelope_and_journal(model,monkeypatch):
    arena,_,_=model;monkeypatch.setattr(arena,'_mount',lambda:None)
    target=arena._journal_fd;original=os.close;attempts=[];foreign=[]
    def close(fd):
        if fd==target:
            attempts.append(fd);original(fd)
            replacement=os.memfd_create('unknown-native-journal-close',os.MFD_CLOEXEC)
            if replacement!=fd:os.dup2(replacement,fd);original(replacement)
            foreign.append(fd);raise OSError(errno.EIO,'synthetic ambiguous close')
        return original(fd)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(os,'close',close)
            with pytest.raises(taskfs.TaskFSCleanupError):arena.close()
            with pytest.raises(taskfs.TaskFSError):arena.close()
        assert attempts==[target] and arena._journal_fd is None
        assert arena.state_path.exists() and (arena.folder/arena.JOURNAL).exists() and arena.shm.exists()
        assert target in arena._journal_uncertain_fds and os.fstat(foreign[0])
    finally:
        for fd in foreign:original(fd)


def test_partial_record_write_preserves_arena_without_prior_C_fallback(model,monkeypatch):
    arena,_,calls=model;original=os.pwrite;written=[]
    def partial(fd,body,offset):
        if fd==arena._journal_fd:
            if written:raise OSError(errno.ENOSPC,'synthetic partial record')
            written.append(True);return original(fd,body[:23],offset)
        return original(fd,body,offset)
    monkeypatch.setattr(os,'pwrite',partial)
    with pytest.raises(taskfs.TaskFSCleanupError):arena.mount_shm(1024**2)
    assert not calls and arena._journal_uncertain
    with pytest.raises(taskfs.TaskFSCleanupError):taskfs.TaskFilesystem.from_state(arena.registry.root,arena.token)
    assert arena.folder.exists() and arena.state_path.exists()


def test_zero_record_write_never_mounts(model,monkeypatch):
    arena,_,calls=model;monkeypatch.setattr(os,'pwrite',lambda *a:0)
    with pytest.raises(taskfs.TaskFSCleanupError):arena.mount_shm(1024**2)
    assert not calls and arena._journal_uncertain


def test_runtime_namespace_change_preserves_owner(model,monkeypatch):
    arena,_,calls=model;original=os.readlink
    monkeypatch.setattr(os,'readlink',lambda p:'mnt:[foreign]' if p=='/proc/thread-self/ns/mnt' else original(p))
    with pytest.raises(taskfs.TaskFSIdentityError):arena.mount_shm(1024**2)
    assert arena._journal_uncertain and not calls and arena.state_path.exists()


def test_recycled_writer_descriptor_is_not_locked_or_closed(model):
    arena,_,_=model;target=arena._journal_fd;os.close(target)
    foreign=os.memfd_create('foreign-journal-descriptor',os.MFD_CLOEXEC)
    if foreign!=target:os.dup2(foreign,target);os.close(foreign);foreign=target
    try:
        with pytest.raises(taskfs.TaskFSError):arena.mount_shm(1024**2)
        with pytest.raises(taskfs.TaskFSError):arena.close()
        assert os.fstat(foreign) and arena.state_path.exists()
    finally:
        arena._journal_fd=None;os.close(foreign)


def test_restore_close_fault_is_not_hidden_by_a_valid_closed_slot(model,monkeypatch):
    arena,_,_=model;original=os.close;target=[];foreign=[]
    def close(fd):
        # The read-only journal FD is distinct from the live writer FD.
        if fd!=arena._journal_fd and os.readlink('/proc/self/fd/'+str(fd))==str(arena.folder/arena.JOURNAL):
            target.append(fd);original(fd)
            replacement=os.memfd_create('reader-close-unknown',os.MFD_CLOEXEC)
            if replacement!=fd:os.dup2(replacement,fd);original(replacement)
            foreign.append(fd);raise OSError(errno.EIO,'synthetic reader close')
        return original(fd)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(os,'close',close)
            with pytest.raises(taskfs.TaskFSCleanupError) as caught:
                taskfs.TaskFilesystem.from_state(arena.registry.root,arena.token)
        assert len(target)==1 and target[0] in caught.value.arena._journal_uncertain_fds
        assert os.fstat(foreign[0]) and (arena.folder/arena.UNCERTAIN).exists()
    finally:
        for fd in foreign:original(fd)


@pytest.mark.parametrize('phase',['I','A','C'])
def test_recovery_dispatch_uses_native_teardown_only_after_confirmed_stop(model,monkeypatch,phase):
    arena,mounts,_=model
    if phase=='I':
        arena._journal_generation=1;arena._journal_phase='I'
        arena._state['shm']=dict(size_bytes=1024**2,inode_limit=65536,
            source='zoj-taskfs-'+arena.token+'-shm',device=None)
        arena._write()
    else:
        arena.mount_shm(1024**2)
        if phase=='C':arena._close_shm()
    # Stand in for loss of the original process/FD; actors are absent in this
    # model. No mount or actor lifecycle is actually executed by this test.
    os.close(arena._journal_fd);arena._journal_fd=None
    with arena.registry.lease(arena.folder,'native'):pass
    monkeypatch.setattr(taskfs.NativeJournalTaskFilesystem,'_mount',lambda self:None)
    result=taskfs.recover(arena.registry.root)
    assert result['removed']==1 and not result['failed'] and not arena.folder.exists() and not mounts


def test_geometry_cannot_change_between_intent_and_known_device(model):
    arena,_,_=model
    arena._journal_generation=1;arena._journal_phase='I'
    arena._state['shm']=dict(size_bytes=1024**2,inode_limit=65536,
        source='zoj-taskfs-'+arena.token+'-shm',device=None)
    arena._write()
    arena._state['shm']['size_bytes']*=2;arena._state['shm']['device']=123;arena._journal_phase='A'
    with pytest.raises(taskfs.TaskFSCleanupError):arena._write()
    assert arena._journal_uncertain


@pytest.mark.parametrize('replacement',['directory','symlink'])
def test_poison_never_writes_to_a_replaced_control_directory(model,replacement):
    arena,_,_=model
    old=arena.folder.with_name(arena.folder.name+'-preserved');arena.folder.rename(old)
    foreign=arena.folder.with_name('foreign');foreign.mkdir(mode=0o700)
    if replacement=='directory':arena.folder.mkdir(mode=0o700);target=arena.folder
    else:arena.folder.symlink_to(foreign,target_is_directory=True);target=foreign
    arena._poison()
    assert arena._journal_uncertain and not list(target.iterdir())
    assert not (old/arena.UNCERTAIN).exists()


def test_failed_fsync_and_missing_marker_do_not_prove_history_but_allow_fresh_teardown(model,monkeypatch):
    arena,mounts,_=model;arena.mount_shm(1024**2)
    original_sync,original_open=os.fsync,os.open
    def fail_sync(fd):
        if fd==arena._journal_fd and arena._journal_phase=='C':raise OSError(errno.EIO,'synthetic failed C sync')
        return original_sync(fd)
    def fail_marker(path,*args,**kwargs):
        if path==arena.UNCERTAIN:raise OSError(errno.ENOSPC,'synthetic unavailable failure marker')
        return original_open(path,*args,**kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(os,'fsync',fail_sync);patch.setattr(os,'open',fail_marker)
        with pytest.raises(taskfs.TaskFSCleanupError):arena._close_shm()
        with pytest.raises(taskfs.TaskFSError):arena.mount_shm(1024**2)
        with pytest.raises(taskfs.TaskFSError):arena.close()
    assert arena._journal_uncertain and not os.path.lexists(arena.folder/arena.UNCERTAIN) and not mounts
    # A new process can see complete valid C bytes without knowing whether
    # the previous process got a successful fsync acknowledgement. It never
    # reuses the arena; fresh verified full teardown is a separate action.
    os.close(arena._journal_fd);arena._journal_fd=None
    restored=taskfs.TaskFilesystem.from_state(arena.registry.root,arena.token)
    assert restored._recovery_only and restored._journal_phase=='C'
    with pytest.raises(taskfs.TaskFSIdentityError):restored.mount_shm(1024**2)
    monkeypatch.setattr(restored,'_mount',lambda:None)
    restored.close()
    assert not arena.folder.exists()


@pytest.mark.parametrize('kind',['empty','partial','directory','symlink'])
def test_any_uncertain_marker_preserves_valid_closed_journal(model,kind):
    arena,_,_=model;marker=arena.folder/arena.UNCERTAIN
    if kind=='directory':marker.mkdir()
    elif kind=='symlink':marker.symlink_to('missing-marker-target')
    else:marker.write_bytes(b'' if kind=='empty' else b'partial')
    with pytest.raises(taskfs.TaskFSCleanupError):taskfs.TaskFilesystem.from_state(arena.registry.root,arena.token)
    with pytest.raises(taskfs.TaskFSError):arena.close()
    assert arena.folder.exists() and arena.state_path.exists()


def test_native_journal_flag_changes_fingerprint_without_file_io(monkeypatch):
    from dataclasses import replace
    from app import settings as settings_module,taskfs_flush,runtime_policy
    monkeypatch.setattr(taskfs_flush,'verify_flush_helper',lambda:{'binary_sha256':'frozen'})
    monkeypatch.setattr(runtime_policy,'verify_go_cache_helper',lambda:None)
    monkeypatch.setattr(runtime_policy,'verify_go_telemetry_config',lambda:None)
    monkeypatch.setattr(runtime_policy,'TOOLS',{})
    monkeypatch.setattr(settings_module,'settings',replace(settings_module.settings,native_taskfs_shm_journal=False,native_file_io=False))
    before=runtime_policy.runtime_fingerprint()
    monkeypatch.setattr(settings_module,'settings',replace(settings_module.settings,native_taskfs_shm_journal=True))
    assert runtime_policy.runtime_fingerprint()!=before and not settings_module.settings.native_file_io


def test_journal_flag_defaults_off_in_a_fresh_process():
    import subprocess,sys
    environment={k:v for k,v in os.environ.items() if k!='JUDGE_NATIVE_TASKFS_SHM_JOURNAL'}
    environment['PYTHONPATH']=str(Path(__file__).resolve().parents[1])
    command=[sys.executable,'-P','-B','-c','from app.settings import settings;print(int(settings.native_taskfs_shm_journal))']
    assert subprocess.check_output(command,env=environment).strip()==b'0'
    environment['JUDGE_NATIVE_TASKFS_SHM_JOURNAL']='true'
    assert subprocess.check_output(command,env=environment).strip()==b'1'


def test_repeated_cycles_and_concurrent_allocator_reads_keep_fixed_size_and_FDs(model):
    arena,_,_=model;before=len(os.listdir('/proc/self/fd'))
    def read(_):
        return taskfs._extra_reservations(arena.registry.root)
    with ThreadPoolExecutor(max_workers=4) as pool:
        for _ in range(16):
            futures=[pool.submit(read,i) for i in range(4)]
            arena.mount_shm(1024**2);arena._close_shm()
            assert all(f.result(2)==1024**3 for f in futures)
    assert arena._journal_generation==16 and arena._journal_sequence==49
    assert (arena.folder/arena.JOURNAL).stat().st_size==8192
    assert len(os.listdir('/proc/self/fd'))==before


def test_initial_activation_failure_preserves_unknown_v1_residue(tmp_path,monkeypatch):
    # If journal creation fails after the stable bare directory exists, the
    # original v1 receipt remains; its canonical close must reject the path.
    arena=taskfs.NativeJournalTaskFilesystem(tmp_path,uuid4().hex)
    arena.folder.mkdir(mode=0o700);arena.mount_root.mkdir(mode=0o700)
    arena._state=dict(version=1,token=arena.token,size_bytes=taskfs.DEFAULT_BYTES,
        inode_limit=65536,extra_reserved_bytes=1024**3,filesystem_uuid=str(uuid4()),
        image_identity=None,loop_device=None,loop_rdev=None,namespace=os.readlink('/proc/self/ns/mnt'),shm=None,stage='mounted')
    taskfs.TaskFilesystem._write(arena)
    original=os.open
    def fail(path,*args,**kwargs):
        if path==arena.folder/arena.JOURNAL:raise OSError(errno.ENOSPC,'synthetic activation failure')
        return original(path,*args,**kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(os,'open',fail)
        with pytest.raises(OSError):arena._activate_journal()
    legacy=taskfs.TaskFilesystem.from_state(tmp_path,arena.token)
    assert type(legacy) is taskfs.TaskFilesystem and legacy._state['shm'] is None
    with pytest.raises(taskfs.TaskFSCleanupError):legacy.close()
    assert arena.folder.exists() and arena.shm.exists() and arena.state_path.exists()


@pytest.fixture
def live_kernel_model(model,monkeypatch):
    from app import taskfs_identity as kernel
    arena,mounts,calls=model
    arena.enable_live_shm_kernel_probes()
    base=kernel.mount_snapshot();root_device=arena.shm.stat().st_dev;mount_id=max(base)+100
    original_text,original_vfs=Path.read_text,os.fstatvfs
    extra={}
    def snapshot():
        rows={key:dict(value) for key,value in base.items()}
        if str(arena.shm) in mounts:
            rows[mount_id]=dict(target=str(arena.shm),root='/',fstype='tmpfs',
                source=mounts[str(arena.shm)]['source'],options='rw,nodev,nosuid',
                super_options='rw',**{'maj:min':f'{os.major(root_device)}:{os.minor(root_device)}'})
            rows[mount_id].update(extra)
        return rows
    def text(path,*args,**kwargs):
        if str(path).startswith('/proc/self/fdinfo/') and str(arena.shm) in mounts:
            fd=int(path.name)
            if os.readlink('/proc/self/fd/'+str(fd))==str(arena.shm):return f'mnt_id:\t{mount_id}\n'
        return original_text(path,*args,**kwargs)
    def dimensions(fd):
        if str(arena.shm) in mounts and os.readlink('/proc/self/fd/'+str(fd))==str(arena.shm):
            return SimpleNamespace(f_blocks=256,f_frsize=4096,f_files=65536)
        return original_vfs(fd)
    monkeypatch.delattr(arena,'_mount_at')
    monkeypatch.setattr(taskfs.NativeJournalTaskFilesystem,'_mount_at',NATIVE_MOUNT_QUERY)
    monkeypatch.setattr(kernel,'mount_snapshot',snapshot)
    monkeypatch.setattr(Path,'read_text',text)
    monkeypatch.setattr(os,'fstatvfs',dimensions)
    return arena,mounts,calls,extra


def test_live_kernel_shm_uses_no_findmnt_and_preserves_normal_unmount(live_kernel_model,monkeypatch):
    arena,mounts,calls,_=live_kernel_model
    assert arena.live_shm_kernel_probes
    original=taskfs._call
    def command(tool,*args,**kwargs):
        assert tool!='findmnt'
        return original(tool,*args,**kwargs)
    monkeypatch.setattr(taskfs,'_call',command)
    calls.clear();before=len(os.listdir('/proc/self/fd'))
    for _ in range(8):arena.mount_shm(1024**2);arena._close_shm()
    assert [kind for kind,_ in calls]==['mount','umount']*8 and not mounts
    assert len(os.listdir('/proc/self/fd'))==before


@pytest.mark.parametrize('fault',['bind','readonly','missing-flags','wrong-device','wrong-source','not-tmpfs'])
def test_live_kernel_mount_mutations_are_quarantined_before_false_C(live_kernel_model,monkeypatch,fault):
    arena,mounts,calls,extra=live_kernel_model;arena.mount_shm(1024**2)
    if fault=='bind':extra['root']='/subdirectory'
    elif fault=='readonly':extra['options']='ro,nodev,nosuid'
    elif fault=='missing-flags':extra['options']='rw,nodev'
    elif fault=='wrong-device':extra['maj:min']='7:999999'
    elif fault=='wrong-source':extra['source']='foreign'
    else:extra['fstype']='ext4'
    sequence=arena._journal_sequence;before=len(calls)
    with pytest.raises(taskfs.TaskFSError):arena._close_shm()
    assert arena._journal_uncertain and arena._journal_sequence==sequence and len(calls)==before and mounts


def test_live_kernel_unmount_success_without_absence_never_records_C(live_kernel_model,monkeypatch):
    arena,mounts,calls,_=live_kernel_model;arena.mount_shm(1024**2)
    original=taskfs._call
    def unchanged(tool,*args,**kwargs):
        if tool=='umount':calls.append((tool,args));return None
        return original(tool,*args,**kwargs)
    monkeypatch.setattr(taskfs,'_call',unchanged)
    sequence=arena._journal_sequence
    with pytest.raises(taskfs.TaskFSError):arena._close_shm()
    assert arena._journal_sequence==sequence and arena._journal_uncertain and mounts


def test_recovery_is_always_canonical_and_cannot_enable_live_kernel_shm(model,monkeypatch):
    arena,_,_=model
    restored=taskfs.TaskFilesystem.from_state(arena.registry.root,arena.token)
    assert not restored.live_shm_kernel_probes
    with pytest.raises(taskfs.TaskFSIdentityError):restored.enable_live_shm_kernel_probes()
    called=[]
    def canonical(self,path):called.append(path);return None
    monkeypatch.setattr(taskfs.TaskFilesystem,'_mount_at',canonical)
    monkeypatch.setattr(taskfs.NativeJournalTaskFilesystem,'_mount_at',NATIVE_MOUNT_QUERY)
    assert restored._mount_at(restored.shm) is None and called==[restored.shm]


def test_live_kernel_non_shm_paths_always_use_canonical_util(live_kernel_model,monkeypatch):
    arena,_,_,_=live_kernel_model;called=[]
    monkeypatch.setattr(taskfs.TaskFilesystem,'_mount_at',lambda self,path:called.append(path))
    assert arena._mount_at(arena.mount_root) is None and called==[arena.mount_root]
