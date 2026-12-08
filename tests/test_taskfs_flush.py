"""Actual trusted child ABI/FD/syscall tests, no mounts, agents or live jobs."""
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile

import pytest

from app import native_taskfs_pool, runtime_policy, taskfs_flush


@pytest.fixture(scope='module')
def helper(tmp_path_factory):
    compiler = shutil.which('gcc')
    if compiler is None:
        pytest.skip('C compiler unavailable')
    folder = tmp_path_factory.mktemp('trusted-flush-child')
    binary = folder / 'zoj-taskfs-flush'
    subprocess.run([compiler, '-O2', '-std=c11', '-Wall', '-Wextra', '-Werror',
                    '-fPIE', '-pie', '-Wl,-z,relro,-z,now',
                    str(Path(taskfs_flush.__file__).with_suffix('.c')),
                    '-o', str(binary)], check=True, capture_output=True, timeout=30)
    binary.chmod(0o755)
    return binary


def identity(binary):
    return dict(schema=taskfs_flush.SCHEMA,
                source_sha256=hashlib.sha256(Path(taskfs_flush.__file__).with_suffix('.c').read_bytes()).hexdigest(),
                binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest())


@pytest.fixture
def installed(helper, tmp_path, monkeypatch):
    binary = tmp_path / 'zoj-taskfs-flush'
    shutil.copyfile(helper, binary); binary.chmod(0o755)
    receipt = binary.with_suffix('.json')
    receipt.write_text(json.dumps(identity(binary))); receipt.chmod(0o644)
    # Files are built by the unprivileged test runner. Simulate only their UID;
    # all actual inode types, modes, links, reads and descriptors remain real.
    original = os.fstat
    def root_owned(fd):
        values = list(original(fd)); values[4] = 0
        return os.stat_result(values)
    monkeypatch.setattr(taskfs_flush.os, 'fstat', root_owned)
    return binary, receipt


def run(binary, args=(), **kwargs):
    result = subprocess.run([str(binary), *map(str,args)], capture_output=True, timeout=3, **kwargs)
    assert result.stdout == result.stderr == b''
    return result.returncode


@pytest.mark.parametrize('args', [(), ('',), ('-1',), ('+3',), (' 3',), ('3x',),
                                      ('0',), ('1',), ('2',), ('2147483648',), ('3','4')])
def test_child_rejects_invalid_descriptor_arguments_silently(helper, args):
    assert run(helper, args) == 64


def test_child_accepts_an_inherited_unlinked_regular_file(helper):
    with tempfile.TemporaryFile() as stream:
        stream.write(b'owned finite backing fd'); stream.flush()
        descriptor = stream.fileno()
        before = os.fstat(descriptor)
        assert before.st_nlink == 0
        assert run(helper, (descriptor,), pass_fds=(descriptor,)) == 0
        after = os.fstat(descriptor)
        assert (before.st_dev,before.st_ino,before.st_size) == (after.st_dev,after.st_ino,after.st_size)
        stream.seek(0); assert stream.read() == b'owned finite backing fd'
        # subprocess closes its copy, not the supervisor's retained descriptor.
        assert not stream.closed


def test_child_accepts_the_supervisors_readonly_backing_fd(helper, tmp_path):
    image=tmp_path/'backing.ext4';image.write_bytes(b'verified owned backing')
    descriptor=os.open(image,os.O_RDONLY|os.O_NOFOLLOW)
    try:
        assert run(helper,(descriptor,),pass_fds=(descriptor,))==0
        assert os.fstat(descriptor).st_ino==image.stat().st_ino
    finally:
        os.close(descriptor)


def test_child_rejects_absent_or_nonregular_fd(helper, tmp_path):
    assert run(helper, ('123456',)) == 65
    read, write = os.pipe()
    directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert run(helper, (read,), pass_fds=(read,)) == 65
        assert run(helper, (directory,), pass_fds=(directory,)) == 65
    finally:
        os.close(read); os.close(write); os.close(directory)


@pytest.mark.parametrize('fsync_body,fadvise_body,expected', [
    ('errno=EIO;return -1;', 'return 0;', 70),
    ('return 0;', 'return EIO;', 71),
    ('static int n=0;if(n++==0){errno=EINTR;return -1;}return 0;', 'return 0;', 0),
])
def test_child_error_exits_and_fsync_eintr_retry(helper, tmp_path, fsync_body, fadvise_body, expected):
    source=tmp_path/'fault.c'; library=tmp_path/'fault.so'
    source.write_text('#include <errno.h>\n#include <sys/types.h>\n'
        'int fsync(int f){(void)f;' + fsync_body + '}\n'
        'int posix_fadvise(int f,off_t a,off_t b,int c){(void)f;(void)a;(void)b;(void)c;' + fadvise_body + '}\n')
    subprocess.run(['gcc','-shared','-fPIC','-Wall','-Wextra','-Werror',str(source),'-o',str(library)],
                   check=True,capture_output=True,timeout=15)
    with tempfile.TemporaryFile() as stream:
        assert run(helper,(stream.fileno(),),pass_fds=(stream.fileno(),),
                   env={**os.environ,'LD_PRELOAD':str(library)}) == expected


def test_installed_source_binary_and_elf_abi_are_verified(installed):
    binary, receipt = installed
    assert taskfs_flush.verify_flush_helper(binary) == identity(binary)
    data=bytearray(binary.read_bytes()); data[18:20]=b'\0\0'; binary.write_bytes(data)
    receipt.write_text(json.dumps(identity(binary)))
    with pytest.raises(RuntimeError,match='does not match'):
        taskfs_flush.verify_flush_helper(binary)


@pytest.mark.parametrize('mutation',['missing','symlink','writable','setuid','setgid','not_executable','hardlink','binary_hash','source_hash','manifest','receipt_writable','receipt_symlink'])
def test_installed_misconfiguration_fails_closed(installed, tmp_path, mutation):
    binary, receipt=installed
    if mutation=='missing':binary.unlink()
    elif mutation=='symlink':
        copied=tmp_path/'original';binary.rename(copied);binary.symlink_to(copied)
    elif mutation=='writable':binary.chmod(0o777)
    elif mutation=='setuid':binary.chmod(0o4755)
    elif mutation=='setgid':binary.chmod(0o2755)
    elif mutation=='not_executable':binary.chmod(0o644)
    elif mutation=='hardlink':os.link(binary,tmp_path/'second')
    elif mutation=='binary_hash':binary.write_bytes(binary.read_bytes()+b'tamper')
    elif mutation=='source_hash':
        data=json.loads(receipt.read_text());data['source_sha256']='0'*64;receipt.write_text(json.dumps(data))
    elif mutation=='manifest':receipt.write_text('[]')
    elif mutation=='receipt_writable':receipt.chmod(0o666)
    elif mutation=='receipt_symlink':
        copied=tmp_path/'manifest-original';receipt.rename(copied);receipt.symlink_to(copied)
    with pytest.raises(RuntimeError,match='does not match'):
        taskfs_flush.verify_flush_helper(binary)


def test_user_owned_install_is_rejected(helper, tmp_path):
    if os.geteuid()==0:pytest.skip('Requires an unprivileged owner to test rejection')
    binary=tmp_path/'helper';shutil.copyfile(helper,binary);binary.chmod(0o755)
    with pytest.raises(RuntimeError,match='does not match'):
        taskfs_flush.verify_flush_helper(binary)


def test_native_runtime_identity_binds_binary_and_source(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime_policy,'verify_go_cache_helper',lambda:None)
    monkeypatch.setattr(runtime_policy,'verify_go_telemetry_config',lambda:None)
    monkeypatch.setattr(runtime_policy,'TOOLS',{})
    monkeypatch.setattr(runtime_policy,'__file__',str(tmp_path/'runtime_policy.py'))
    source=tmp_path/'taskfs_flush.c';source.write_text('source-v1')
    current={'binary_sha256':'binary-v1','source_sha256':'source-v1'}
    monkeypatch.setattr(taskfs_flush,'verify_flush_helper',lambda:dict(current))
    first=runtime_policy.runtime_fingerprint()
    current['binary_sha256']='binary-v2'
    second=runtime_policy.runtime_fingerprint()
    source.write_text('source-v2')
    third=runtime_policy.runtime_fingerprint()
    assert len({first,second,third})==3
    def unavailable():raise RuntimeError('Missing trusted child')
    monkeypatch.setattr(taskfs_flush,'verify_flush_helper',unavailable)
    with pytest.raises(RuntimeError,match='Missing trusted child'):
        runtime_policy.runtime_fingerprint()


@pytest.fixture
def unmount_fault(tmp_path):
    source,library=tmp_path/'umount-fault.c',tmp_path/'umount-fault.so'
    source.write_text('#include <errno.h>\n#include <fcntl.h>\n#include <stdio.h>\n'
        '#include <stdlib.h>\n#include <unistd.h>\n'
        'int umount2(const char *path,int flags){(void)path;char body[32];'
        'int n=snprintf(body,sizeof(body),"%d\\n",flags);'
        'int fd=open(getenv("CALL_LOG"),O_WRONLY|O_CREAT|O_APPEND,0600);'
        'if(fd<0||write(fd,body,(size_t)n)!=n)_exit(91);close(fd);'
        'errno=atoi(getenv("CALL_ERRNO"));return atoi(getenv("CALL_RESULT"));}\n')
    subprocess.run(['gcc','-shared','-fPIC','-Wall','-Wextra','-Werror',str(source),'-o',str(library)],
                   check=True,capture_output=True,timeout=15)
    path=tmp_path/('task-'+'a'*32)/'shm';path.mkdir(parents=True)
    log=tmp_path/'calls'
    return path,log,dict(os.environ,LD_PRELOAD=str(library),CALL_LOG=str(log),CALL_ERRNO='0',CALL_RESULT='0')


@pytest.mark.parametrize('number,result,expected',[
    (0,0,0),(errno.EIO,0,0),(errno.EBUSY,-1,errno.EBUSY),
    (errno.EPERM,-1,errno.EPERM),(errno.EIO,-1,errno.EIO),(errno.EINTR,-1,errno.EINTR)])
def test_new_shm_mode_calls_normal_syscall_once_and_returns_exact_errno(helper,unmount_fault,number,result,expected):
    path,log,environment=unmount_fault
    environment.update(CALL_ERRNO=str(number),CALL_RESULT=str(result))
    value=subprocess.run([str(helper),'--umount-shm',str(path)],env=environment,
                         capture_output=True,timeout=3)
    assert value.returncode==0 and value.stdout==f'{expected}\n'.encode() and value.stderr==b''
    assert log.read_bytes()==b'0\n'  # flags=0, exactly once, including EINTR/EBUSY.
    assert path.is_dir()


@pytest.mark.parametrize('fault',['relative','basename','token','parent_link','final_link','dotdot','control','missing','too_long','unknown_mode'])
def test_new_shm_mode_rejects_unsafe_paths_without_syscall(helper,unmount_fault,tmp_path,fault):
    path,log,environment=unmount_fault
    mode='--umount-shm'
    if fault=='relative':path=Path('task-'+'a'*32)/'shm'
    elif fault=='basename':path=path.parent/'work';path.mkdir()
    elif fault=='token':path=tmp_path/'task-invalid'/'shm';path.mkdir(parents=True)
    elif fault=='parent_link':
        alias=tmp_path/('task-'+'b'*32);alias.symlink_to(path.parent,target_is_directory=True);path=alias/'shm'
    elif fault=='final_link':
        path.rmdir();path.symlink_to(tmp_path,target_is_directory=True)
    elif fault=='dotdot':path=str(path.parent/'..'/path.parent.name/'shm')
    elif fault=='control':path=str(tmp_path)+'\n/task-'+'a'*32+'/shm'
    elif fault=='missing':path.rmdir()
    elif fault=='too_long':path='/'+'a'*4096
    elif fault=='unknown_mode':mode='--umount-force'
    value=subprocess.run([str(helper),mode,str(path)],env=environment,capture_output=True,timeout=3)
    assert value.returncode in (64,65) and value.stdout==value.stderr==b''
    assert not log.exists()
