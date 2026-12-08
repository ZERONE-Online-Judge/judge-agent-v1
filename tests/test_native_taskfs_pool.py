"""Pool lifecycle with real private directories; no mounts/loop/format calls."""
from concurrent.futures import CancelledError, ThreadPoolExecutor
from pathlib import Path
import shutil
import os
import subprocess
from threading import Event, Lock
import time
from types import SimpleNamespace

import pytest

from app import memory_pool, native_taskfs_pool as poolmod
from app.taskfs import TaskFSError, TaskFSCapacityError

REAL_DROP_CACHE = poolmod._drop_backing_cache


@pytest.fixture(autouse=True)
def healthy_worker():
    memory_pool._unhealthy.clear()
    yield
    memory_pool._unhealthy.clear()


@pytest.fixture
def filesystem_model(monkeypatch, tmp_path):
    created = []
    state = SimpleNamespace(active=0, peak=0, flushes=0, lock=Lock())
    class Arena:
        def __init__(self):
            self.folder = tmp_path / ('arena-' + str(len(created)))
            self.folder.mkdir()
            self.mount_root = self.folder / 'view'; self.mount_root.mkdir()
            self.image = self.folder / 'backing.ext4'; self.image.write_bytes(b'owned-model')
            self.image.chmod(0o600)
            self.shm = self.folder / 'shm'
            self.shm_generation = 0
            self.identity_ok = True
            self.capacity_ok = True
            self.close_error = False
            self.closed = False
            self.root_identity = self.mount_root.stat().st_ino
            self.image_identity = self.image.stat().st_ino
            with state.lock:
                state.active += 1; state.peak = max(state.peak, state.active)
        def verify(self):
            if not self.identity_ok or self.mount_root.stat().st_ino != self.root_identity:
                raise TaskFSError('model changed identity')
            return {}
        def _image(self):
            value = self.image.lstat()
            if value.st_ino != self.image_identity: raise TaskFSError('model backing changed')
            return value
        def mount_shm(self, size):
            assert not self.shm.exists()
            self.shm.mkdir(); self.shm_generation += 1
        def _close_shm(self):
            if self.shm.exists(): shutil.rmtree(self.shm)
        def close(self):
            assert not self.closed
            if self.close_error: raise TaskFSError('model unmount/detach unconfirmed')
            shutil.rmtree(self.folder); self.closed = True
            with state.lock: state.active -= 1
    def create(root, **kwargs):
        assert kwargs == {'extra_reserved_bytes': 1024**3}
        arena = Arena(); created.append(arena); return arena
    creation = Lock()
    def serial_create(*a, **k):
        with creation: return create(*a, **k)
    monkeypatch.setattr(poolmod.TaskFilesystem, 'create', serial_create)
    monkeypatch.setattr(poolmod, '_free_counts', lambda a: (1000 if a.capacity_ok else 999, 1000))
    def flush(arena):
        arena.verify(); state.flushes += 1
    monkeypatch.setattr(poolmod, '_drop_backing_cache', flush)
    yield created, state
    for arena in created:
        if arena.folder.exists(): shutil.rmtree(arena.folder)


@pytest.mark.parametrize('journal,kernel',[(False,False),(False,True),(True,False),(True,True)])
def test_live_shm_kernel_enable_requires_both_pool_flags(tmp_path,filesystem_model,monkeypatch,journal,kernel):
    from app import taskfs_identity
    factory=poolmod.TaskFilesystem.create;enabled=[];events=[]
    def create(*args,**kwargs):
        arena=factory(*args,**kwargs)
        def enable():enabled.append(arena);events.append('shm-kernel')
        arena.enable_live_shm_kernel_probes=enable
        return arena
    monkeypatch.setattr(poolmod.TaskFilesystem,'create',create)
    monkeypatch.setattr(poolmod.NativeJournalTaskFilesystem,'create',create)
    selected=[]
    def kernel_v1_create(*args,**kwargs):
        selected.append('v1-kernel')
        return create(*args,**kwargs)
    monkeypatch.setattr(poolmod.NativeKernelShmTaskFilesystem,'create',kernel_v1_create)
    def wrap(arena):events.append('outer-kernel');return arena
    monkeypatch.setattr(taskfs_identity,'KernelVerifiedTaskFilesystem',wrap)
    with poolmod.NativeTaskFSPool(tmp_path/'pool',shm_journal=journal,kernel_probes=kernel) as pool:
        with pool.lease() as invocation:invocation.actor_cleanup_confirmed=True
    assert len(enabled)==int(journal and kernel)
    assert selected==(['v1-kernel'] if kernel and not journal else [])
    assert events==(['shm-kernel'] if journal and kernel else [])+(['outer-kernel'] if kernel else [])


def test_job_reuses_only_empty_fresh_invocation_dirs_and_shm(tmp_path, filesystem_model):
    created, state = filesystem_model
    outside = tmp_path/'outside'; outside.mkdir(); (outside/'secret').write_text('keep')
    with poolmod.NativeTaskFSPool(tmp_path/'pool') as pool:
        with pool.lease() as first:
            first.mount_shm(1024)
            old = first.directory
            for root in (first.work, first.box, first.tmp, first.streams):
                (root/'.hidden-secret').write_bytes(b'first actor')
            (first.work/'external').symlink_to(outside, target_is_directory=True)
            (first.shm/'secret').write_text('ram')
        assert not old.exists() and not created[0].shm.exists()
        with pool.lease() as second:
            assert second.directory != old
            assert len(created) == 1
            assert all(not list(p.iterdir()) for p in (second.work, second.box, second.tmp, second.streams))
            second.mount_shm(1024)
            assert not list(second.shm.iterdir())
        assert pool.stats['reused'] == 1 and pool.stats['resets'] == 2
    assert state.active == 0 and (outside/'secret').read_text() == 'keep'
    assert state.flushes == 2 and created[0].shm_generation == 2


def test_parallel_and_serial_confirmation_never_create_a_third_arena(tmp_path, filesystem_model):
    created, state = filesystem_model
    with poolmod.NativeTaskFSPool(tmp_path/'pool', max_arenas=2) as pool:
        def invoke(index):
            with pool.lease() as invocation:
                (invocation.work/'case').write_text(str(index)); time.sleep(.01)
        with ThreadPoolExecutor(max_workers=6) as executor:
            list(executor.map(invoke, range(12)))
        invoke('serial TLE confirmation')
        assert len(created) == 2 and state.peak == 2
        assert pool.stats['peak_arenas'] == 2 and pool.stats['leases'] == 13
    assert state.active == 0


def test_residual_capacity_discards_before_replacement_without_changing_result(tmp_path, filesystem_model):
    created, state = filesystem_model
    with poolmod.NativeTaskFSPool(tmp_path/'pool', max_arenas=1) as pool:
        def first():
            with pool.lease():
                created[0].capacity_ok = False
                return 'accepted result already measured'
        assert first() == 'accepted result already measured'
        assert created[0].closed and state.active == 0
        with pool.lease() as fresh:
            assert len(created) == 2 and state.peak == 1
            assert not list(fresh.work.iterdir())
        assert pool.stats['fallbacks'] == 1


def test_many_hardlink_dirents_use_whole_filesystem_fallback_not_new_user_limit(tmp_path, monkeypatch, filesystem_model):
    created, state = filesystem_model
    monkeypatch.setattr(poolmod, 'DEFAULT_INODES', 4)
    with poolmod.NativeTaskFSPool(tmp_path/'pool') as pool:
        with pool.lease() as invocation:
            for number in range(5): (invocation.work/str(number)).write_text('x')
        assert created[0].closed and pool.stats['fallbacks'] == 1
    assert state.active == 0


@pytest.mark.parametrize('status', ['accepted','wrong_answer','runtime_error','time_limit_exceeded',
                                    'memory_limit_exceeded','output_limit_exceeded'])
def test_measured_status_does_not_control_or_skip_reset(tmp_path, filesystem_model, status):
    with poolmod.NativeTaskFSPool(tmp_path/'pool') as pool:
        with pool.lease() as invocation:
            (invocation.work/'data').write_text(status)
            result = {'status': status}
        assert result == {'status': status} and pool.stats['resets'] == 1


def test_unconfirmed_actor_or_fd_cleanup_preserves_arena_and_quarantines(tmp_path, filesystem_model):
    created, state = filesystem_model
    pool = poolmod.NativeTaskFSPool(tmp_path/'pool')
    with pytest.raises(memory_pool.WorkerUnhealthyError):
        with pool.lease() as invocation:
            invocation.actor_cleanup_confirmed = False
    assert created[0].folder.exists() and not created[0].closed and state.flushes == 0
    with pytest.raises(memory_pool.WorkerUnhealthyError):
        with pool.lease(): pytest.fail('Unhealthy worker started another invocation')
    with pytest.raises(memory_pool.WorkerUnhealthyError): pool.close()
    assert created[0].folder.exists()


def test_changed_root_identity_is_never_destroyed_or_reused(tmp_path, filesystem_model):
    created, state = filesystem_model
    pool = poolmod.NativeTaskFSPool(tmp_path/'pool')
    with pytest.raises(memory_pool.WorkerUnhealthyError):
        with pool.lease() as invocation:
            invocation.directory.chmod(0o777)
    assert not created[0].closed and created[0].folder.exists()
    assert state.flushes == 0
    with pytest.raises(memory_pool.WorkerUnhealthyError): pool.close()


def test_ordinary_cancellation_still_cleans_before_propagating(tmp_path, filesystem_model):
    created, state = filesystem_model
    with pytest.raises(CancelledError):
        with poolmod.NativeTaskFSPool(tmp_path/'pool') as pool:
            with pool.lease() as invocation:
                (invocation.work/'secret').write_text('case')
                raise CancelledError('lease revoked after confirmed Isolate cleanup')
    assert state.active == 0 and all(a.closed for a in created)


def test_saturated_pool_wait_is_cancelled_without_another_filesystem(tmp_path, filesystem_model):
    created, state = filesystem_model
    cancel = Event()
    with poolmod.NativeTaskFSPool(tmp_path/'pool', max_arenas=1, cancelled=cancel.is_set) as pool:
        with pool.lease():
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(lambda: pool.lease().__enter__())
                time.sleep(.02); cancel.set()
                with pytest.raises(CancelledError): future.result(timeout=1)
        assert len(created) == 1 and state.peak == 1


def test_failed_cache_flush_preserves_unknown_memory_and_arena(tmp_path, monkeypatch, filesystem_model):
    created, state = filesystem_model
    def fail(arena): raise TaskFSError('flush unconfirmed')
    monkeypatch.setattr(poolmod, '_drop_backing_cache', fail)
    pool = poolmod.NativeTaskFSPool(tmp_path/'pool')
    with pytest.raises(memory_pool.WorkerUnhealthyError):
        with pool.lease(): pass
    assert not created[0].closed and created[0].folder.exists()
    with pytest.raises(memory_pool.WorkerUnhealthyError): pool.close()


def test_failed_discard_keeps_capacity_and_preserves_receipt(tmp_path, filesystem_model):
    created, state = filesystem_model
    pool = poolmod.NativeTaskFSPool(tmp_path/'pool')
    with pytest.raises(memory_pool.WorkerUnhealthyError):
        with pool.lease():
            created[0].capacity_ok = False; created[0].close_error = True
    assert created[0].folder.exists() and state.active == 1
    with pytest.raises(memory_pool.WorkerUnhealthyError): pool.close()


def test_capacity_admission_is_not_a_participant_failure_or_hidden_retry(tmp_path, monkeypatch, filesystem_model):
    def no_space(*a, **k): raise TaskFSCapacityError('reserve unavailable')
    monkeypatch.setattr(poolmod.TaskFilesystem, 'create', no_space)
    pool = poolmod.NativeTaskFSPool(tmp_path/'pool')
    with pytest.raises(TaskFSCapacityError):
        with pool.lease(): pytest.fail('No filesystem was admitted')
    memory_pool.check_healthy(); pool.close()


def test_each_job_closes_its_cache_and_next_job_uses_new_filesystem(tmp_path, filesystem_model):
    created, state = filesystem_model
    for _ in range(2):
        with poolmod.NativeTaskFSPool(tmp_path/'pool') as pool:
            with pool.lease(): pass
    assert len(created) == 2 and all(a.closed for a in created) and state.active == 0


def test_backing_flush_is_inner_syncfs_then_owned_fd_with_deadline(tmp_path, monkeypatch, filesystem_model):
    created, state = filesystem_model
    observed = []
    monkeypatch.setattr(poolmod, '_call', lambda name, *args: observed.append((name, args)))
    monkeypatch.setattr(poolmod, 'verify_flush_helper', lambda path: None)
    def child(command, **kwargs):
        assert command[0] == str(poolmod.FLUSH_HELPER) and len(command) == 2
        descriptor = kwargs['pass_fds'][0]
        assert str(descriptor) == command[-1] and kwargs['timeout'] == 15
        assert os.fstat(descriptor).st_ino == created[0].image_identity
        observed.append(('fd', descriptor))
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(poolmod.subprocess, 'run', child)
    with poolmod.NativeTaskFSPool(tmp_path/'pool') as pool:
        with pool.lease(): pass
        REAL_DROP_CACHE(created[0])
    assert observed[0] == ('sync', ('-f', created[0].mount_root))
    with pytest.raises(OSError): os.fstat(observed[1][1])


def test_backing_flush_timeout_closes_fd_and_never_claims_memory_was_freed(tmp_path, monkeypatch, filesystem_model):
    created, state = filesystem_model
    monkeypatch.setattr(poolmod, '_call', lambda *args: None)
    monkeypatch.setattr(poolmod, 'verify_flush_helper', lambda path: None)
    descriptors = []
    def child(command, **kwargs):
        descriptors.extend(kwargs['pass_fds'])
        raise subprocess.TimeoutExpired(command, kwargs['timeout'])
    monkeypatch.setattr(poolmod.subprocess, 'run', child)
    with poolmod.NativeTaskFSPool(tmp_path/'pool') as pool:
        with pool.lease(): pass
        with pytest.raises(TaskFSError, match='flush is unconfirmed'):
            REAL_DROP_CACHE(created[0])
        with pytest.raises(OSError): os.fstat(descriptors[0])


def test_quarantine_happens_before_real_memory_reservation_tokens_release(tmp_path, monkeypatch, filesystem_model):
    original_open = Path.open
    releases = []
    class ObservedToken:
        def __init__(self, wrapped): self.wrapped = wrapped
        def __getattr__(self, name): return getattr(self.wrapped, name)
        def close(self):
            releases.append(memory_pool._unhealthy.is_set())
            self.wrapped.close()
    def observed_open(path, *args, **kwargs):
        value = original_open(path, *args, **kwargs)
        return ObservedToken(value) if path.name.startswith('unit-') else value
    monkeypatch.setattr(Path, 'open', observed_open)
    pool = poolmod.NativeTaskFSPool(tmp_path/'pool')
    reservation = memory_pool.MemoryPool(tmp_path/'memory', 64)
    with pytest.raises(memory_pool.WorkerUnhealthyError):
        with reservation.stage(64):
            with pool.lease() as invocation: invocation.actor_cleanup_confirmed = False
    assert releases == [True]
    with pytest.raises(memory_pool.WorkerUnhealthyError): pool.close()


def test_closing_with_active_actor_quarantines_without_unmounting(tmp_path, filesystem_model):
    created, state = filesystem_model
    pool = poolmod.NativeTaskFSPool(tmp_path/'pool')
    with pytest.raises(memory_pool.WorkerUnhealthyError):
        with pool.lease(): pool.close()
    assert created[0].folder.exists() and not created[0].closed


def test_fatal_cause_is_bounded_before_future_harvest_without_actor_paths(tmp_path, capsys, filesystem_model):
    pool = poolmod.NativeTaskFSPool(tmp_path/'pool')
    try:
        try:
            raise OSError(5, 'user-controlled name must not appear', '/actor/secret')
        except OSError as underlying:
            raise TaskFSError('trusted diagnostic ' + 'x'*500) from underlying
    except TaskFSError as failure:
        with pytest.raises(memory_pool.WorkerUnhealthyError): pool._fatal('controlled-test', failure)
    output = capsys.readouterr().out
    assert 'TaskFSError' in output and 'OSError' in output and '"errno":5' in output
    assert '/actor/secret' not in output and 'user-controlled' not in output
    assert 'x'*241 not in output and memory_pool._unhealthy.is_set()
