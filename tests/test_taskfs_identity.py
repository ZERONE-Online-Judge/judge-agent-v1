import os
from pathlib import Path
import stat
from types import SimpleNamespace
from uuid import UUID

import pytest

from app import taskfs_identity as kernel


def test_mountinfo_escaped_paths_and_flags_are_preserved():
    text = "31 20 7:3 / /task\\040space rw,nosuid,nodev shared:5 - ext4 /dev/loop3 rw\n"
    value = kernel.mount_snapshot(text)[31]
    assert value['target'] == '/task space'
    assert value['source'] == '/dev/loop3'
    assert {'rw', 'nodev', 'nosuid'} <= set(value['options'].split(','))
    assert value['maj:min'] == '7:3'


@pytest.mark.parametrize('text', [
    '31 20 7:3 / /task rw - ext4 /dev/loop3\n',
    '31 20 7:3 / /task\\777 rw - ext4 /dev/loop3 rw\n',
    '31 20 wrong / /task rw - ext4 /dev/loop3 rw\n',
    '31 20 7:3 / /task rw - ext4 /dev/loop3 rw\n' * 2,
])
def test_invalid_or_ambiguous_mountinfo_fails_closed(text):
    with pytest.raises(kernel.KernelProbeError):
        kernel.mount_snapshot(text)


@pytest.mark.parametrize('root,flags,super_flags', [
    ('/subdirectory', 'rw,nodev,nosuid', 'rw'),
    ('/', 'ro,nodev,nosuid', 'rw'),
    ('/', 'rw,nodev', 'rw,nosuid'),
])
def test_mount_policy_rejects_subdirectory_bind_or_unsafe_vfs_flags(root, flags, super_flags):
    row = kernel.mount_snapshot(f'31 20 7:3 {root} /task {flags} - ext4 /dev/loop3 {super_flags}\n')[31]
    with pytest.raises(kernel.KernelProbeError):
        kernel.require_writable_root(row)


def test_mount_policy_accepts_exact_complete_writable_arena():
    row = kernel.mount_snapshot('31 20 7:3 / /task rw,nodev,nosuid - ext4 /dev/loop3 rw\n')[31]
    kernel.require_writable_root(row)


def test_mount_probe_binds_actual_opened_mount_id_and_device(tmp_path):
    entries = kernel.mount_snapshot()
    root = kernel.mount_at(Path('/'), entries)
    assert root is not None and root['target'] == '/'
    assert root['device'] == Path('/').stat().st_dev
    assert kernel.mount_at(tmp_path, entries) is None
    # A symlink must never substitute a mount root.
    link = tmp_path / 'link'
    link.symlink_to('/')
    with pytest.raises(OSError):
        kernel.mount_at(link, entries)
    altered = {key: dict(value) for key, value in entries.items()}
    for value in altered.values():
        if value['target'] == '/':
            value['maj:min'] = '7:999999'
    with pytest.raises(kernel.KernelProbeError):
        kernel.mount_at(Path('/'), altered)


def test_superblock_probe_requires_exact_device_magic_and_identity(tmp_path, monkeypatch):
    # Explicit block-device metadata double around a regular private fixture.
    source = tmp_path / 'block-fixture'
    data = bytearray(2048)
    data[1024 + 56:1024 + 58] = b'\x53\xef'
    expected = UUID('71ec61ad-a089-49bb-99ab-95299ccb87a3')
    data[1024 + 104:1024 + 120] = expected.bytes
    source.write_bytes(data)
    actual = source.stat()
    rdev = os.makedev(7, 3)
    fake = SimpleNamespace(st_mode=stat.S_IFBLK | 0o600, st_rdev=rdev,
                           st_dev=actual.st_dev, st_ino=actual.st_ino)
    fstat, lstat = os.fstat, Path.lstat
    monkeypatch.setattr(kernel.os, 'fstat', lambda fd: fake)
    monkeypatch.setattr(Path, 'lstat', lambda path, *a, **kw: fake if path == source else lstat(path, *a, **kw))
    assert kernel.ext4_uuid(source, rdev) == str(expected)
    with pytest.raises(kernel.KernelProbeError):
        kernel.ext4_uuid(source, os.makedev(7, 4))
    data[1024 + 56:1024 + 58] = b'\0\0'
    source.write_bytes(data)
    with pytest.raises(kernel.KernelProbeError):
        kernel.ext4_uuid(source, rdev)
    monkeypatch.setattr(kernel.os, 'fstat', fstat)


def test_regular_file_cannot_impersonate_loop_device(tmp_path):
    source = tmp_path / 'regular'
    source.write_bytes(b'\0' * 2048)
    with pytest.raises(kernel.KernelProbeError):
        kernel.ext4_uuid(source, os.makedev(7, 3))


def test_native_adapter_keeps_canonical_setup_and_cleanup(monkeypatch):
    calls = []
    class Canonical:
        _state = {'shm': None}
        def mount_shm(self, size):
            calls.append(('shm', size))
        def close(self):
            calls.append(('close',))
    base = Canonical()
    monkeypatch.setattr(kernel, 'verify_live', lambda arena: calls.append(('verify', arena)))
    native = kernel.KernelVerifiedTaskFilesystem(base)
    assert native._state is base._state
    native.verify()
    native.mount_shm(128)
    native.close()
    assert calls == [('verify', base), ('shm', 128), ('close',)]


def test_strict_bare_absence_accepts_containing_volume_bind_without_whole_root(tmp_path):
    entries=kernel.mount_snapshot()
    assert kernel.mount_at(tmp_path,entries,strict_absence=True) is None
    # Parent anonymous volumes can be bind roots of subdirectories. The root
    # policy is for a mounted tmpfs, not for an unmounted bare directory.
    altered={k:{**v,'root':'/volume-subdirectory'} for k,v in entries.items()}
    assert kernel.mount_at(tmp_path,altered,strict_absence=True) is None


def test_strict_unknown_fd_mount_id_never_means_absence(tmp_path):
    # Preserve the existing default helper behavior, while strict native shm
    # callers treat a snapshot/open race as unconfirmed.
    assert kernel.mount_at(tmp_path,{}) is None
    with pytest.raises(kernel.KernelProbeError):kernel.mount_at(tmp_path,{},strict_absence=True)


@pytest.mark.parametrize('fault',['exact-target','stacked-target','wrong-parent','wrong-device'])
def test_strict_parent_and_snapshot_ambiguities_are_rejected(tmp_path,monkeypatch,fault):
    entries={k:dict(v) for k,v in kernel.mount_snapshot().items()}
    descriptor=os.open(tmp_path,os.O_RDONLY|os.O_DIRECTORY)
    try:
        text=Path('/proc/self/fdinfo/'+str(descriptor)).read_text()
        mount_id=int(next(row.split()[1] for row in text.splitlines() if row.startswith('mnt_id:')))
    finally:os.close(descriptor)
    if fault=='wrong-parent':entries[mount_id]['target']=str(tmp_path)+'-not-an-ancestor'
    elif fault=='wrong-device':entries[mount_id]['maj:min']='7:999999'
    else:
        entries[max(entries)+1]={**entries[mount_id],'target':str(tmp_path)}
        if fault=='stacked-target':entries[max(entries)+1]={**entries[mount_id],'target':str(tmp_path)}
    with pytest.raises(kernel.KernelProbeError):kernel.mount_at(tmp_path,entries,strict_absence=True)


@pytest.mark.parametrize('fault',['missing','symlink','changed-inode','changed-fd'])
def test_strict_absence_requires_the_final_same_directory_and_FD(tmp_path,monkeypatch,fault):
    entries=kernel.mount_snapshot();path=tmp_path/'bare';path.mkdir()
    if fault=='missing':path.rmdir()
    elif fault=='symlink':path.rmdir();path.symlink_to(tmp_path,target_is_directory=True)
    elif fault=='changed-inode':
        original=Path.lstat
        def changed(p,*args,**kwargs):
            if p==path:
                p.rename(tmp_path/'old-bare');p.mkdir()
            return original(p,*args,**kwargs)
        monkeypatch.setattr(Path,'lstat',changed)
    else:
        original=os.fstat;calls=[];pinned=path.stat()
        def changed(fd):
            value=original(fd)
            if (value.st_dev,value.st_ino)==(pinned.st_dev,pinned.st_ino):
                calls.append(fd)
                if len(calls)>1:
                    return os.stat_result((value.st_mode,value.st_ino+1,*value[2:]))
            return value
        monkeypatch.setattr(os,'fstat',changed)
    with pytest.raises((kernel.KernelProbeError,OSError)):
        kernel.mount_at(path,entries,strict_absence=True)


def test_strict_same_inode_bind_race_is_not_mount_absence(tmp_path,monkeypatch):
    entries=kernel.mount_snapshot();original=Path.read_text;seen=[]
    def changed(path,*args,**kwargs):
        value=original(path,*args,**kwargs)
        if str(path).startswith('/proc/self/fdinfo/'):
            seen.append(path)
            if len(seen)>1:
                import re
                value=re.sub(r'(?m)^mnt_id:\s*[0-9]+', 'mnt_id:\t999999999', value)
        return value
    monkeypatch.setattr(Path,'read_text',changed)
    with pytest.raises(kernel.KernelProbeError):kernel.mount_at(tmp_path,entries,strict_absence=True)


def test_default_mount_query_keeps_the_dev11_function_AST():
    import ast,hashlib,inspect
    tree=ast.parse(inspect.getsource(kernel.mount_at))
    class WithoutOptIn(ast.NodeTransformer):
        def visit_If(self,node):
            if isinstance(node.test,ast.Name) and node.test.id=='strict_absence':return None
            return self.generic_visit(node)
    node=WithoutOptIn().visit(tree).body[0]
    assert [arg.arg for arg in node.args.kwonlyargs]==['strict_absence']
    node.args.kwonlyargs=[];node.args.kw_defaults=[]
    assert hashlib.sha256(ast.dump(node,include_attributes=False).encode()).hexdigest()==\
        'a4186bda538dcd5623af40a65a1182cc1d7e17adb85b14bb193b1a33d0521082'
