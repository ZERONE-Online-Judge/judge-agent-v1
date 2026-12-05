"""Pure taskFS identity/ownership tests. No loop, format or mount is executed."""
import importlib.util
import json
import os
from pathlib import Path
import stat
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app import taskfs


def state(root, token='a' * 32):
    arena = taskfs.TaskFilesystem(root, token)
    arena.folder.mkdir(mode=0o700)
    arena.mount_root.mkdir(mode=0o700)
    value = {'version': 1, 'token': token, 'size_bytes': taskfs.DEFAULT_BYTES,
        'inode_limit': taskfs.DEFAULT_INODES, 'extra_reserved_bytes': 1024**3, 'filesystem_uuid': str(uuid4()),
        'image_identity': None, 'loop_device': None, 'loop_rdev': None,
        'namespace': 'mnt:[123]', 'shm': None, 'stage': 'intent'}
    arena._state = value;arena._write()
    return arena


def test_default_disk_policy_is_4g_65536_without_changing_ram_tmpfs():
    assert taskfs.DEFAULT_BYTES == 4 * 1024**3
    assert taskfs.DEFAULT_INODES == 65536
    # Native shared RAM is a separately named mount, not a deduction from disk.
    assert taskfs.DEFAULT_BYTES == 4 * 1024**3


@pytest.mark.parametrize('change', [{}, {'name': '/dev/loop9'}, {'back-ino': 99},
    {'back-maj:min': '252:1'}, {'back-file': '/foreign/existing'}, {'name': None}])
def test_loop_mutation_requires_exact_owned_image_device_inode(change):
    mapping = {'name': '/dev/loop8', 'back-ino': 42, 'back-maj:min': '0:77', 'back-file': '/owned/new.ext4'}
    mapping.update(change)
    if change:
        with pytest.raises(taskfs.TaskFSIdentityError):
            taskfs.verify_mapping(mapping, '/owned/new.ext4', os.makedev(0, 77), 42, '/dev/loop8')
    else:
        taskfs.verify_mapping(mapping, '/owned/new.ext4', os.makedev(0, 77), 42, '/dev/loop8')


@pytest.mark.parametrize('path', ['/task-'+'a'*32+'/backing.ext4',
    '/another/mount/task-'+'a'*32+'/backing.ext4'])
def test_kernel_namespace_alias_preserves_issued_token_and_backing_identity(path):
    image='/pool/task-'+'a'*32+'/backing.ext4'
    mapping={'name':'/dev/loop8','back-ino':42,'back-maj:min':'0:77','back-file':path}
    taskfs.verify_mapping(mapping,image,os.makedev(0,77),42,'/dev/loop8')
    for field,value in [('back-ino',43),('back-maj:min','0:78'),('name','/dev/loop9')]:
        changed={**mapping,field:value}
        with pytest.raises(taskfs.TaskFSIdentityError):
            taskfs.verify_mapping(changed,image,os.makedev(0,77),42,'/dev/loop8')


@pytest.mark.parametrize('path', ['/task-'+'b'*32+'/backing.ext4',
    '/task-'+'a'*32+'/other.ext4','task-'+'a'*32+'/backing.ext4',
    '//task-'+'a'*32+'/backing.ext4','/prefix/../task-'+'a'*32+'/backing.ext4',
    '/prefix/./task-'+'a'*32+'/backing.ext4','/task-'+'a'*32+'/backing.ext4/',
    '/task-unknown/backing.ext4'])
def test_unknown_or_noncanonical_kernel_backing_paths_are_rejected(path):
    image='/pool/task-'+'a'*32+'/backing.ext4'
    mapping={'name':'/dev/loop8','back-ino':42,'back-maj:min':'0:77','back-file':path}
    with pytest.raises(taskfs.TaskFSIdentityError):
        taskfs.verify_mapping(mapping,image,os.makedev(0,77),42,'/dev/loop8')


@pytest.mark.parametrize('kwargs', [{'size_bytes': 0}, {'size_bytes': taskfs.DEFAULT_BYTES+4096},
    {'size_bytes': taskfs.MIN_BYTES+1}, {'inode_limit': 0}, {'inode_limit': 65537}, {'inode_limit': True}])
def test_invalid_dimensions_fail_before_privilege_or_storage_calls(tmp_path, monkeypatch, kwargs):
    monkeypatch.setattr(taskfs, '_private_namespace', lambda: pytest.fail('Invalid request reached privileged code'))
    with pytest.raises(taskfs.TaskFSIdentityError):
        taskfs.TaskFilesystem.create(tmp_path, extra_reserved_bytes=1024**3, **kwargs)
    assert not list(tmp_path.iterdir())


def test_missing_mount_requires_explicit_empty_findmnt_not_permission_error(monkeypatch):
    monkeypatch.setattr(taskfs, '_tool', lambda name: '/trusted/' + name)
    monkeypatch.setattr(taskfs.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=1, stdout='', stderr='permission denied'))
    with pytest.raises(taskfs.TaskFSError):
        taskfs._call('findmnt', '--mountpoint', '/owned/view', missing=True)
    monkeypatch.setattr(taskfs.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=1, stdout='', stderr=''))
    assert taskfs._call('findmnt', '--mountpoint', '/owned/view', missing=True) is None


def test_tool_timeout_is_typed_infrastructure_without_changing_command(monkeypatch):
    import subprocess
    monkeypatch.setattr(taskfs, '_tool', lambda name: '/trusted/' + name)
    def run(command, **kwargs):
        assert command == ['/trusted/mount', '-t', 'ext4', '/dev/loop8', '/owned/view']
        assert kwargs['timeout'] == 15
        raise subprocess.TimeoutExpired(command, 15)
    monkeypatch.setattr(taskfs.subprocess, 'run', run)
    with pytest.raises(taskfs.TaskFSError, match='command timed out') as caught:
        taskfs._call('mount', '-t', 'ext4', '/dev/loop8', '/owned/view')
    assert not isinstance(caught.value, taskfs.TaskFSCapacityError)
    assert isinstance(caught.value.__cause__, subprocess.TimeoutExpired)


def test_tool_interrupt_is_not_wrapped_as_infrastructure(monkeypatch):
    monkeypatch.setattr(taskfs, '_tool', lambda name: '/trusted/' + name)
    def run(*args, **kwargs):
        raise KeyboardInterrupt('Synthetic tool interruption')
    monkeypatch.setattr(taskfs.subprocess, 'run', run)
    with pytest.raises(KeyboardInterrupt, match='Synthetic tool interruption'):
        taskfs._call('mount', '/owned/view')


def test_state_roundtrip_is_bounded_private_and_does_not_trust_serialized_paths(tmp_path):
    arena = state(tmp_path)
    assert arena.state_path.stat().st_mode & 0o777 == 0o600
    restored = taskfs.TaskFilesystem.from_state(tmp_path, arena.token)
    assert restored._state == arena._state
    value = json.loads(arena.state_path.read_text());value['image'] = '/foreign/device'
    arena.state_path.write_text(json.dumps(value));arena.state_path.chmod(0o600)
    with pytest.raises(taskfs.TaskFSIdentityError):
        taskfs.TaskFilesystem.from_state(tmp_path, arena.token)


@pytest.mark.parametrize('change', [{'token': 'b'*32}, {'size_bytes': 2**63}, {'inode_limit': 999999},
    {'filesystem_uuid': 'bad'}, {'image_identity': [1]}, {'loop_device': '/dev/sda'},
    {'loop_rdev': 999}, {'stage': 'arbitrary'}])
def test_corrupt_state_fails_closed_without_commands(tmp_path, monkeypatch, change):
    arena = state(tmp_path)
    value = {**arena._state, **change};arena.state_path.write_text(json.dumps(value))
    monkeypatch.setattr(taskfs, '_call', lambda *a, **k: pytest.fail('Untrusted state reached a tool'))
    with pytest.raises((taskfs.TaskFSIdentityError, ValueError)):
        taskfs.TaskFilesystem.from_state(tmp_path, arena.token)


def test_symlink_control_directory_is_never_followed_or_deleted(tmp_path, monkeypatch):
    foreign = tmp_path / 'foreign';foreign.mkdir();(foreign/'preserve').write_text('keep')
    root = tmp_path / 'control';root.mkdir()
    arena = taskfs.TaskFilesystem(root, 'a'*32)
    arena.folder.symlink_to(foreign, target_is_directory=True)
    monkeypatch.setattr(taskfs, '_call', lambda *a, **k: pytest.fail('Symlink reached privileged tool'))
    with pytest.raises(taskfs.TaskFSIdentityError):
        taskfs.TaskFilesystem.from_state(root, arena.token)
    with pytest.raises(taskfs.TaskFSCleanupError):
        arena.close()
    assert (foreign/'preserve').read_text() == 'keep' and arena.folder.is_symlink()


def test_unknown_control_files_are_preserved_before_any_destructive_command(tmp_path, monkeypatch):
    arena = state(tmp_path);(arena.folder/'unknown').write_text('keep')
    monkeypatch.setattr(taskfs, '_call', lambda *a, **k: pytest.fail('Unknown state reached privileged tool'))
    with pytest.raises(taskfs.TaskFSCleanupError):
        arena.close()
    assert (arena.folder/'unknown').read_text() == 'keep'


def test_state_file_size_and_permissions_must_be_strict(tmp_path):
    arena = state(tmp_path);arena.state_path.chmod(0o644)
    with pytest.raises(taskfs.TaskFSIdentityError):taskfs.TaskFilesystem.from_state(tmp_path, arena.token)
    arena.state_path.chmod(0o600);arena.state_path.write_bytes(b'x'*4097)
    with pytest.raises(taskfs.TaskFSIdentityError):taskfs.TaskFilesystem.from_state(tmp_path, arena.token)


def test_recovery_only_visits_registered_inactive_taskfs(tmp_path, monkeypatch):
    from app.workspace_registry import WorkspaceRegistry
    root = tmp_path/'control';registry = WorkspaceRegistry(root)
    active = root/('task-'+'a'*32)
    with registry.lease(active,'native'):
        active.mkdir()
        inactive=root/('task-'+'b'*32)
        with registry.lease(inactive,'native'):inactive.mkdir()
        foreign=root/'user-upload';foreign.mkdir();(foreign/'keep').write_text('keep')
        monkeypatch.setattr(taskfs, '_call', lambda *a,**k:pytest.fail('Empty never-created FS does not need commands'))
        result=taskfs.recover(root)
        assert result=={'removed':1,'active':1,'invalid':0,'failed':0}
        assert active.exists() and not inactive.exists() and (foreign/'keep').exists()
        active.rmdir()


def test_headroom_accounts_for_every_pending_extra_reservation(tmp_path):
    first = state(tmp_path, 'a'*32)
    second = state(tmp_path, 'b'*32)
    second._state['extra_reserved_bytes'] = 3*1024**3;second._write()
    assert taskfs._extra_reservations(tmp_path) == 4*1024**3
    assert taskfs.RECOVERY_RESERVE_BYTES == 2*1024**3


@pytest.mark.parametrize('extra', [0, -1, 2*1024**3, 1.0, True])
def test_extra_reservation_is_server_fixed_before_any_filesystem_call(tmp_path, monkeypatch, extra):
    monkeypatch.setattr(taskfs, '_private_namespace', lambda: pytest.fail('Invalid fixed reservation reached privileged code'))
    with pytest.raises(taskfs.TaskFSIdentityError):
        taskfs.TaskFilesystem.create(tmp_path, extra_reserved_bytes=extra)


def test_headroom_check_and_fallocate_are_serialized_in_shared_pool(tmp_path, monkeypatch):
    import threading
    class PlannedStop(Exception):pass
    available = {'bytes': 11*1024**3}
    allocated = set()
    first_format = threading.Event();second_rejected = threading.Event()
    errors = []
    monkeypatch.setattr(taskfs, '_private_namespace', lambda: 'mnt:[private-test]')
    original_write = taskfs.TaskFilesystem._write
    def write(self):
        original_write(self)
    monkeypatch.setattr(taskfs.TaskFilesystem, '_write', write)
    monkeypatch.setattr(taskfs.os, 'fstatvfs', lambda fd: SimpleNamespace(f_bavail=available['bytes']//4096, f_frsize=4096))
    original_fstat = os.fstat
    def fallocate(fd, offset, size):
        inode = original_fstat(fd).st_ino
        allocated.add(inode);available['bytes'] -= size
        os.ftruncate(fd, size)
    monkeypatch.setattr(taskfs.os, 'posix_fallocate', fallocate)
    # Pure backing/format model: no formatter, loop or mount is invoked.
    monkeypatch.setattr(taskfs.TaskFilesystem, '_image', lambda self: SimpleNamespace(
        st_blocks=taskfs.DEFAULT_BYTES//512, st_size=taskfs.DEFAULT_BYTES))
    def command(name, *args, **kwargs):
        assert name == 'mkfs.ext4'
        first_format.set()
        assert second_rejected.wait(3)
        raise PlannedStop()
    monkeypatch.setattr(taskfs, '_call', command)
    def close(self):
        if self.image.exists() and self.image.stat().st_ino in allocated:
            allocated.remove(self.image.stat().st_ino);available['bytes'] += taskfs.DEFAULT_BYTES
        shutil.rmtree(self.folder)
        self._release_lease()
    import shutil
    monkeypatch.setattr(taskfs.TaskFilesystem, 'close', close)
    def run(token):
        try:taskfs.TaskFilesystem.create(tmp_path, token=token, extra_reserved_bytes=1024**3)
        except Exception as error:
            errors.append(type(error).__name__)
            if isinstance(error, taskfs.TaskFSCapacityError):second_rejected.set()
    first = threading.Thread(target=run, args=('a'*32,));second = threading.Thread(target=run, args=('b'*32,))
    first.start();assert first_format.wait(3);second.start()
    first.join(5);second.join(5)
    assert not first.is_alive() and not second.is_alive()
    assert sorted(errors) == ['PlannedStop', 'TaskFSCapacityError']
    assert available['bytes'] == 11*1024**3 and not allocated


@pytest.mark.parametrize('error_number,retryable', [(28, True), (122, True), (5, False)])
def test_physical_allocation_capacity_race_is_retryable_only_for_space_errors(tmp_path, monkeypatch, error_number, retryable):
    import errno
    import shutil
    # A writer outside this pool can consume space after the guarded precheck.
    # The real host errno must retain its admission/infrastructure distinction.
    number = {28: errno.ENOSPC, 122: errno.EDQUOT, 5: errno.EIO}[error_number]
    monkeypatch.setattr(taskfs, '_private_namespace', lambda: 'mnt:[private-test]')
    monkeypatch.setattr(taskfs.os, 'fstatvfs', lambda fd: SimpleNamespace(f_bavail=32*1024**3//4096, f_frsize=4096))
    def allocate(*args):
        raise OSError(number, 'Synthetic physical reservation failure')
    monkeypatch.setattr(taskfs.os, 'posix_fallocate', allocate)
    monkeypatch.setattr(taskfs, '_call', lambda *a, **k: pytest.fail('Failed reservation reached formatter or mount'))
    cleaned = []
    def close(self):
        cleaned.append(self.token)
        shutil.rmtree(self.folder)
        self._release_lease()
    monkeypatch.setattr(taskfs.TaskFilesystem, 'close', close)
    expected = taskfs.TaskFSCapacityError if retryable else taskfs.TaskFSError
    with pytest.raises(expected) as caught:
        taskfs.TaskFilesystem.create(tmp_path, token='a'*32, extra_reserved_bytes=1024**3)
    if not retryable:
        assert not isinstance(caught.value, taskfs.TaskFSCapacityError)
        assert caught.value.__cause__.errno == errno.EIO
    assert cleaned == ['a'*32]
    assert not (tmp_path / ('task-'+'a'*32)).exists()
    assert not list((tmp_path / '.workspace-registry').glob('*.json'))


def test_taskfs_setup_interrupt_retains_base_exception_after_cleanup(tmp_path, monkeypatch):
    import shutil
    monkeypatch.setattr(taskfs, '_private_namespace', lambda: 'mnt:[private-test]')
    monkeypatch.setattr(taskfs.os, 'fstatvfs', lambda fd: SimpleNamespace(f_bavail=32*1024**3//4096, f_frsize=4096))
    def allocate(*args):
        raise KeyboardInterrupt('Synthetic interruption')
    monkeypatch.setattr(taskfs.os, 'posix_fallocate', allocate)
    def close(self):
        shutil.rmtree(self.folder)
        self._release_lease()
    monkeypatch.setattr(taskfs.TaskFilesystem, 'close', close)
    with pytest.raises(KeyboardInterrupt, match='Synthetic interruption'):
        taskfs.TaskFilesystem.create(tmp_path, token='a'*32, extra_reserved_bytes=1024**3)
    assert not list((tmp_path / '.workspace-registry').glob('*.json'))


def _cleanup_model(tmp_path, monkeypatch):
    arena = state(tmp_path)
    arena.image.write_bytes(b'owned')
    image = arena.image.stat()
    arena._state.update(image_identity=[image.st_dev,image.st_ino], stage='attached',
                        loop_device='/dev/loop8',loop_rdev=os.makedev(7,8))
    arena._write()
    mapping={'name':'/dev/loop8','back-file':str(arena.image),'back-ino':image.st_ino,
             'back-maj:min':f'{os.major(image.st_dev)}:{os.minor(image.st_dev)}'}
    monkeypatch.setattr(arena,'_image',lambda:image)
    monkeypatch.setattr(arena,'_associated',lambda **kwargs:[mapping])
    original_stat=Path.stat
    monkeypatch.setattr(Path,'stat',lambda path,*a,**k:
        SimpleNamespace(st_mode=stat.S_IFBLK,st_rdev=os.makedev(7,8))
        if str(path)=='/dev/loop8' else original_stat(path,*a,**k))
    return arena


@pytest.mark.parametrize('mutation', ['uuid','token','inode','device'])
def test_alias_cleanup_refuses_foreign_identity_before_destructive_tools(tmp_path, monkeypatch, mutation):
    arena=_cleanup_model(tmp_path,monkeypatch)
    image=arena.image.stat()
    mapping={'name':'/dev/loop8','back-file':'/'+arena.folder.name+'/backing.ext4',
             'back-ino':image.st_ino,'back-maj:min':f'{os.major(image.st_dev)}:{os.minor(image.st_dev)}'}
    if mutation=='token':mapping['back-file']='/task-'+'b'*32+'/backing.ext4'
    elif mutation=='inode':mapping['back-ino']+=1
    elif mutation=='device':mapping['back-maj:min']='255:255'
    monkeypatch.setattr(arena,'_associated',lambda **kwargs:[mapping])
    monkeypatch.setattr(arena,'_mount',lambda:pytest.fail('Invalid association reached mount inspection'))
    calls=[]
    def command(name,*args,**kwargs):
        calls.append((name,args))
        assert name=='blkid', 'Invalid association reached a destructive tool'
        assert args==('-p','-s','UUID','-o','value','/dev/loop8')
        return str(uuid4())
    monkeypatch.setattr(taskfs,'_call',command)
    with pytest.raises(taskfs.TaskFSCleanupError):arena.close()
    assert len(calls)==(1 if mutation=='uuid' else 0)
    assert arena.image.exists() and arena.state_path.exists()


def test_fresh_namespace_alias_recovers_unreceipted_loop_with_uuid_probe(tmp_path, monkeypatch):
    arena=_cleanup_model(tmp_path,monkeypatch)
    arena._state.update(stage='formatted',loop_device=None,loop_rdev=None);arena._write()
    image=arena.image.stat();attached={'value':True};calls=[]
    mapping={'name':'/dev/loop8','back-file':'/'+arena.folder.name+'/backing.ext4',
             'back-ino':image.st_ino,'back-maj:min':f'{os.major(image.st_dev)}:{os.minor(image.st_dev)}'}
    monkeypatch.setattr(arena,'_associated',lambda **kwargs:[mapping] if attached['value'] else [])
    monkeypatch.setattr(arena,'_mount',lambda:None)
    def command(name,*args,**kwargs):
        calls.append((name,args))
        if name=='blkid':return arena.filesystem_uuid
        assert (name,args)==('losetup',('--detach','/dev/loop8'))
        attached['value']=False
    monkeypatch.setattr(taskfs,'_call',command)
    arena.close()
    assert calls==[('blkid',('-p','-s','UUID','-o','value','/dev/loop8'))]*2+[
        ('losetup',('--detach','/dev/loop8'))]
    assert not arena.folder.exists()


def test_uuid_is_reprobed_before_detach_even_after_successful_unmount(tmp_path, monkeypatch):
    arena=_cleanup_model(tmp_path,monkeypatch);mounted={'value':True};calls=[]
    monkeypatch.setattr(arena,'_mount',lambda:
        {'source':'/dev/loop8','uuid':arena.filesystem_uuid,'fstype':'ext4'} if mounted['value'] else None)
    def command(name,*args,**kwargs):
        calls.append(name)
        if name=='blkid':return arena.filesystem_uuid if mounted['value'] else str(uuid4())
        assert name=='umount', 'Changed UUID reached loop detach'
        mounted['value']=False
    monkeypatch.setattr(taskfs,'_call',command)
    with pytest.raises(taskfs.TaskFSCleanupError):arena.close()
    assert calls==['blkid','umount','blkid']
    assert arena.image.exists() and arena.state_path.exists()


def test_failed_unmount_never_detaches_or_unlinks_backing(tmp_path, monkeypatch):
    arena = _cleanup_model(tmp_path,monkeypatch)
    monkeypatch.setattr(arena,'_mount',lambda:{'source':'/dev/loop8','uuid':arena.filesystem_uuid,'fstype':'ext4'})
    calls=[]
    def command(name,*args,**kwargs):
        calls.append(name)
        if name=='blkid':
            assert args==('-p','-s','UUID','-o','value','/dev/loop8')
            return arena.filesystem_uuid
        assert name=='umount'
        raise taskfs.TaskFSError('Synthetic busy mount')
    monkeypatch.setattr(taskfs,'_call',command)
    with pytest.raises(taskfs.TaskFSCleanupError):arena.close()
    assert calls==['blkid','umount'] and arena.image.exists() and arena.state_path.exists()


def test_detach_zero_with_remaining_association_is_not_cleanup_success(tmp_path, monkeypatch):
    clock = {'now': 0.0}
    monkeypatch.setattr(taskfs.time, 'monotonic', lambda: clock['now'])
    monkeypatch.setattr(taskfs.time, 'sleep', lambda delay: clock.update(now=clock['now'] + delay))
    arena = _cleanup_model(tmp_path,monkeypatch)
    monkeypatch.setattr(arena,'_mount',lambda:None)
    calls=[]
    monkeypatch.setattr(taskfs,'_call',lambda name,*args,**kwargs:
        calls.append((name,args)) or (arena.filesystem_uuid if name=='blkid' else ''))
    with pytest.raises(taskfs.TaskFSCleanupError):arena.close()
    assert calls.count(('losetup', ('--detach', '/dev/loop8'))) == 1
    assert all(name == 'blkid' or (name, args) == ('losetup', ('--detach', '/dev/loop8')) for name, args in calls)
    assert clock['now'] == pytest.approx(5.0)
    assert arena.image.exists() and arena.state_path.exists()


def test_directory_receipts_are_synced_before_physical_allocation(tmp_path, monkeypatch):
    class PlannedStop(Exception):pass
    monkeypatch.setattr(taskfs, '_private_namespace', lambda:'mnt:[private-test]')
    synced=[];original_sync=taskfs._sync
    monkeypatch.setattr(taskfs,'_sync',lambda path:synced.append(Path(path)) or original_sync(path))
    monkeypatch.setattr(taskfs.os,'fstatvfs',lambda fd:SimpleNamespace(f_bavail=32*1024**3//4096,f_frsize=4096))
    def allocate(*args):
        assert tmp_path in synced and tmp_path/'.workspace-registry' in synced
        assert tmp_path/('task-'+'a'*32) in synced
        raise PlannedStop()
    monkeypatch.setattr(taskfs.os,'posix_fallocate',allocate)
    def close(self):
        import shutil
        shutil.rmtree(self.folder);self._release_lease()
    monkeypatch.setattr(taskfs.TaskFilesystem,'close',close)
    with pytest.raises(PlannedStop):taskfs.TaskFilesystem.create(tmp_path,token='a'*32,extra_reserved_bytes=1024**3)


@pytest.mark.parametrize('size',[0,1])
def test_only_issued_exact_empty_creation_window_can_be_reclaimed(tmp_path, monkeypatch, size):
    from app.workspace_registry import WorkspaceRegistry
    arena=taskfs.TaskFilesystem(tmp_path,'a'*32)
    registry=WorkspaceRegistry(tmp_path)
    with registry.lease(arena.folder,'native'):
        arena.folder.mkdir(mode=0o700);arena.mount_root.mkdir(mode=0o700)
        arena._state={'version':1,'token':arena.token,'size_bytes':taskfs.DEFAULT_BYTES,'inode_limit':65536,
            'extra_reserved_bytes':1024**3,'filesystem_uuid':str(uuid4()),'image_identity':None,
            'loop_device':None,'loop_rdev':None,'namespace':'mnt:[private-test]','shm':None,'stage':'intent'}
        arena._write();arena.image.write_bytes(b'x'*size);arena.image.chmod(0o600)
        original_fstat=os.fstat;original_lstat=Path.lstat
        def root_owned(info):
            return SimpleNamespace(st_mode=info.st_mode,st_uid=0,st_nlink=info.st_nlink,st_size=info.st_size,
                st_blocks=info.st_blocks,st_dev=info.st_dev,st_ino=info.st_ino)
        def fstat(fd):
            info=original_fstat(fd)
            return root_owned(info) if os.readlink(f'/proc/self/fd/{fd}')==str(arena.image) else info
        def lstat(path):
            info=original_lstat(path)
            return root_owned(info) if path==arena.image else info
        monkeypatch.setattr(taskfs.os,'fstat',fstat);monkeypatch.setattr(Path,'lstat',lstat)
        monkeypatch.setattr(arena,'_associated',lambda **kwargs:[])
        monkeypatch.setattr(arena,'_mount',lambda:None)
        monkeypatch.setattr(taskfs,'_call',lambda *a,**k:pytest.fail('No format/attach/detach is needed for this creation window'))
        if size:
            with pytest.raises(taskfs.TaskFSCleanupError):arena.close()
            assert arena.image.exists() and arena.state_path.exists()
        else:
            arena.close();assert not arena.folder.exists()


def test_close_receipt_is_idempotent_for_exact_absent_token(tmp_path,monkeypatch,capsys):
    import sys
    monkeypatch.setattr(sys,'argv',['taskfs','close','--root',str(tmp_path),'--token','a'*32,
        '--extra-reserved-bytes',str(3*1024**3)])
    monkeypatch.setattr(taskfs,'_call',lambda *a,**k:pytest.fail('Absent token must not touch any device'))
    taskfs.main();assert json.loads(capsys.readouterr().out)=={'closed':True,'token':'a'*32}


def test_shm_receipt_precedes_mount_and_unmounted_intent_is_recoverable(tmp_path,monkeypatch):
    arena=state(tmp_path)
    class PlannedStop(Exception):pass
    def command(name,*args,**kwargs):
        assert name=='mount' and args[:2]==('-t','tmpfs')
        saved=json.loads(arena.state_path.read_text())['shm']
        assert saved['source']=='zoj-taskfs-'+arena.token+'-shm' and saved['inode_limit']==65536
        assert 'size=8384299008' in args[3]
        assert arena.shm.exists()
        raise PlannedStop()
    monkeypatch.setattr(taskfs,'_call',command)
    with pytest.raises(PlannedStop):arena.mount_shm(8384299008)
    monkeypatch.setattr(arena,'_mount_at',lambda path:None)
    arena._close_shm();assert arena._state['shm'] is None and not arena.shm.exists()


def test_changed_shared_ram_mount_is_preserved_without_unmount(tmp_path,monkeypatch):
    arena=state(tmp_path);arena.shm.mkdir()
    arena._state['shm']={'size_bytes':8384299008,'inode_limit':65536,
        'source':'zoj-taskfs-'+arena.token+'-shm','device':123};arena._write()
    monkeypatch.setattr(arena,'_mount_at',lambda path:{'source':'foreign-shm','fstype':'tmpfs','options':'rw,nodev,nosuid'})
    monkeypatch.setattr(taskfs,'_call',lambda *a,**k:pytest.fail('Foreign shared memory must not be unmounted'))
    with pytest.raises(taskfs.TaskFSIdentityError):arena._close_shm()
    assert arena.shm.exists() and arena.state_path.exists()


def test_allocation_reader_cannot_observe_half_deleted_state(tmp_path,monkeypatch):
    import threading
    arena=state(tmp_path)
    monkeypatch.setattr(arena,'_mount',lambda:None)
    half_deleted=threading.Event();finish_delete=threading.Event();reader_attempted=threading.Event();reader_done=threading.Event()
    original_unlink=Path.unlink
    def unlink(path,*args,**kwargs):
        result=original_unlink(path,*args,**kwargs)
        if path==arena.state_path:
            half_deleted.set()
            assert finish_delete.wait(3)
        return result
    monkeypatch.setattr(Path,'unlink',unlink)
    errors=[];totals=[]
    def close():
        try:arena.close()
        except Exception as error:errors.append(error)
    def read():
        reader_attempted.set()
        try:
            with taskfs._allocation_gate(arena.registry):totals.append(taskfs._extra_reservations(tmp_path))
        except Exception as error:errors.append(error)
        finally:reader_done.set()
    closer=threading.Thread(target=close,daemon=True);reader=threading.Thread(target=read,daemon=True)
    try:
        closer.start();assert half_deleted.wait(3)
        reader.start();assert reader_attempted.wait(1)
        assert not reader_done.wait(.05), 'Allocator observed an in-progress deletion'
    finally:
        finish_delete.set();closer.join(3);reader.join(3)
    assert not closer.is_alive() and not reader.is_alive()
    assert not errors and totals==[0]


def test_owner_lease_is_released_only_outside_allocation_gate(tmp_path,monkeypatch):
    import fcntl
    arena=state(tmp_path);monkeypatch.setattr(arena,'_mount',lambda:None)
    released=[]
    def release():
        with arena.registry._open_lock('allocation.lock') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            released.append(True)
    monkeypatch.setattr(arena,'_release_lease',release)
    arena.close();assert released==[True]


def test_recover_registry_gate_and_failed_creation_do_not_deadlock(tmp_path,monkeypatch):
    import threading
    from contextlib import contextmanager
    from app.workspace_registry import WorkspaceRegistry
    # One inactive old record forces sweep(registry gate)->close(allocation).
    old=state(tmp_path,'b'*32)
    with old.registry.lease(old.folder,'native'):pass
    allocating=threading.Event();recover_waiting=threading.Event();errors=[];results=[]
    original_gate=taskfs._allocation_gate
    @contextmanager
    def gate(registry):
        if threading.current_thread().name=='taskfs-recovery':recover_waiting.set()
        with original_gate(registry):yield
    monkeypatch.setattr(taskfs,'_allocation_gate',gate)
    monkeypatch.setattr(taskfs,'_private_namespace',lambda:'mnt:[private-test]')
    monkeypatch.setattr(taskfs.os,'fstatvfs',lambda fd:SimpleNamespace(f_bavail=32*1024**3//4096,f_frsize=4096))
    class PlannedStop(Exception):pass
    def allocate(*args):
        allocating.set();assert recover_waiting.wait(3)
        raise PlannedStop()
    monkeypatch.setattr(taskfs.os,'posix_fallocate',allocate)
    monkeypatch.setattr(taskfs.TaskFilesystem,'_image',lambda self:self.image.lstat())
    monkeypatch.setattr(taskfs.TaskFilesystem,'_associated',lambda self:[])
    monkeypatch.setattr(taskfs.TaskFilesystem,'_mount',lambda self:None)
    monkeypatch.setattr(taskfs,'_call',lambda *a,**k:pytest.fail('No privileged command needed in model'))
    def create():
        try:taskfs.TaskFilesystem.create(tmp_path,token='a'*32,extra_reserved_bytes=1024**3)
        except PlannedStop:results.append('expected-create-stop')
        except Exception as error:errors.append(error)
    def recover():
        try:results.append(taskfs.recover(tmp_path))
        except Exception as error:errors.append(error)
    creator=threading.Thread(target=create,daemon=True,name='taskfs-create')
    sweeper=threading.Thread(target=recover,daemon=True,name='taskfs-recovery')
    creator.start();assert allocating.wait(3);sweeper.start()
    creator.join(4);sweeper.join(4)
    assert not creator.is_alive() and not sweeper.is_alive()
    assert not errors and 'expected-create-stop' in results
    assert any(isinstance(r,dict) and r['removed']==1 and r['active']==1 for r in results)
    assert not list((tmp_path/'.workspace-registry').glob('*.json'))


def test_loop_find_attach_and_receipt_are_serialized_after_parallel_formats(tmp_path,monkeypatch):
    import threading,time,shutil
    from threading import Barrier,Lock
    formats=Barrier(2);guard=Lock();active={'find':0,'next':8};errors=[];arenas=[]
    monkeypatch.setattr(taskfs,'_private_namespace',lambda:'mnt:[private-test]')
    monkeypatch.setattr(taskfs.os,'fstatvfs',lambda fd:SimpleNamespace(f_bavail=32*1024**3//4096,f_frsize=4096))
    monkeypatch.setattr(taskfs.os,'posix_fallocate',lambda *a:None)
    monkeypatch.setattr(taskfs.TaskFilesystem,'_image',lambda self:SimpleNamespace(st_size=taskfs.DEFAULT_BYTES,st_blocks=taskfs.DEFAULT_BYTES//512))
    original_stat=Path.stat
    def stat_path(path,*args,**kwargs):
        if str(path).startswith('/dev/loop'):
            return SimpleNamespace(st_mode=stat.S_IFBLK,st_rdev=os.makedev(7,int(path.name.removeprefix('loop'))))
        return original_stat(path,*args,**kwargs)
    monkeypatch.setattr(Path,'stat',stat_path)
    monkeypatch.setattr(taskfs.TaskFilesystem,'_loop',lambda self:(self.device,self._state['loop_rdev']))
    monkeypatch.setattr(taskfs.TaskFilesystem,'verify',lambda self:self.status(verified=True))
    def command(name,*args,**kwargs):
        if name=='mkfs.ext4':formats.wait(timeout=3);return ''
        if name=='blkid':
            image=Path(args[-1]);return json.loads((image.parent/'state.json').read_text())['filesystem_uuid']
        if name=='losetup':
            assert args[:2]==('--find','--show')
            with guard:
                active['find']+=1
                if active['find']!=1:raise AssertionError('Concurrent free-loop selection')
                number=active['next'];active['next']+=1
            time.sleep(.03)
            with guard:active['find']-=1
            return '/dev/loop'+str(number)
        assert name=='mount';return ''
    monkeypatch.setattr(taskfs,'_call',command)
    def create(token):
        try:arenas.append(taskfs.TaskFilesystem.create(tmp_path,token=token,extra_reserved_bytes=1024**3))
        except Exception as error:errors.append(error)
    # Failure cleanup is a pure no-device model too.
    def close(self):
        if self.folder.exists():shutil.rmtree(self.folder)
        self._release_lease()
    monkeypatch.setattr(taskfs.TaskFilesystem,'close',close)
    threads=[threading.Thread(target=create,args=(letter*32,),daemon=True) for letter in ['a','b']]
    for thread in threads:thread.start()
    for thread in threads:thread.join(4)
    try:
        assert not any(t.is_alive() for t in threads)
        assert not errors and len(arenas)==2
        assert {a.device for a in arenas}=={'/dev/loop8','/dev/loop9'}
        assert all(a._state['stage']=='mounted' for a in arenas)
    finally:
        for arena in arenas:arena.close()


def test_detach_waits_for_transient_same_identity_association(tmp_path, monkeypatch):
    arena = _cleanup_model(tmp_path, monkeypatch)
    mapping = arena._associated()[0]
    detached = {'value': False, 'polls': 0}
    monkeypatch.setattr(arena, '_mount', lambda: None)
    def associated(**kwargs):
        if detached['value']:
            detached['polls'] += 1
            if detached['polls'] >= 3:
                return []
        return [mapping]
    monkeypatch.setattr(arena, '_associated', associated)
    def command(name, *args, **kwargs):
        if name == 'blkid':
            return arena.filesystem_uuid
        assert (name, args) == ('losetup', ('--detach', '/dev/loop8'))
        detached['value'] = True
        return ''
    monkeypatch.setattr(taskfs, '_call', command)
    arena.close()
    assert detached['polls'] == 3
    assert not arena.folder.exists()


@pytest.mark.parametrize('mutation', ['loop', 'inode', 'path', 'uuid', 'backing'])
def test_detach_wait_rejects_identity_drift_without_second_detach(tmp_path, monkeypatch, mutation):
    arena = _cleanup_model(tmp_path, monkeypatch)
    mapping = dict(arena._associated()[0]);detached = {'value': False};calls = []
    original_image = arena._image
    monkeypatch.setattr(arena, '_mount', lambda: None)
    def image():
        if detached['value'] and mutation == 'backing':
            raise taskfs.TaskFSIdentityError('TaskFS backing image identity changed')
        return original_image()
    monkeypatch.setattr(arena, '_image', image)
    def associated(**kwargs):
        value = dict(mapping)
        if detached['value']:
            if mutation == 'loop':value['name'] = '/dev/loop9'
            elif mutation == 'inode':value['back-ino'] += 1
            elif mutation == 'path':value['back-file'] = '/task-' + 'b'*32 + '/backing.ext4'
        return [value]
    monkeypatch.setattr(arena, '_associated', associated)
    def command(name, *args, **kwargs):
        calls.append((name, args))
        if name == 'blkid':
            return str(uuid4()) if detached['value'] and mutation == 'uuid' else arena.filesystem_uuid
        assert (name, args) == ('losetup', ('--detach', '/dev/loop8'))
        detached['value'] = True
        return ''
    monkeypatch.setattr(taskfs, '_call', command)
    with pytest.raises(taskfs.TaskFSCleanupError):arena.close()
    assert calls.count(('losetup', ('--detach', '/dev/loop8'))) == 1
    assert arena.image.exists() and arena.state_path.exists()


def test_detach_poll_queries_share_one_deadline(tmp_path, monkeypatch):
    arena = _cleanup_model(tmp_path, monkeypatch)
    mapping = arena._associated()[0];clock = {'now': 0.0};timeouts = []
    monkeypatch.setattr(taskfs.time, 'monotonic', lambda:clock['now'])
    monkeypatch.setattr(taskfs.time, 'sleep', lambda delay:clock.update(now=clock['now']+delay))
    def associated(**kwargs):
        timeouts.append(kwargs['timeout']);clock['now'] += min(.2, kwargs['timeout'])
        return [mapping]
    monkeypatch.setattr(arena, '_associated', associated)
    def command(name, *args, **kwargs):
        assert name == 'blkid'
        timeouts.append(kwargs['timeout']);clock['now'] += min(.2, kwargs['timeout'])
        return arena.filesystem_uuid
    monkeypatch.setattr(taskfs, '_call', command)
    with pytest.raises(taskfs.TaskFSIdentityError, match='detach remains unconfirmed'):
        arena._wait_for_detach('/dev/loop8', timeout=1)
    assert timeouts == sorted(timeouts, reverse=True)
    assert all(0 < value <= 1 for value in timeouts)
    assert clock['now'] == pytest.approx(1)
    assert arena.image.exists() and arena.state_path.exists()


@pytest.mark.parametrize('absence', [True, False])
def test_detach_probe_unconfigured_requires_fresh_absence(tmp_path, monkeypatch, absence):
    arena = _cleanup_model(tmp_path, monkeypatch)
    mapping = arena._associated()[0];reads = {'count':0};timeouts=[]
    def associated(**kwargs):
        reads['count'] += 1;timeouts.append(kwargs['timeout'])
        return [] if absence and reads['count'] > 1 else [mapping]
    monkeypatch.setattr(arena, '_associated', associated)
    def command(name, *args, **kwargs):
        assert name == 'blkid';timeouts.append(kwargs['timeout'])
        raise taskfs.TaskFSCommandError('blkid', 2)
    monkeypatch.setattr(taskfs, '_call', command)
    if absence:arena._wait_for_detach('/dev/loop8')
    else:
        with pytest.raises(taskfs.TaskFSCommandError, match='blkid exit=2'):
            arena._wait_for_detach('/dev/loop8')
    assert reads['count'] == 2
    assert timeouts == sorted(timeouts, reverse=True)
    assert arena.image.exists()  # Only close, after confirmed absence, may unlink.


@pytest.mark.parametrize('failure', ['timeout', 'oserror', 'other-exit', 'foreign', 'backing'])
def test_detach_probe_failure_never_masks_identity_or_other_errors(tmp_path, monkeypatch, failure):
    arena = _cleanup_model(tmp_path, monkeypatch)
    mapping = arena._associated()[0];reads={'count':0};images={'count':0}
    original_image=arena._image
    def associated(**kwargs):
        reads['count'] += 1
        if reads['count'] == 1:return [mapping]
        return [{**mapping,'name':'/dev/loop9'}] if failure == 'foreign' else []
    monkeypatch.setattr(arena, '_associated', associated)
    def image():
        images['count'] += 1
        if failure == 'backing' and images['count'] > 1:
            raise taskfs.TaskFSIdentityError('TaskFS backing image identity changed')
        return original_image()
    monkeypatch.setattr(arena, '_image', image)
    def command(name,*args,**kwargs):
        assert name == 'blkid'
        if failure == 'uuid':return str(uuid4())
        if failure == 'timeout':raise taskfs.TaskFSError('TaskFS command timed out: blkid')
        if failure == 'oserror':raise OSError('synthetic I/O failure')
        raise taskfs.TaskFSCommandError('blkid', 1 if failure == 'other-exit' else 2)
    monkeypatch.setattr(taskfs, '_call', command)
    with pytest.raises((taskfs.TaskFSError,OSError)):
        arena._wait_for_detach('/dev/loop8')
    assert reads['count'] == (2 if failure == 'foreign' else 1)
    assert arena.image.exists() and arena.state_path.exists()


def test_post_detach_uuid_reuse_succeeds_only_after_fresh_own_absence(tmp_path, monkeypatch):
    arena=_cleanup_model(tmp_path,monkeypatch);mapping=arena._associated()[0]
    reads=[];calls=[];foreign_uuid=str(uuid4())
    def associated(**kwargs):
        reads.append(kwargs['timeout']);return [mapping]if len(reads)==1 else []
    monkeypatch.setattr(arena,'_associated',associated)
    def command(name,*args,**kwargs):
        calls.append((name,args));assert name=='blkid';return foreign_uuid
    monkeypatch.setattr(taskfs,'_call',command)
    arena._wait_for_detach('/dev/loop8')
    assert len(reads)==2 and reads[1]<=reads[0]and arena.image.exists()
    assert calls==[('blkid',('-p','-s','UUID','-o','value','/dev/loop8'))]


def test_pre_detach_uuid_mismatch_remains_typed_and_fatal(tmp_path,monkeypatch):
    arena=_cleanup_model(tmp_path,monkeypatch);mapping=arena._associated()[0]
    monkeypatch.setattr(taskfs,'_call',lambda *a,**k:str(uuid4()))
    with pytest.raises(taskfs.TaskFSUUIDMismatch):
        arena._verify_loop_mapping(mapping,arena._image())
    assert arena.image.exists()


def test_uuid_reuse_with_own_association_remaining_is_fatal(tmp_path,monkeypatch):
    arena=_cleanup_model(tmp_path,monkeypatch);reads=[]
    original=arena._associated
    monkeypatch.setattr(arena,'_associated',lambda **kw:reads.append(kw)or original())
    monkeypatch.setattr(taskfs,'_call',lambda *a,**k:str(uuid4()))
    with pytest.raises(taskfs.TaskFSUUIDMismatch):arena._wait_for_detach('/dev/loop8')
    assert len(reads)==2 and arena.image.exists()


def test_trusted_error_chain_excludes_os_paths_and_bounds_messages():
    lower=OSError(5,'DO_NOT_ECHO_PRIVATE_PATH_OR_TOKEN')
    outer=taskfs.TaskFSCleanupError('x'*400);outer.__cause__=lower
    result=taskfs.trusted_error_chain(outer)
    assert result[0]['message']=='x'*240
    assert result[1]=={'type':'OSError','errno':5}
    assert 'DO_NOT_ECHO'not in json.dumps(result)


def test_helper_cli_retains_trusted_chain_without_raw_token(tmp_path):
    import subprocess,sys
    env={**os.environ,'PYTHONPATH':str(Path(taskfs.__file__).resolve().parents[1])}
    run=subprocess.run([sys.executable,'-m','app.taskfs','close','--root',str(tmp_path),
                        '--token','DO_NOT_ECHO/private-token','--extra-reserved-bytes',str(1024**3)],
                       capture_output=True,text=True,env=env,timeout=5)
    assert run.returncode==70
    diagnostic=json.loads(run.stderr)
    assert diagnostic['taskfs_error']=='infrastructure'
    assert diagnostic['causes'][0]['type']=='TaskFSIdentityError'
    assert diagnostic['causes'][0]['message']=='Invalid taskFS token'
    assert 'DO_NOT_ECHO'not in run.stderr+run.stdout
