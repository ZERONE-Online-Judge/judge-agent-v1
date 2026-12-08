"""Bounded same-slot normal-unmount retries; no actual mounts or workload."""
from concurrent.futures import CancelledError
import errno
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import pytest

from app import native_taskfs_pool as p, taskfs, taskfs_identity as k
from test_native_shm_kernel import live, SYSCALL_UNMOUNT


@pytest.fixture
def retry(live, monkeypatch):
    arena, model = live
    arena.mount_shm(1024**2)
    clock = SimpleNamespace(now=10., sleeps=[])
    def sleep(seconds):
        clock.sleeps.append(seconds)
        clock.now += seconds
    monkeypatch.setattr(p.time, 'monotonic', lambda: clock.now)
    monkeypatch.setattr(p.time, 'sleep', sleep)
    monkeypatch.setattr(p, '_shm_failure_diagnostics', lambda *args:
        {'owned_process_scan_complete': False, 'kernel_reference_absence_proven': False})
    return arena, model, clock


def probe_closed(arena):
    for name in os.listdir('/proc/self/fd'):
        try: target = os.readlink('/proc/self/fd/'+name)
        except FileNotFoundError: continue
        assert target != str(arena.shm)


def test_busy_then_success_closes_probe_fds_preserves_receipts_and_logs_numbers(retry, monkeypatch, capsys):
    arena, model, clock = retry
    baseline = len(os.listdir('/proc/self/fd'))
    calls, phases = [], []
    write = arena._write
    def record():
        phases.append(arena._state['shm'])
        return write()
    def unmount(path, *, deadline):
        probe_closed(arena)
        calls.append(deadline)
        if len(calls) == 1: raise p.NativeShmUnmountError(errno.EBUSY, {})
        model.mounted = False
    monkeypatch.setattr(arena, '_write', record)
    monkeypatch.setattr(p, '_normal_shm_unmount', unmount)
    monkeypatch.setattr(p, '_shm_failure_diagnostics', lambda *args: pytest.fail('No success process scan'))
    arena._close_shm(confirmed_cleanup=lambda: True)
    assert calls == [25., 10.25] and clock.sleeps == [.02]
    assert phases == [None] and arena._state['shm'] is None and not arena.shm.exists()
    assert len(os.listdir('/proc/self/fd')) == baseline
    report = json.loads(capsys.readouterr().out.split('retry=', 1)[1])
    assert report['attempt_count'] == 2 and report['first_errno'] == errno.EBUSY
    assert report['last_errno'] == 0 and report['normal_unmount_confirmed']
    assert report['kernel_reference_absence_proven'] is False
    assert all(type(value) in (bool, int) for value in report.values())


def test_persistent_busy_has_fixed_attempt_bound_and_preserves_active_receipt(retry, monkeypatch):
    arena, model, clock = retry
    original, calls = arena.state_path.read_bytes(), []
    def unmount(path, *, deadline):
        probe_closed(arena); calls.append(deadline)
        raise p.NativeShmUnmountError(errno.EBUSY, {})
    monkeypatch.setattr(p, '_normal_shm_unmount', unmount)
    with pytest.raises(p.NativeShmUnmountError) as caught:
        arena._close_shm(confirmed_cleanup=lambda: True)
    assert len(calls) == 4 and len(clock.sleeps) == 3
    assert clock.now < 10.25 and model.mounted and arena.state_path.read_bytes() == original
    assert caught.value.diagnostics['attempt_count'] == 4
    assert caught.value.diagnostics['busy_retry_exhausted']
    assert not caught.value.diagnostics['kernel_reference_absence_proven']


@pytest.mark.parametrize('number', [errno.EINVAL, errno.EIO, errno.EPERM, errno.EINTR, None])
@pytest.mark.parametrize('previous_busy', [False, True])
def test_other_errno_or_unknown_never_retries(retry, monkeypatch, number, previous_busy):
    arena, model, _ = retry
    calls, original = [], arena.state_path.read_bytes()
    def unmount(path, *, deadline):
        calls.append(deadline)
        error = errno.EBUSY if previous_busy and len(calls) == 1 else number
        raise p.NativeShmUnmountError(error, {'helper_failed': True} if error is None else {})
    monkeypatch.setattr(p, '_normal_shm_unmount', unmount)
    with pytest.raises(p.NativeShmUnmountError) as caught:
        arena._close_shm(confirmed_cleanup=lambda: True)
    assert caught.value.errno == number and len(calls) == 1+int(previous_busy)
    assert model.mounted and arena.state_path.read_bytes() == original
    if number is None: assert 'last_errno' not in caught.value.diagnostics


@pytest.mark.parametrize('failure', ['cancel', 'typeerror'])
def test_non_syscall_failures_do_not_dispatch_again(retry, monkeypatch, failure):
    arena, model, clock = retry
    calls, original = [], arena.state_path.read_bytes()
    kind = CancelledError if failure == 'cancel' else TypeError
    def unmount(path, *, deadline):
        calls.append(deadline)
        raise kind('Modeled failure')
    monkeypatch.setattr(p, '_normal_shm_unmount', unmount)
    with pytest.raises(kind): arena._close_shm(confirmed_cleanup=lambda: True)
    assert len(calls) == 1 and not clock.sleeps
    assert model.mounted and arena.state_path.read_bytes() == original


@pytest.mark.parametrize('initial', [False, True])
def test_changed_cleanup_gate_never_retries_or_clears_receipt(retry, monkeypatch, initial):
    arena, model, _ = retry
    active, calls = [initial], []
    original = arena.state_path.read_bytes()
    def unmount(path, *, deadline):
        calls.append(deadline); active[0] = False
        raise p.NativeShmUnmountError(errno.EBUSY, {})
    monkeypatch.setattr(p, '_normal_shm_unmount', unmount)
    with pytest.raises(taskfs.TaskFSIdentityError):
        arena._close_shm(confirmed_cleanup=lambda: active[0])
    assert len(calls) == int(initial) and model.mounted and arena.state_path.read_bytes() == original


@pytest.mark.parametrize('fault', ['source', 'device', 'namespace', 'mountid', 'inode', 'receipt', 'descendant'])
def test_second_attempt_rechecks_exact_identity_policy_and_submounts(retry, monkeypatch, fault):
    arena, model, _ = retry
    calls, identity, snapshot = [], p._shm_fd_identity, k.mount_snapshot
    original = arena.state_path.read_bytes()
    def unmount(path, *, deadline):
        calls.append(deadline)
        if fault == 'source': model.extra['source'] = 'foreign'
        if fault == 'device': model.extra['maj:min'] = '7:999999'
        if fault == 'receipt': arena._state['shm']['size_bytes'] += 1
        raise p.NativeShmUnmountError(errno.EBUSY, {})
    def changed(path):
        value = identity(path)
        if calls and fault in ('namespace', 'mountid', 'inode'):
            value[{'namespace': 'mount_namespace', 'mountid': 'mount_id', 'inode': 'path_inode'}[fault]] += 1
        return value
    def mounts():
        value = snapshot()
        if calls and fault == 'descendant':
            value[max(value)+1] = dict(next(iter(value.values())), target=str(arena.shm)+'/nested')
        return value
    monkeypatch.setattr(p, '_normal_shm_unmount', unmount)
    monkeypatch.setattr(p, '_shm_fd_identity', changed)
    monkeypatch.setattr(k, 'mount_snapshot', mounts)
    with pytest.raises(taskfs.TaskFSIdentityError): arena._close_shm(confirmed_cleanup=lambda: True)
    assert len(calls) == 1 and model.mounted and arena.state_path.read_bytes() == original


def test_incomplete_mount_intent_never_gets_a_busy_retry(retry, monkeypatch):
    arena, _, clock = retry
    arena._state['shm']['device'] = None
    calls = []
    def unmount(path, *, deadline):
        calls.append(deadline); raise p.NativeShmUnmountError(errno.EBUSY, {})
    monkeypatch.setattr(p, '_normal_shm_unmount', unmount)
    with pytest.raises(p.NativeShmUnmountError): arena._close_shm(confirmed_cleanup=lambda: True)
    assert len(calls) == 1 and not clock.sleeps


@pytest.mark.parametrize('duration,attempts', [(15., 1), (14.99, 1), (.3, 2)])
def test_remaining_deadline_is_shared_and_not_reset(retry, monkeypatch, duration, attempts):
    arena, _, clock = retry
    calls = []
    def unmount(path, *, deadline):
        calls.append((clock.now, deadline))
        clock.now += duration if len(calls) == 1 else .3
        raise p.NativeShmUnmountError(errno.EBUSY, {})
    monkeypatch.setattr(p, '_normal_shm_unmount', unmount)
    with pytest.raises(p.NativeShmUnmountError): arena._close_shm(confirmed_cleanup=lambda: True)
    assert len(calls) == attempts
    assert all(end <= 25. for _, end in calls)
    if attempts == 2: assert calls[1][1] == 10.+duration+.25


def test_child_deadline_timeout_does_not_start_another_child(retry, monkeypatch):
    arena, model, clock = retry
    calls, original = [], arena.state_path.read_bytes()
    monkeypatch.setattr(p, 'verify_flush_helper', lambda path: None)
    def run(arguments, **kwargs):
        probe_closed(arena); calls.append(kwargs['timeout'])
        if len(calls) == 1:
            clock.now += 14.8
            return SimpleNamespace(returncode=0, stdout=b'16\n')
        # subprocess.run's TimeoutExpired boundary has killed/waited its child.
        raise p.subprocess.TimeoutExpired(arguments, kwargs['timeout'])
    monkeypatch.setattr(p.subprocess, 'run', run)
    monkeypatch.setattr(p, '_normal_shm_unmount', SYSCALL_UNMOUNT)
    with pytest.raises(p.NativeShmUnmountError) as caught: arena._close_shm(confirmed_cleanup=lambda: True)
    assert caught.value.errno is None and caught.value.diagnostics['helper_timed_out']
    assert calls == pytest.approx([15., .18])
    assert model.mounted and arena.state_path.read_bytes() == original


def test_expired_deadline_has_no_child(monkeypatch):
    monkeypatch.setattr(p, 'verify_flush_helper', lambda path: None)
    monkeypatch.setattr(p.time, 'monotonic', lambda: 10.)
    monkeypatch.setattr(p.subprocess, 'run', lambda *a, **k: pytest.fail('Expired operation must not spawn'))
    with pytest.raises(p.NativeShmUnmountError) as caught: SYSCALL_UNMOUNT('/trusted/shm', deadline=10.)
    assert caught.value.errno is None and caught.value.diagnostics == {'operation_deadline_expired': True}


@pytest.mark.parametrize('wrapped', [False, True])
def test_pool_dispatch_retries_only_same_busy_live_slot(retry, monkeypatch, wrapped):
    arena, model, _ = retry
    monkeypatch.setattr(arena, 'verify', lambda: None)
    monkeypatch.setattr(k, 'verify_live', lambda arena: {})
    outer = k.KernelVerifiedTaskFilesystem(arena) if wrapped else arena
    pool = p.NativeTaskFSPool(arena.registry.root, kernel_probes=True)
    slot = p._Slot(outer, (1, 1)); pool._slots = [slot]; pool._busy.add(slot)
    calls, steps = [], []
    def unmount(path, *, deadline):
        calls.append(deadline)
        if len(calls) == 1: raise p.NativeShmUnmountError(errno.EBUSY, {})
        model.mounted = False
    invocation = SimpleNamespace(_slot=slot, actor_cleanup_confirmed=True, _delete=lambda: steps.append('delete'))
    monkeypatch.setattr(p, '_normal_shm_unmount', unmount)
    monkeypatch.setattr(p, '_drop_backing_cache', lambda arena: steps.append('flush'))
    monkeypatch.setattr(p, '_free_counts', lambda arena: (1, 1))
    pool._reset(slot, invocation)
    assert len(calls) == 2 and steps == ['delete', 'flush'] and pool.stats['resets'] == 1


@pytest.mark.parametrize('change', ['flag', 'journal', 'receipt_mode', 'actor', 'slot', 'wrapper', 'busy', 'closed', 'poison'])
def test_pool_revalidates_dispatch_policy_and_slot_before_retry(retry, monkeypatch, change):
    arena, model, _ = retry
    monkeypatch.setattr(arena, 'verify', lambda: None)
    monkeypatch.setattr(k, 'verify_live', lambda arena: {})
    outer = k.KernelVerifiedTaskFilesystem(arena)
    pool = p.NativeTaskFSPool(arena.registry.root, kernel_probes=True)
    slot = p._Slot(outer, (1, 1)); pool._slots = [slot]; pool._busy.add(slot)
    invocation = SimpleNamespace(_slot=slot, actor_cleanup_confirmed=True,
        _delete=lambda: pytest.fail('Uncertain arena must not delete invocation'))
    calls = []
    def unmount(path, *, deadline):
        calls.append(deadline)
        if change == 'flag': pool.kernel_probes = False
        if change == 'journal': pool.shm_journal = True
        if change == 'receipt_mode': arena._live_shm_kernel_probes = False
        if change == 'actor': invocation.actor_cleanup_confirmed = False
        if change == 'slot': invocation._slot = None
        if change == 'wrapper': outer._arena = object()
        if change == 'busy': pool._busy.remove(slot)
        if change == 'closed': pool._closed = True
        if change == 'poison': slot.poisoned = True
        raise p.NativeShmUnmountError(errno.EBUSY, {})
    monkeypatch.setattr(p, '_normal_shm_unmount', unmount)
    with pytest.raises(taskfs.TaskFSIdentityError): pool._reset(slot, invocation)
    assert len(calls) == 1 and model.mounted and arena._state['shm'] is not None


def test_default_direct_close_keeps_source20_one_attempt(retry, monkeypatch):
    arena, _, clock = retry
    calls = []
    def unmount(path):
        calls.append(path); raise p.NativeShmUnmountError(errno.EBUSY, {})
    monkeypatch.setattr(p, '_normal_shm_unmount', unmount)
    with pytest.raises(p.NativeShmUnmountError): arena._close_shm()
    assert calls == [arena.shm] and not clock.sleeps


def test_real_trusted_child_timeout_kills_and_reaps_before_return(tmp_path, monkeypatch):
    # A disposable Python child models a stuck helper, never mount/umount.
    pidfile, child = tmp_path/'child-pid', tmp_path/'trusted-child'
    child.write_text('#!'+sys.executable+'\nimport os,time\n'
        + 'open('+repr(str(pidfile))+',"w").write(str(os.getpid()))\n'
        + 'time.sleep(10)\n')
    child.chmod(0o700)
    monkeypatch.setattr(p, 'FLUSH_HELPER', child)
    monkeypatch.setattr(p, 'verify_flush_helper', lambda path: None)
    baseline = len(os.listdir('/proc/self/fd'))
    with pytest.raises(p.NativeShmUnmountError) as caught:
        SYSCALL_UNMOUNT('/trusted/shm', deadline=time.monotonic()+.25)
    assert caught.value.errno is None and caught.value.diagnostics['helper_timed_out']
    assert pidfile.exists() and not Path('/proc/'+pidfile.read_text()).exists()
    assert len(os.listdir('/proc/self/fd')) == baseline


def test_repeated_busy_reuse_has_no_fd_growth_or_extra_receipts(live, monkeypatch):
    arena, model = live
    baseline = len(os.listdir('/proc/self/fd'))
    calls = []
    def unmount(path, *, deadline):
        probe_closed(arena); calls.append(deadline)
        if len(calls) % 2: raise p.NativeShmUnmountError(errno.EBUSY, {})
        model.mounted = False
    monkeypatch.setattr(p, '_normal_shm_unmount', unmount)
    monkeypatch.setattr(p.time, 'sleep', lambda seconds: None)
    for _ in range(20):
        arena.mount_shm(1024**2)
        arena._close_shm(confirmed_cleanup=lambda: True)
        assert arena._state['shm'] is None and not arena.shm.exists()
        assert len(os.listdir('/proc/self/fd')) == baseline
    assert len(calls) == 40


def test_cancel_during_backoff_preserves_active_receipt_without_second_attempt(retry, monkeypatch):
    arena, model, _ = retry
    original, calls = arena.state_path.read_bytes(), []
    def unmount(path, *, deadline):
        calls.append(deadline); raise p.NativeShmUnmountError(errno.EBUSY, {})
    def stop(seconds): raise CancelledError('Modeled cleanup cancellation')
    monkeypatch.setattr(p, '_normal_shm_unmount', unmount)
    monkeypatch.setattr(p.time, 'sleep', stop)
    with pytest.raises(CancelledError) as caught: arena._close_shm(confirmed_cleanup=lambda: True)
    assert isinstance(caught.value.__cause__, p.NativeShmUnmountError)
    assert caught.value.__cause__.errno == errno.EBUSY and len(calls) == 1
    assert model.mounted and arena.state_path.read_bytes() == original
