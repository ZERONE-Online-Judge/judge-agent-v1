"""Real private receipts/FDs; mount state is modeled, never mounted here."""
from concurrent.futures import CancelledError
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app import native_taskfs_pool as poolmod, taskfs, taskfs_identity as kernel

SYSCALL_UNMOUNT = poolmod._normal_shm_unmount


@pytest.fixture
def live(tmp_path, monkeypatch):
    arena = poolmod.NativeKernelShmTaskFilesystem(tmp_path, uuid4().hex)
    arena.folder.mkdir(mode=0o700)
    arena.mount_root.mkdir(mode=0o700)
    arena._state = dict(version=1, token=arena.token, size_bytes=taskfs.DEFAULT_BYTES,
        inode_limit=taskfs.DEFAULT_INODES, extra_reserved_bytes=1024**3,
        filesystem_uuid=str(uuid4()), image_identity=None, loop_device=None, loop_rdev=None,
        namespace=os.readlink('/proc/self/ns/mnt'), shm=None, stage='mounted')
    arena._write()
    arena._live_shm_kernel_probes = True  # Only the modeled fresh-create boundary.
    model = SimpleNamespace(mounted=False, unmount='ok', extra={}, calls=[], bad_id=False,
                            dimensions=SimpleNamespace(f_blocks=256, f_frsize=4096, f_files=65536))
    base = kernel.mount_snapshot()
    mount_id, device = max(base) + 100, arena.folder.stat().st_dev
    def snapshot():
        entries = {key: dict(value) for key, value in base.items()}
        if model.mounted:
            row = dict(target=str(arena.shm), root='/', fstype='tmpfs',
                source=arena._state['shm']['source'], options='rw,nodev,nosuid',
                super_options='rw', **{'maj:min': f'{os.major(device)}:{os.minor(device)}'})
            row.update(model.extra)
            entries[mount_id] = row
            if model.extra.get('stacked'):
                entries[mount_id + 1] = dict(row)
        return entries
    text, vfs, path_vfs = Path.read_text, os.fstatvfs, os.statvfs
    def is_shm(fd):
        return os.readlink('/proc/self/fd/' + str(fd)) == str(arena.shm)
    def read(path, *args, **kwargs):
        if str(path).startswith('/proc/self/fdinfo/') and model.mounted and is_shm(int(path.name)):
            return f'mnt_id:\t{mount_id + (10 if model.bad_id else 0)}\n'
        return text(path, *args, **kwargs)
    def command(tool, *args, **kwargs):
        model.calls.append((tool, args, kwargs))
        if tool == 'findmnt':
            return json.dumps({'filesystems': [dict(source=arena._state['shm']['source'],
                fstype='tmpfs', target=str(arena.shm), options='rw,nodev,nosuid')]}) if model.mounted else None
        elif tool == 'mount':
            assert args[:2] == ('-t', 'tmpfs')
            model.mounted = True
        elif tool == 'umount':
            assert args == (arena.shm,)
            if model.unmount == 'busy':
                raise OSError(errno.EBUSY, 'modeled live reference')
            if model.unmount == 'ok': model.mounted = False
        else:
            raise AssertionError('Unexpected utility in live shm cycle: ' + tool)
    monkeypatch.setattr(kernel, 'mount_snapshot', snapshot)
    monkeypatch.setattr(Path, 'read_text', read)
    monkeypatch.setattr(os, 'fstatvfs', lambda fd: model.dimensions if model.mounted and is_shm(fd) else vfs(fd))
    monkeypatch.setattr(os, 'statvfs', lambda path: model.dimensions if model.mounted and Path(path) == arena.shm else path_vfs(path))
    monkeypatch.setattr(taskfs, '_call', command)
    monkeypatch.setattr(poolmod, '_call', command)
    def normal_unmount(path):
        try: command('umount', path)
        except OSError as error:
            raise poolmod.NativeShmUnmountError(error.errno, {}) from None
    monkeypatch.setattr(poolmod, '_normal_shm_unmount', normal_unmount)
    return arena, model


def test_live_cycle_preserves_seven_fsyncs_three_receipts_and_normal_umount(live, monkeypatch):
    arena, model = live
    sync, phases = os.fsync, []
    def counted(fd):
        phases.append(None if arena._state['shm'] is None else arena._state['shm']['device'])
        return sync(fd)
    monkeypatch.setattr(os, 'fsync', counted)
    baseline = len(os.listdir('/proc/self/fd'))
    for _ in range(8):
        start = len(phases)
        arena.mount_shm(1024**2)
        assert arena._state['shm']['device'] is not None
        arena._close_shm()
        assert len(phases) - start == 7
        assert arena._state['shm'] is None and not arena.shm.exists()
        assert json.loads(arena.state_path.read_text())['shm'] is None
    assert [row[0] for row in model.calls] == ['mount', 'umount'] * 8
    assert len(os.listdir('/proc/self/fd')) == baseline
    # Exact canonical lifecycle functions, not a second mount/cleanup engine.
    assert poolmod.NativeKernelShmTaskFilesystem.mount_shm is taskfs.TaskFilesystem.mount_shm
    assert poolmod.NativeKernelShmTaskFilesystem._write is taskfs.TaskFilesystem._write
    assert poolmod.NativeKernelShmTaskFilesystem._associated is taskfs.TaskFilesystem._associated


def test_normal_write_umount_order_matches_canonical_v1(live, monkeypatch):
    arena, model = live
    original, traces = arena._write, []
    def write():
        ram = arena._state['shm']
        traces.append(('write', 'C' if ram is None else 'I' if ram['device'] is None else 'A'))
        return original()
    command = taskfs._call
    def call(tool, *args, **kwargs):
        if tool != 'findmnt': traces.append((tool,))
        return command(tool, *args, **kwargs)
    monkeypatch.setattr(arena, '_write', write)
    monkeypatch.setattr(taskfs, '_call', call)
    monkeypatch.setattr(poolmod, '_call', call)
    original_umount = poolmod._normal_shm_unmount
    def normal_unmount(path):
        traces.append(('umount',))
        return original_umount(path)
    monkeypatch.setattr(poolmod, '_normal_shm_unmount', normal_unmount)
    def cycle(enabled):
        arena._live_shm_kernel_probes = enabled
        traces.clear()
        arena.mount_shm(1024**2)
        arena._close_shm()
        return list(traces)
    canonical = cycle(False)
    model.calls.clear()
    assert cycle(True) == canonical == [('write', 'I'), ('mount',), ('write', 'A'), ('umount',), ('write', 'C')]
    assert not any(tool == 'findmnt' for tool, _, _ in model.calls)


def test_only_successful_fresh_creation_enables_kernel_reads(tmp_path, monkeypatch):
    seen = []
    def create(cls, root, **kwargs):
        value = cls(root, 'a' * 32)
        seen.append(value._live_shm_kernel_probes)
        return value
    monkeypatch.setattr(taskfs.TaskFilesystem, 'create', classmethod(create))
    value = poolmod.NativeKernelShmTaskFilesystem.create(tmp_path, extra_reserved_bytes=1024**3)
    assert seen == [False] and value._live_shm_kernel_probes
    def fail(*args, **kwargs): raise CancelledError('modeled create cancellation')
    monkeypatch.setattr(taskfs.TaskFilesystem, 'create', fail)
    with pytest.raises(CancelledError): poolmod.NativeKernelShmTaskFilesystem.create(tmp_path)


def test_recovery_and_final_close_use_canonical_metadata(live, monkeypatch):
    arena, _ = live
    restored = poolmod.NativeKernelShmTaskFilesystem.from_state(arena.registry.root, arena.token)
    assert type(restored) is taskfs.TaskFilesystem and restored._state == arena._state
    canonical = []
    monkeypatch.setattr(taskfs.TaskFilesystem, 'close', lambda self: canonical.append(self._live_shm_kernel_probes))
    arena.close()
    assert canonical == [False]
    with pytest.raises(taskfs.TaskFSIdentityError): arena._kernel_shm_mount()


def test_non_shm_queries_and_unenabled_objects_keep_canonical_dispatch(tmp_path, monkeypatch):
    arena = poolmod.NativeKernelShmTaskFilesystem(tmp_path, 'b' * 32)
    calls = []
    monkeypatch.setattr(taskfs.TaskFilesystem, '_mount_at', lambda self, path: calls.append(path))
    arena._mount_at(arena.shm)
    arena._live_shm_kernel_probes = True
    arena._mount_at(arena.mount_root)
    assert calls == [arena.shm, arena.mount_root]


def test_no_shm_receipt_keeps_canonical_close_branch(tmp_path, monkeypatch):
    arena = poolmod.NativeKernelShmTaskFilesystem(tmp_path, 'c' * 32)
    arena._state = {'shm': None}
    arena._live_shm_kernel_probes = True
    calls = []
    monkeypatch.setattr(taskfs.TaskFilesystem, '_close_shm', lambda self: calls.append(self))
    arena._close_shm()
    assert calls == [arena]


@pytest.mark.parametrize('fault', ['source', 'fstype', 'device', 'readonly', 'bind', 'nosuid', 'nodev',
                                 'stacked', 'unknown_id', 'bytes', 'inodes'])
def test_kernel_shm_identity_fault_is_not_mount_absence(live, fault):
    arena, model = live
    arena.mount_shm(1024**2)
    changes = dict(source={'source': 'foreign'}, fstype={'fstype': 'ext4'}, device={'maj:min': '7:99999'},
                   readonly={'options': 'ro,nodev,nosuid'}, bind={'root': '/subdirectory'},
                   nosuid={'options': 'rw,nodev'}, nodev={'options': 'rw,nosuid'}, stacked={'stacked': True})
    model.extra.update(changes.get(fault, {}))
    if fault == 'unknown_id': model.bad_id = True
    if fault == 'bytes': model.dimensions.f_blocks = 257
    if fault == 'inodes': model.dimensions.f_files = taskfs.DEFAULT_INODES + 1
    before = arena.state_path.read_bytes()
    with pytest.raises(taskfs.TaskFSIdentityError): arena._close_shm()
    assert model.mounted and arena._state['shm'] is not None
    assert arena.state_path.read_bytes() == before and not any(row[0] == 'umount' for row in model.calls)


@pytest.mark.parametrize('fault', ['namespace', 'symlink', 'missing'])
def test_path_and_namespace_uncertainty_preserve_receipt(live, monkeypatch, fault):
    arena, model = live
    arena.mount_shm(1024**2)
    if fault == 'namespace':
        readlink = os.readlink
        monkeypatch.setattr(os, 'readlink', lambda path: 'mnt:[foreign]' if path == '/proc/thread-self/ns/mnt' else readlink(path))
    else:
        arena.shm.rmdir()
        if fault == 'symlink': arena.shm.symlink_to(arena.mount_root, target_is_directory=True)
    before = arena.state_path.read_bytes()
    with pytest.raises(taskfs.TaskFSIdentityError): arena._close_shm()
    assert model.mounted and arena.state_path.read_bytes() == before


@pytest.mark.parametrize('unmount', ['busy', 'unconfirmed'])
def test_normal_umount_busy_or_remaining_mount_never_records_cleared_state(live, unmount):
    arena, model = live
    arena.mount_shm(1024**2)
    model.unmount = unmount
    before = arena.state_path.read_bytes()
    with pytest.raises((poolmod.NativeShmUnmountError, taskfs.TaskFSIdentityError)): arena._close_shm()
    assert model.mounted and arena._state['shm'] is not None and arena.state_path.read_bytes() == before


def test_namespace_change_during_snapshot_is_rejected(live, monkeypatch):
    arena, model = live
    arena.mount_shm(1024**2)
    readlink, snapshot = os.readlink, kernel.mount_snapshot
    changed = [False]
    def raced():
        value = snapshot()
        changed[0] = True
        return value
    monkeypatch.setattr(kernel, 'mount_snapshot', raced)
    monkeypatch.setattr(os, 'readlink', lambda path: 'mnt:[foreign]' if changed[0] and path == '/proc/thread-self/ns/mnt' else readlink(path))
    with pytest.raises(taskfs.TaskFSIdentityError): arena._verify_shm()


def test_bare_parent_bind_is_accepted_only_after_normal_umount(live):
    arena, model = live
    arena.mount_shm(1024**2)
    model.mounted = False  # Model the canonical successful umount boundary.
    assert arena._mount_at(arena.shm) is None
    # The bare path still must exist and match the containing FD/mount ID.
    arena.shm.rmdir()
    with pytest.raises(taskfs.TaskFSIdentityError): arena._mount_at(arena.shm)


@pytest.mark.parametrize('number', [errno.EBUSY, errno.EPERM, errno.EIO])
def test_direct_normal_unmount_captures_errno_once_before_diagnostics(live, monkeypatch, number):
    arena, model = live
    arena.mount_shm(1024**2)
    original = arena.state_path.read_bytes()
    baseline = len(os.listdir('/proc/self/fd'))
    calls = []
    def syscall(arguments, **kwargs):
        assert not any(os.readlink('/proc/self/fd/'+name) == str(arena.shm)
                       for name in os.listdir('/proc/self/fd')
                       if Path('/proc/self/fd/'+name).exists())
        calls.append((arguments, kwargs))
        return SimpleNamespace(returncode=0, stdout=f'{number}\n'.encode(), stderr=b'')
    def diagnostics(path, before):
        return {'owned_fd_device_refs': 2, 'owned_process_scan_complete': False}
    monkeypatch.setattr(poolmod, 'verify_flush_helper', lambda path:None)
    monkeypatch.setattr(poolmod.subprocess, 'run', syscall)
    monkeypatch.setattr(poolmod, '_normal_shm_unmount', SYSCALL_UNMOUNT)
    monkeypatch.setattr(poolmod, '_shm_failure_diagnostics', diagnostics)
    with pytest.raises(poolmod.NativeShmUnmountError) as caught:
        arena._close_shm()
    assert caught.value.errno == number
    assert caught.value.diagnostics == {'owned_fd_device_refs': 2, 'owned_process_scan_complete': False}
    assert calls == [([str(poolmod.FLUSH_HELPER),'--umount-shm',str(arena.shm)],
                      dict(capture_output=True,timeout=15,check=False))]
    assert model.mounted and arena.state_path.read_bytes() == original
    assert len(os.listdir('/proc/self/fd')) == baseline


def test_direct_success_preserves_cleared_receipt_and_fd_count(live, monkeypatch):
    arena, model = live
    arena.mount_shm(1024**2)
    baseline = len(os.listdir('/proc/self/fd'))
    calls = []
    def syscall(arguments, **kwargs):
        calls.append((arguments, kwargs)); model.mounted = False
        return SimpleNamespace(returncode=0, stdout=b'0\n', stderr=b'')
    monkeypatch.setattr(poolmod, 'verify_flush_helper', lambda path:None)
    monkeypatch.setattr(poolmod.subprocess, 'run', syscall)
    monkeypatch.setattr(poolmod,'_shm_failure_diagnostics',lambda *args:pytest.fail('Success must not scan processes'))
    monkeypatch.setattr(poolmod, '_normal_shm_unmount', SYSCALL_UNMOUNT)
    arena._close_shm()
    assert calls == [([str(poolmod.FLUSH_HELPER),'--umount-shm',str(arena.shm)],
                      dict(capture_output=True,timeout=15,check=False))]
    assert arena._state['shm'] is None and not arena.shm.exists()
    assert json.loads(arena.state_path.read_text())['shm'] is None
    assert len(os.listdir('/proc/self/fd')) == baseline


@pytest.mark.parametrize('key', ['mount_id', 'device', 'path_inode', 'mount_namespace'])
def test_identity_change_between_probes_prevents_syscall(live, monkeypatch, key):
    arena, model = live
    arena.mount_shm(1024**2)
    original, identity = arena.state_path.read_bytes(), poolmod._shm_fd_identity
    calls, probes = [], []
    def changed(path):
        value = identity(path)
        if probes: value[key] += 1
        probes.append(value)
        return value
    monkeypatch.setattr(poolmod, '_shm_fd_identity', changed)
    monkeypatch.setattr(poolmod, '_normal_shm_unmount', lambda path: calls.append(path))
    with pytest.raises(taskfs.TaskFSIdentityError): arena._close_shm()
    assert not calls and model.mounted and arena.state_path.read_bytes() == original


def test_probe_close_error_is_not_retried_or_followed_by_unmount(live, monkeypatch):
    arena, model = live
    arena.mount_shm(1024**2)
    original, close, closed, calls = arena.state_path.read_bytes(), os.close, [], []
    identity, probing = poolmod._shm_fd_identity, [False]
    baseline = len(os.listdir('/proc/self/fd'))
    def ambiguous(descriptor):
        selected = probing[0] and not closed and os.readlink(f'/proc/self/fd/{descriptor}') == str(arena.shm)
        close(descriptor)
        if selected:
            closed.append(descriptor)
            raise OSError(errno.EIO, 'Modeled already-closed FD error')
    monkeypatch.setattr(os, 'close', ambiguous)
    def probe(path):
        probing[0] = True
        try:return identity(path)
        finally:probing[0] = False
    monkeypatch.setattr(poolmod, '_shm_fd_identity', probe)
    monkeypatch.setattr(poolmod, '_normal_shm_unmount', lambda path: calls.append(path))
    with pytest.raises(OSError): arena._close_shm()
    assert len(closed) == 1 and not calls
    assert model.mounted and arena.state_path.read_bytes() == original
    assert len(os.listdir('/proc/self/fd')) == baseline


def test_diagnostic_failure_does_not_replace_original_errno(live, monkeypatch):
    arena, model = live
    arena.mount_shm(1024**2)
    def fail(path): raise poolmod.NativeShmUnmountError(errno.EBUSY, {})
    def diagnostic(*args): raise RuntimeError('Private diagnostic detail must not escape')
    monkeypatch.setattr(poolmod, '_normal_shm_unmount', fail)
    monkeypatch.setattr(poolmod, '_shm_failure_diagnostics', diagnostic)
    with pytest.raises(poolmod.NativeShmUnmountError) as caught: arena._close_shm()
    assert caught.value.errno == errno.EBUSY
    assert caught.value.diagnostics == {'diagnostic_failed': True, 'kernel_reference_absence_proven': False}


@pytest.fixture
def process_model(monkeypatch):
    before = dict(mount_id=42, device=os.makedev(0,2), path_inode=3, mount_namespace=4, pid_namespace=5)
    state = SimpleNamespace(race=False, fail=False, observed=0, nested=False)
    real_stat = os.stat
    @contextmanager
    def scan(path):
        path = str(path)
        if path == '/proc': rows = [SimpleNamespace(name=str(pid)) for pid in (10,11,12)]
        elif path == '/proc/11/fd': rows = [SimpleNamespace(name='4',path='/proc/11/fd/4')]
        elif path in ('/proc/10/fd','/proc/12/fd'): rows = []
        else: raise AssertionError('Unexpected process scan')
        yield iter(rows)
    def stat_path(path,*args,**kwargs):
        path = str(path)
        if path.startswith('/proc/'):
            if state.fail: raise PermissionError('Modeled inaccessible process')
            return SimpleNamespace(st_ino=6 if state.nested and path=='/proc/11/ns/pid' else 5,
                st_dev=before['device'] if path.endswith('/fd/4') else os.makedev(0,9))
        return real_stat(path,*args,**kwargs)
    def stamp(path):
        pid=int(path.name);state.observed+=1
        return (10 if pid==11 else 1, pid+100 if not state.race or state.observed<3 else pid+101)
    def text(path,maximum):
        if path.name=='maps': return b'1000-2000 rw-p 00000000 00:02 7 /private-not-output\n'
        return b'mnt_id:\t42\n'
    monkeypatch.setattr(poolmod,'_shm_fd_identity',lambda path:dict(before))
    monkeypatch.setattr(poolmod,'_proc_text',text)
    monkeypatch.setattr(poolmod,'_process_stamp',stamp)
    monkeypatch.setattr(os,'scandir',scan)
    monkeypatch.setattr(os,'stat',stat_path)
    monkeypatch.setattr(os,'getpid',lambda:10)
    return before,state


def test_process_diagnostics_are_counts_only_and_not_absence_proof(process_model):
    before,_=process_model
    value=poolmod._shm_failure_diagnostics(Path('/private-shm'),before)
    assert value['post_identity_complete'] and value['post_path_same'] and value['post_mount_same']
    assert value['owned_process_scan_complete']
    assert (value['owned_processes_observed'],value['other_processes_observed'])==(2,1)
    assert value['owned_fd_device_refs']==value['owned_fd_mount_refs']==1
    assert value['owned_mmap_refs']==2 and value['other_device_refs']==1
    assert value['kernel_reference_absence_proven'] is False
    assert set(value)<=poolmod._SHM_DIAGNOSTIC_FIELDS
    assert all(type(item) in (int,bool) for item in value.values())


def test_nested_pid_namespace_child_is_still_in_owned_subtree(process_model):
    before,state=process_model
    state.nested=True
    value=poolmod._shm_failure_diagnostics(Path('/private-shm'),before)
    assert value['owned_process_scan_complete']
    assert value['owned_processes_observed']==2 and value['other_pid_namespace_processes']==1
    assert value['owned_fd_device_refs']==value['owned_fd_mount_refs']==1


@pytest.mark.parametrize('failure',['race','permission','deadline'])
def test_incomplete_process_observation_never_claims_reference_absence(process_model,monkeypatch,failure):
    before,state=process_model
    if failure=='race':state.race=True
    if failure=='permission':state.fail=True
    if failure=='deadline':
        clock=iter((0,1,2))
        monkeypatch.setattr(poolmod.time,'monotonic',lambda:next(clock))
    value=poolmod._shm_failure_diagnostics(Path('/private-shm'),before)
    assert not value['owned_process_scan_complete']
    assert value['kernel_reference_absence_proven'] is False


def test_pool_error_log_filters_diagnostic_keys_and_values(tmp_path,monkeypatch,capsys):
    monkeypatch.setattr(poolmod,'quarantine',lambda reason:None)
    error=poolmod.NativeShmUnmountError(errno.EBUSY,{
        'owned_fd_device_refs':2,'post_path_same':True,
        'raw_env':'private','elapsed_ms':'private','pre_device':-1,
        'pre_mount_id':2**80})
    pool=poolmod.NativeTaskFSPool(tmp_path)
    with pytest.raises(poolmod.WorkerUnhealthyError):pool._fatal('native_taskfs_pool_reset_unconfirmed',error)
    body=json.loads(capsys.readouterr().out.split('cause=',1)[1])
    assert body['causes'][0]['errno']==errno.EBUSY
    assert body['causes'][0]['shm_unmount']=={'owned_fd_device_refs':2,'post_path_same':True}
    assert 'private' not in json.dumps(body)


@pytest.mark.parametrize('returncode,body',[(1,b'0\n'),(0,b''),(0,b'0'),(0,b'00\n'),
    (0,b'-1\n'),(0,b'+1\n'),(0,b'1 \n'),(0,b'4096\n'),(0,b'0\n0\n'),(0,b'private')])
def test_invalid_c_response_is_unknown_and_not_success(monkeypatch,returncode,body):
    calls=[]
    monkeypatch.setattr(poolmod,'verify_flush_helper',lambda path:None)
    monkeypatch.setattr(poolmod.subprocess,'run',lambda *a,**k:
        calls.append((a,k)) or SimpleNamespace(returncode=returncode,stdout=body,stderr=b'private path'))
    with pytest.raises(poolmod.NativeShmUnmountError) as caught:SYSCALL_UNMOUNT(Path('/trusted/shm'))
    assert len(calls)==1 and caught.value.errno is None
    assert caught.value.diagnostics=={'helper_failed':True}
    assert 'private' not in str(caught.value)


@pytest.mark.parametrize('failure',['timeout','spawn'])
def test_c_helper_timeout_or_spawn_failure_retains_unknown_errno(monkeypatch,failure):
    calls=[]
    monkeypatch.setattr(poolmod,'verify_flush_helper',lambda path:None)
    def run(*args,**kwargs):
        calls.append((args,kwargs))
        if failure=='timeout':raise poolmod.subprocess.TimeoutExpired('private args',15)
        raise OSError(errno.EIO,'Private spawn failure')
    monkeypatch.setattr(poolmod.subprocess,'run',run)
    with pytest.raises(poolmod.NativeShmUnmountError) as caught:SYSCALL_UNMOUNT(Path('/trusted/shm'))
    assert len(calls)==1 and caught.value.errno is None
    assert caught.value.diagnostics=={('helper_timed_out' if failure=='timeout' else 'helper_failed'):True}
    assert 'private' not in str(caught.value).lower()


@pytest.mark.parametrize('path',['relative/shm','/trusted/\0shm','/'+'a'*4096])
def test_invalid_parent_path_prevents_child(monkeypatch,path):
    monkeypatch.setattr(poolmod,'verify_flush_helper',lambda path:pytest.fail('No verification after invalid path'))
    monkeypatch.setattr(poolmod.subprocess,'run',lambda *a,**k:pytest.fail('No child for invalid path'))
    with pytest.raises(taskfs.TaskFSIdentityError):SYSCALL_UNMOUNT(path)


def test_c_helper_verification_precedes_spawn(monkeypatch):
    def fail(path):raise RuntimeError('Untrusted helper')
    monkeypatch.setattr(poolmod,'verify_flush_helper',fail)
    monkeypatch.setattr(poolmod.subprocess,'run',lambda *a,**k:pytest.fail('No unverified helper'))
    with pytest.raises(RuntimeError,match='Untrusted helper'):SYSCALL_UNMOUNT(Path('/trusted/shm'))
