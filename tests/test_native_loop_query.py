"""Global loop observations: every device syscall is modeled, never queried."""
from concurrent.futures import CancelledError
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

from app import taskfs_flush as f, taskfs_identity as k, taskfs, settings as sm, runtime_policy as rp

ROOT = Path(__file__).resolve().parents[1]
DEV, INO = os.makedev(253, 2), 777
IMAGE = Path('/private/task-0123456789abcdef0123456789abcdef/backing.ext4')


@pytest.fixture(scope='module')
def binaries(tmp_path_factory):
    root = tmp_path_factory.mktemp('loop-query-fake')
    flags = ['gcc', '-O2', '-std=c11', '-Wall', '-Wextra', '-Werror',
             '-fPIE', '-pie', '-Wl,-z,relro,-z,now']
    result = {}
    for name, source in [('helper', ROOT/'app/taskfs_flush.c'),
                         ('core', ROOT/'tests/loop_query_fake_core.c'),
                         ('kernel', ROOT/'tests/loop_query_fake_kernel.c')]:
        path = root/name
        subprocess.run([*flags, str(source), '-o', str(path)], check=True, capture_output=True, timeout=20)
        result[name] = path
    abi = root/'abi.c'
    abi.write_text('#define main unused_helper_main\n#include '+json.dumps(str(ROOT/'app/taskfs_flush.c'))
        +'\n#undef main\nint main(int argc,char **argv){\n'
        +'if(argc==2){uint64_t n;unsigned a,b;if(uint_value(argv[1],UINT64_MAX,&n)||decode_device(n,&a,&b))return 2;'
        +'printf("%u %u\\n",a,b);return 0;}\n'
        +'printf("%zu %zu %zu %zu %zu %zu %u\\n",sizeof(struct loop_info64),offsetof(struct loop_info64,lo_device),'
        +'offsetof(struct loop_info64,lo_inode),offsetof(struct loop_info64,lo_rdevice),'
        +'offsetof(struct loop_info64,lo_number),offsetof(struct loop_info64,lo_file_name),LOOP_GET_STATUS64);return 0;}\n')
    result['abi'] = root/'abi'
    subprocess.run([*flags, str(abi), '-o', str(result['abi'])], check=True, capture_output=True, timeout=20)
    return result


def run_fake(binaries, scenario='one', kind='core'):
    value = subprocess.run([str(binaries[kind]), scenario], capture_output=True, timeout=3)
    assert not value.stderr
    report = json.loads(value.stdout)
    assert report['backend_refs'] == 0 and report['handles_opened'] == report['handles_closed']
    return value.returncode, value.stdout, report


def test_uapi_abi_without_exposing_a_debug_mode(binaries):
    value = subprocess.check_output([str(binaries['abi'])], timeout=3)
    assert [int(x) for x in value.split()] == [232, 0, 8, 16, 40, 56, 0x4c05]
    for args in (['--abi'], ['--decode', '1'], ['--fake', 'one']):
        value = subprocess.run([str(binaries['helper']), *args], capture_output=True, timeout=3)
        assert value.returncode == 64 and not value.stdout and not value.stderr


@pytest.mark.parametrize('major,minor', [(0,0),(0,255),(0,256),(7,2),(7,1048575),
    (253,2),(253,65535),(4095,0),(4095,1048575)])
def test_linux68_device_wire_roundtrip(binaries, major, minor):
    wire = (minor & 0xff) | (major << 8) | ((minor & ~0xff) << 12)
    assert wire == os.makedev(major, minor)
    value = subprocess.check_output([str(binaries['abi']), str(wire)], timeout=3)
    assert [int(x) for x in value.split()] == [major, minor]


@pytest.mark.parametrize('args', [('-1','2','777'),('4096','2','777'),('1','1048576','777'),
    ('1','2','0'),('1','2',str(2**64)),('1','2','bad')])
def test_invalid_live_arguments_stop_before_any_device_open(binaries, args):
    value = subprocess.run([str(binaries['helper']), '--loop-associations', *args], capture_output=True, timeout=3)
    assert value.returncode == 64 and not value.stdout and not value.stderr


@pytest.mark.parametrize('scenario,sweeps', [('duplicate',1),('duplicate_second',2),
    ('duplicate_alias',1),('duplicate_offset',1)])
def test_duplicates_are_reported_in_full_and_not_retried_away(binaries, scenario, sweeps):
    code, body, report = run_fake(binaries, scenario)
    assert code == 2 and report['error'] == 'duplicate' and report['sweeps'] == sweeps
    assert [r['name'] for r in report['matches']] == ['/dev/loop2','/dev/loop9']
    with pytest.raises(f.LoopQueryError): f._loop_reply(code, body, DEV, INO)


@pytest.mark.parametrize('scenario,reason', [('list_error','list_error'),('permission','open_error'),
    ('ioctl_error','read_error'),('missing_node','read_error'),('ioctl_eintr','read_error'),
    ('ioctl_enodev','read_error'),('truncated_path','read_error'),('close_error','close_error'),
    ('bad_wire','abi_error'),('wrong_number','abi_error'),('list_duplicate','churn'),
    ('churn','churn'),('rebind','churn'),('node_swap','churn'),('sysfs_swap','churn'),
    ('offset_churn','churn'),('flags_churn','churn'),('rdev_swap','abi_error'),('capacity','capacity')])
def test_global_partial_or_unknown_observations_fail_closed(binaries, scenario, reason):
    code, body, report = run_fake(binaries, scenario)
    assert code == 2 and report['error'] == reason
    with pytest.raises(f.LoopQueryError): f._loop_reply(code, body, DEV, INO)


@pytest.mark.parametrize('scenario,reason', [('fdopendir_error','list_error'),('readdir_eio','list_error'),
    ('list_capacity','list_error'),('list_duplicate','churn'),('closedir_eintr','list_error'),
    ('node_permission','open_error'),('node_absent','open_error'),('not_sysfs','open_error'),
    ('ioctl_eio','read_error'),('ioctl_eperm','read_error'),('ioctl_efault','read_error'),
    ('ioctl_eintr','read_error'),('enxio_with_path','churn'),('enxio_then_bound','churn'),
    ('enxio_backing_enoent','churn'),('enxio_backing_enoent_close_eintr','close_error'),
    ('status_rebind','churn'),('backing_absent','read_error'),('backing_permission','read_error'),
    ('read_eio','read_error'),('truncated_path','read_error'),('no_path_newline','churn'),
    ('sysdev_mismatch','read_error'),('node_swap','churn'),('sysfs_swap','churn'),('link_swap','read_error'),
    ('loop_close_eintr','close_error'),('node_close_eintr','close_error'),
    ('wire_overflow','abi_error'),('wrong_lo_number','abi_error')])
def test_actual_helper_mode_with_every_syscall_intercepted(binaries, scenario, reason):
    code, body, report = run_fake(binaries, scenario, 'kernel')
    assert code == 2 and report['error'] == reason
    with pytest.raises(f.LoopQueryError): f._loop_reply(code, body, DEV, INO)


@pytest.mark.parametrize('kind,scenario', [('kernel','one'),('core','one'),('core','long_path'),
    ('core','filename_spoof'),('core','path_space')])
def test_full_backing_path_uses_canonical_mapping_validation(binaries, kind, scenario):
    code, body, _ = run_fake(binaries, scenario, kind)
    rows = f._loop_reply(code, body, DEV, INO)
    assert len(rows) == 1
    taskfs.verify_mapping(rows[0], IMAGE, DEV, INO, '/dev/loop2')
    assert rows[0]['back-file'].endswith('/'+IMAGE.parent.name+'/backing.ext4')


@pytest.mark.parametrize('scenario', ['wrong_path','path_control'])
def test_backing_inode_alone_cannot_authorize_a_wrong_path(binaries, scenario):
    code, body, _ = run_fake(binaries, scenario)
    row = f._loop_reply(code, body, DEV, INO)[0]
    with pytest.raises(taskfs.TaskFSIdentityError): taskfs.verify_mapping(row, IMAGE, DEV, INO, '/dev/loop2')


@pytest.mark.parametrize('kind,scenario', [('kernel','unbound'),('core','unbound'),('core','absent')])
def test_complete_empty_inventory_is_returned_for_existing_absence_guard(binaries, kind, scenario):
    code, body, report = run_fake(binaries, scenario, kind)
    assert report['inventory_consistent'] and f._loop_reply(code, body, DEV, INO) == []


@pytest.mark.parametrize('field,value', [('sweeps',1),('sweeps',True),('inventory_count',1025),
    ('inventory_consistent',False),('backend_refs',1),('handles_closed',0),('errno',1),
    ('state','HOLD'),('schema','unknown'),('error','churn')])
def test_adapter_rejects_incomplete_or_unknown_protocol(binaries, field, value):
    _, _, report = run_fake(binaries)
    report[field] = value
    with pytest.raises(f.LoopQueryError): f._loop_reply(0, json.dumps(report).encode(), DEV, INO)


def test_match_without_any_global_observation_is_rejected(binaries):
    _, _, report = run_fake(binaries)
    report.update(inventory_count=0, handles_opened=0, handles_closed=0)
    with pytest.raises(f.LoopQueryError): f._loop_reply(0, json.dumps(report).encode(), DEV, INO)


@pytest.mark.parametrize('body', [b'{',b'{} trailing',b'[]',b'null',b'\xff',b'{"schema":1,"schema":2}',
    b'['*2000+b'0'+b']'*2000])
def test_partial_or_duplicate_json_is_not_an_empty_global_result(body):
    with pytest.raises(f.LoopQueryError): f._loop_reply(0, body, DEV, INO)


def test_adapter_uses_verified_helper_exact_arguments_and_cleans_files(binaries, monkeypatch):
    code, body, _ = run_fake(binaries)
    calls, streams = [], []
    monkeypatch.setattr(f, 'verify_flush_helper', lambda: calls.append('verified'))
    def run(command, **kw):
        assert calls == ['verified']
        assert command == [str(f.FLUSH_HELPER),'--loop-associations','253','2','777']
        assert 0 < kw['timeout'] <= 15 and kw['close_fds'] and kw['stdin'] == subprocess.DEVNULL
        streams.extend([kw['stdout'],kw['stderr']]);kw['stdout'].write(body)
        return SimpleNamespace(returncode=code)
    monkeypatch.setattr(f.subprocess, 'run', run)
    assert f.loop_associations(DEV, INO)[0]['name'] == '/dev/loop2'
    assert all(x.closed for x in streams)


@pytest.mark.parametrize('failure', ['cancel','timeout','spawn','stderr','oversize','identity'])
def test_adapter_errors_never_retry_or_leave_temporary_fds(binaries, monkeypatch, failure):
    _, body, _ = run_fake(binaries);calls=[];streams=[]
    monkeypatch.setattr(f, 'LOOP_QUERY_MAX_BYTES', len(body))
    def verify():
        if failure == 'identity': raise RuntimeError('untrusted binary')
    monkeypatch.setattr(f, 'verify_flush_helper', verify)
    def run(command, **kw):
        calls.append(command);streams.extend([kw['stdout'],kw['stderr']])
        if failure == 'cancel': raise CancelledError()
        if failure == 'timeout': raise subprocess.TimeoutExpired(command,kw['timeout'])
        if failure == 'spawn': raise OSError()
        kw['stdout'].write(body+b'x' if failure == 'oversize' else body)
        if failure == 'stderr': kw['stderr'].write(b'unknown diagnostic')
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(f.subprocess, 'run', run)
    with pytest.raises(CancelledError if failure == 'cancel' else f.LoopQueryError): f.loop_associations(DEV, INO)
    assert len(calls) == int(failure != 'identity') and all(x.closed for x in streams)


def test_stuck_fake_child_is_killed_and_reaped(tmp_path, monkeypatch):
    child, pid = tmp_path/'fake-child', tmp_path/'pid'
    child.write_text('#!'+sys.executable+'\nimport os,time\nopen('+repr(str(pid))+',"w").write(str(os.getpid()))\ntime.sleep(10)\n')
    child.chmod(0o700)
    monkeypatch.setattr(f, 'FLUSH_HELPER', child);monkeypatch.setattr(f, 'verify_flush_helper', lambda: None)
    baseline = len(os.listdir('/proc/self/fd'))
    with pytest.raises(f.LoopQueryError, match='timed out'): f.loop_associations(DEV, INO, timeout=.25)
    assert pid.exists() and not Path('/proc/'+pid.read_text()).exists()
    assert len(os.listdir('/proc/self/fd')) == baseline


def verify_model(monkeypatch, kernel_flag, query_flag, rows=None, fault=None):
    calls=[]
    row={'name':'/dev/loop2','back-ino':INO,'back-maj:min':'253:2','back-file':str(IMAGE)}
    rows=[row] if rows is None else rows
    arena=SimpleNamespace(image=IMAGE,mount_root=Path('/private/mount'),device='/dev/loop2',filesystem_uuid='known',
        _state={'loop_rdev':os.makedev(7,2),'size_bytes':4*1024**3,'inode_limit':65536,'shm':None},
        _image=lambda:SimpleNamespace(st_dev=DEV,st_ino=INO),
        _associated=lambda:(calls.append('canonical') or rows), status=lambda **kw:kw)
    monkeypatch.setattr(sm,'settings',replace(sm.settings,native_taskfs_kernel_probes=kernel_flag,native_loop_query=query_flag))
    def query(*args):
        calls.append('query')
        if fault=='query':raise f.LoopQueryError('Modeled incomplete inventory')
        return rows
    monkeypatch.setattr(f,'loop_associations',query)
    original=Path.lstat
    def lstat(path,*args,**kw):
        if str(path).startswith('/dev/loop'):
            return SimpleNamespace(st_mode=stat.S_IFBLK|0o600,st_rdev=os.makedev(7,2))
        return original(path,*args,**kw)
    monkeypatch.setattr(Path,'lstat',lstat)
    monkeypatch.setattr(k,'ext4_uuid',lambda *a: 'foreign' if fault=='uuid' else 'known')
    monkeypatch.setattr(k,'mount_snapshot',lambda:{})
    mount={'source':'/dev/loop2','fstype':'ext4','maj:min':'7:2','device':os.makedev(7,2),
        'root':'/','options':'rw,nodev,nosuid','dimensions':SimpleNamespace(f_blocks=1,f_frsize=4096,f_files=65536)}
    if fault=='mount':mount['source']='foreign'
    if fault=='geometry':mount['dimensions'].f_files=65537
    monkeypatch.setattr(k,'mount_at',lambda *a: mount)
    return arena,calls


@pytest.mark.parametrize('kernel_flag,query_flag', [(False,False),(False,True),(True,False),(True,True)])
def test_two_flags_gate_only_association_and_keep_existing_identity(monkeypatch,kernel_flag,query_flag):
    arena,calls=verify_model(monkeypatch,kernel_flag,query_flag)
    assert k.verify_live(arena)=={'verified':True}
    assert calls==['query' if kernel_flag and query_flag else 'canonical']


@pytest.mark.parametrize('fault', ['query','uuid','mount','geometry'])
def test_opt_in_never_falls_back_or_skips_uuid_mount_geometry(monkeypatch,fault):
    arena,calls=verify_model(monkeypatch,True,True,fault=fault)
    with pytest.raises(taskfs.TaskFSIdentityError):k.verify_live(arena)
    assert calls==['query']


def test_flag_defaults_off_and_changes_fingerprint(monkeypatch):
    env={key:value for key,value in os.environ.items()if key!='JUDGE_NATIVE_LOOP_QUERY'}
    env['PYTHONPATH']=str(ROOT)
    value=subprocess.check_output([sys.executable,'-P','-B','-c',
        'from app.settings import settings;print(int(settings.native_loop_query))'],env=env,timeout=10)
    assert value.strip()==b'0'
    monkeypatch.setattr(rp,'verify_go_cache_helper',lambda:None)
    monkeypatch.setattr(rp,'verify_go_telemetry_config',lambda:None)
    monkeypatch.setattr(rp,'TOOLS',{})
    monkeypatch.setattr(f,'verify_flush_helper',lambda:{'binary_sha256':'fixed'})
    monkeypatch.setattr(sm,'settings',replace(sm.settings,native_loop_query=False))
    before=rp.runtime_fingerprint()
    monkeypatch.setattr(sm,'settings',replace(sm.settings,native_loop_query=True))
    assert rp.runtime_fingerprint()!=before


def test_shared_state_reader_delta_is_explicit_and_installer_is_unchanged():
    record=json.loads((ROOT/'app/taskfs.provenance.json').read_text())
    assert record['previous_engine_revision']=='34fe91247fe7d68d90835b670d379ebaad997ef1'
    assert record['previous_engine_sha256']=='35ed400bc28629127c65906a10e67709ba8bae63582adbc2b7cee40cf0acda25'
    assert record['sha256']==hashlib.sha256((ROOT/'app/taskfs.py').read_bytes()).hexdigest()
    assert record['helper_source_requalification_required'] is True
    assert hashlib.sha256((ROOT/'runtime-build/install-taskfs-flush.py').read_bytes()).hexdigest()==\
        'ba235ddcc3af5a81cdd9474f286b0ac06176406208d620282f6f3a56f4f3da65'
