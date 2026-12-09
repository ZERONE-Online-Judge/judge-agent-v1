"""Regular private metadata only; no mount, loop, device or actor is opened."""
from concurrent.futures import ThreadPoolExecutor
import errno
import os
from threading import Event
from types import SimpleNamespace

import pytest

from app import taskfs
from test_taskfs import state
from test_taskfs_journal import make as journal_state


def fd_count():
    return len(os.listdir('/proc/self/fd'))


def observe_opens(monkeypatch):
    original, descriptors, calls = os.open, set(), []
    def opened(path, flags, *args, **kwargs):
        fd = original(path, flags, *args, **kwargs)
        if path == 'state.json' and kwargs.get('dir_fd') is not None:
            descriptors.add(fd)
            calls.append((fd, flags, kwargs['dir_fd']))
        return fd
    monkeypatch.setattr(os, 'open', opened)
    return descriptors, calls


def replace_state(arena):
    arena._state['extra_reserved_bytes'] = 3*1024**3
    arena._write()


@pytest.mark.parametrize('boundary', ['open', 'first_fstat', 'read', 'path_stat', 'path_stat_unlinked'])
def test_real_replace_discards_old_inode_and_reads_current_generation(tmp_path, monkeypatch, boundary):
    arena = state(tmp_path)
    baseline = fd_count()
    descriptors, opens = observe_opens(monkeypatch)
    fstat, pread, path_stat = os.fstat, os.pread, os.stat
    replaced = []
    def replace_once():
        if not replaced:
            replaced.append(True)
            replace_state(arena)
    open_file = os.open
    def opened(path, *args, **kwargs):
        if boundary == 'open' and path == 'state.json' and kwargs.get('dir_fd') is not None:
            replace_once()
        return open_file(path, *args, **kwargs)
    def inspected(fd):
        if boundary == 'first_fstat' and fd in descriptors:
            replace_once()
        return fstat(fd)
    def read(fd, count, offset):
        raw = pread(fd, count, offset)
        if boundary == 'read' and fd in descriptors:
            replace_once()
        return raw
    path_reads = []
    def listed(path, *args, **kwargs):
        is_state = path == 'state.json' and kwargs.get('dir_fd') is not None
        if is_state:
            path_reads.append(True)
        if is_state and boundary == 'path_stat' and len(path_reads) == 2:
            replace_once()
        if is_state and boundary == 'path_stat_unlinked' and len(path_reads) == 2:
            snapshot = os.dup(opens[-1][0])
            try:
                replace_once()
                old = fstat(snapshot)
                assert old.st_nlink == 0
                return old
            finally:
                os.close(snapshot)
        return path_stat(path, *args, **kwargs)
    monkeypatch.setattr(os, 'fstat', inspected)
    monkeypatch.setattr(os, 'open', opened)
    monkeypatch.setattr(os, 'pread', read)
    monkeypatch.setattr(os, 'stat', listed)
    restored = taskfs.TaskFilesystem.from_state(tmp_path, arena.token)
    assert replaced and len(opens) == 2
    assert restored._state == arena._state
    assert restored._state['extra_reserved_bytes'] == 3*1024**3
    required = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    assert all(flags & required == required for _, flags, _ in opens)
    assert fd_count() == baseline


@pytest.mark.parametrize('fault', ['same_unlinked', 'same_linked', 'mode', 'links', 'oversize', 'symlink', 'missing', 'denied'])
def test_zero_snapshot_is_discarded_and_only_fresh_safe_attempt_can_succeed(tmp_path, monkeypatch, fault):
    arena = state(tmp_path)
    baseline = fd_count()
    _, opens = observe_opens(monkeypatch)
    original, calls, old_info, linked_info = os.stat, [], [], []
    def listed(path, *args, **kwargs):
        if path != 'state.json' or kwargs.get('dir_fd') is None:
            return original(path, *args, **kwargs)
        calls.append(True)
        if len(calls) == 2:
            snapshot = os.dup(opens[-1][0])
            try:
                linked_info.append(os.fstat(snapshot))
                replace_state(arena)
                old_info.append(os.fstat(snapshot))
                assert old_info[0].st_nlink == 0
                return old_info[0]
            finally:
                os.close(snapshot)
        if len(calls) == 3:
            if fault == 'same_unlinked':
                return old_info[0]
            if fault == 'same_linked':
                assert linked_info[0].st_nlink == 1
                return linked_info[0]
            if fault == 'mode':
                arena.state_path.chmod(0o644)
            elif fault == 'links':
                os.link(arena.state_path, arena.folder/'alias')
            elif fault == 'oversize':
                arena.state_path.write_bytes(b'x'*4097)
            elif fault == 'symlink':
                arena.state_path.unlink();arena.state_path.symlink_to(arena.folder/'unknown')
            elif fault == 'missing':
                arena.state_path.unlink()
            elif fault == 'denied':
                raise PermissionError(errno.EACCES, 'injected')
        return original(path, *args, **kwargs)
    monkeypatch.setattr(os, 'stat', listed)
    if fault in {'same_unlinked', 'same_linked'}:
        # dev.27 permits another fresh open. It must never adopt the original
        # round's old bytes, even if a later sample looks linked/unchanged.
        restored = taskfs.TaskFilesystem.from_state(tmp_path, arena.token)
        assert restored._state == arena._state
        assert restored._state['extra_reserved_bytes'] == 3*1024**3
        assert len(opens) >= 2 and len(calls) >= 4
    else:
        with pytest.raises((taskfs.TaskFSIdentityError, OSError)):
            taskfs.TaskFilesystem.from_state(tmp_path, arena.token)
        assert len(calls) == 3 and len(opens) == 1
    assert fd_count() == baseline


def unlinked_metadata(arena):
    descriptor = os.open(arena.state_path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        arena._write()
        info = os.fstat(descriptor)
        assert info.st_nlink == 0
        return info
    finally:
        os.close(descriptor)


def test_permanent_zero_is_eight_discards_seven_yields_and_no_adoption(tmp_path, monkeypatch):
    arena = state(tmp_path)
    zero = unlinked_metadata(arena)
    baseline = fd_count()
    original, calls, sleeps = os.stat, [], []
    def listed(path, *args, **kwargs):
        if path == 'state.json' and kwargs.get('dir_fd') is not None:
            calls.append(True)
            return zero
        return original(path, *args, **kwargs)
    def sleep(seconds):
        assert seconds == 0 and fd_count() == baseline+1  # Only the directory pin.
        sleeps.append(True)
    monkeypatch.setattr(os, 'stat', listed)
    monkeypatch.setattr(taskfs.time, 'monotonic', lambda: 0.0)
    monkeypatch.setattr(taskfs.time, 'sleep', sleep)
    monkeypatch.setattr(os, 'pread', lambda *a: pytest.fail('Zero metadata cannot reach byte parsing'))
    with pytest.raises(taskfs.TaskFSIdentityError, match='replacement did not stabilize'):
        taskfs.TaskFilesystem.from_state(tmp_path, arena.token)
    assert len(calls) == 8 and len(sleeps) == 7
    assert fd_count() == baseline


@pytest.mark.parametrize('interrupt', [False, True])
def test_zero_yield_is_after_state_fd_close_and_is_bounded_or_cancellable(tmp_path, monkeypatch, interrupt):
    arena = state(tmp_path)
    baseline = fd_count()
    original_open, original_close, original_stat = os.open, os.close, os.stat
    active, calls, sleeps, clock = set(), [], [], [0.0]
    def opened(path, *args, **kwargs):
        fd = original_open(path, *args, **kwargs)
        if path == 'state.json' and kwargs.get('dir_fd') is not None:
            active.add(fd)
        return fd
    def close(fd):
        active.discard(fd)
        return original_close(fd)
    def listed(path, *args, **kwargs):
        if path == 'state.json' and kwargs.get('dir_fd') is not None:
            calls.append(True)
            if len(calls) == 2:
                return unlinked_metadata(arena)
        return original_stat(path, *args, **kwargs)
    def sleep(seconds):
        assert seconds == 0 and not active and fd_count() == baseline+1
        sleeps.append(True)
        if interrupt:
            raise KeyboardInterrupt('injected yield interruption')
        clock[0] = 0.101
    monkeypatch.setattr(os, 'open', opened)
    monkeypatch.setattr(os, 'close', close)
    monkeypatch.setattr(os, 'stat', listed)
    monkeypatch.setattr(taskfs.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(taskfs.time, 'sleep', sleep)
    if interrupt:
        with pytest.raises(KeyboardInterrupt):
            taskfs.TaskFilesystem.from_state(tmp_path, arena.token)
    else:
        with pytest.raises(taskfs.TaskFSIdentityError, match='publication retry budget expired'):
            taskfs.TaskFilesystem.from_state(tmp_path, arena.token)
    assert len(calls) == 2 and len(sleeps) == 1 and not active
    assert fd_count() == baseline


def test_zero_does_not_hide_a_changed_open_descriptor_identity(tmp_path, monkeypatch):
    arena = state(tmp_path)
    foreign = arena.folder/'foreign'
    foreign.write_bytes(b'{}');foreign.chmod(0o600)
    descriptor = os.open(foreign, os.O_RDONLY)
    try:
        foreign.unlink();other = os.fstat(descriptor)
    finally:
        os.close(descriptor)
    assert other.st_nlink == 0
    baseline = fd_count()
    descriptors, opens = observe_opens(monkeypatch)
    original, calls = os.fstat, []
    def inspected(fd):
        if fd in descriptors:
            calls.append(True)
            if len(calls) == 2:
                return other
        return original(fd)
    monkeypatch.setattr(os, 'fstat', inspected)
    monkeypatch.setattr(taskfs.time, 'sleep', lambda *_: pytest.fail('FD identity drift cannot be retried'))
    with pytest.raises(taskfs.TaskFSIdentityError, match='descriptor identity changed'):
        taskfs.TaskFilesystem.from_state(tmp_path, arena.token)
    assert len(opens) == 1 and fd_count() == baseline


def test_unlinked_old_json_is_discarded_before_parsing(tmp_path, monkeypatch):
    arena = state(tmp_path)
    arena.state_path.write_bytes(b'not-json')
    descriptors, opens = observe_opens(monkeypatch)
    original = os.fstat
    replaced = []
    def inspected(fd):
        if fd in descriptors and not replaced:
            replaced.append(True)
            replace_state(arena)
        return original(fd)
    monkeypatch.setattr(os, 'fstat', inspected)
    assert taskfs.TaskFilesystem.from_state(tmp_path, arena.token)._state == arena._state
    assert len(opens) == 2


def test_continuous_real_replacements_are_bounded_without_underaccounting(tmp_path, monkeypatch):
    arena = state(tmp_path)
    baseline = fd_count()
    _, opens = observe_opens(monkeypatch)
    original, replacements, path_reads = os.stat, [], []
    def listed(path, *args, **kwargs):
        if path == 'state.json' and kwargs.get('dir_fd') is not None:
            path_reads.append(True)
            if len(path_reads) % 2 == 0:
                arena._write()
                replacements.append(True)
        return original(path, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(os, 'stat', listed)
        with pytest.raises(taskfs.TaskFSIdentityError, match='replacement did not stabilize'):
            taskfs._extra_reservations(tmp_path)
    assert len(opens) == len(replacements) == 8
    assert taskfs._extra_reservations(tmp_path) == 1024**3
    assert fd_count() == baseline


@pytest.mark.parametrize('fault', ['mode', 'links', 'oversize', 'directory', 'fifo', 'symlink', 'uid'])
def test_stable_unsafe_state_is_rejected_without_retry(tmp_path, monkeypatch, fault):
    arena = state(tmp_path)
    baseline = fd_count()
    if fault == 'mode':
        arena.state_path.chmod(0o644)
    elif fault == 'links':
        os.link(arena.state_path, arena.folder/'alias')
    elif fault == 'oversize':
        arena.state_path.write_bytes(b' '*4097)
    elif fault in {'directory', 'fifo', 'symlink'}:
        arena.state_path.unlink()
        if fault == 'directory':
            arena.state_path.mkdir(mode=0o700)
        elif fault == 'fifo':
            os.mkfifo(arena.state_path, 0o600)
        else:
            target = arena.folder/'other'
            target.write_text('{}'); target.chmod(0o600)
            arena.state_path.symlink_to(target)
    descriptors, opens = observe_opens(monkeypatch)
    if fault == 'uid':
        original = os.fstat
        def inspected(fd):
            value = original(fd)
            if fd in descriptors:
                return SimpleNamespace(st_mode=value.st_mode, st_uid=os.geteuid()+1,
                                       st_nlink=value.st_nlink, st_size=value.st_size)
            return value
        monkeypatch.setattr(os, 'fstat', inspected)
    with pytest.raises((taskfs.TaskFSIdentityError, OSError)):
        taskfs.TaskFilesystem.from_state(tmp_path, arena.token)
    # Preserve the pre-open type/mode/size check as well as post-open identity.
    assert len(opens) == (1 if fault == 'uid' else 0)
    assert fd_count() == baseline


def test_replacement_with_unsafe_current_path_is_not_retried(tmp_path, monkeypatch):
    arena = state(tmp_path)
    _, opens = observe_opens(monkeypatch)
    original = os.pread
    def read(fd, count, offset):
        raw = original(fd, count, offset)
        replace_state(arena)
        arena.state_path.chmod(0o644)
        return raw
    monkeypatch.setattr(os, 'pread', read)
    with pytest.raises(taskfs.TaskFSIdentityError, match='Unsafe taskFS state'):
        taskfs.TaskFilesystem.from_state(tmp_path, arena.token)
    assert len(opens) == 1


def test_same_inode_write_is_not_treated_as_atomic_replacement(tmp_path, monkeypatch):
    arena = state(tmp_path)
    _, opens = observe_opens(monkeypatch)
    original = os.pread
    def read(fd, count, offset):
        raw = original(fd, count, offset)
        info = arena.state_path.stat()
        arena.state_path.write_bytes(raw)
        os.utime(arena.state_path, ns=(info.st_atime_ns, info.st_mtime_ns+1))
        return raw
    monkeypatch.setattr(os, 'pread', read)
    with pytest.raises(taskfs.TaskFSIdentityError, match='state changed while reading'):
        taskfs.TaskFilesystem.from_state(tmp_path, arena.token)
    assert len(opens) == 1


@pytest.mark.parametrize('fault', ['missing', 'path_error', 'short_read', 'folder_mode'])
def test_unproven_change_or_io_failure_never_triggers_retry(tmp_path, monkeypatch, fault):
    arena = state(tmp_path)
    baseline = fd_count()
    _, opens = observe_opens(monkeypatch)
    original = os.pread
    def read(fd, count, offset):
        assert count == 4097 and offset == 0
        raw = original(fd, count, offset)
        if fault == 'missing':
            arena.state_path.unlink()
        elif fault == 'path_error':
            def denied(*args, **kwargs):
                raise PermissionError(errno.EACCES, 'injected')
            monkeypatch.setattr(os, 'stat', denied)
        elif fault == 'short_read':
            return raw[:-1]
        elif fault == 'folder_mode':
            arena.folder.chmod(0o755)
        return raw
    monkeypatch.setattr(os, 'pread', read)
    with pytest.raises((taskfs.TaskFSIdentityError, OSError)):
        taskfs.TaskFilesystem.from_state(tmp_path, arena.token)
    assert len(opens) == 1 and fd_count() == baseline


def test_folder_replacement_cannot_supply_a_new_state(tmp_path, monkeypatch):
    arena = state(tmp_path)
    baseline = fd_count()
    _, opens = observe_opens(monkeypatch)
    original = os.pread
    def read(fd, count, offset):
        raw = original(fd, count, offset)
        arena.folder.rename(tmp_path/'old-folder')
        arena.folder.mkdir(mode=0o700)
        arena._write()
        return raw
    monkeypatch.setattr(os, 'pread', read)
    with pytest.raises(taskfs.TaskFSIdentityError, match='control directory changed'):
        taskfs.TaskFilesystem.from_state(tmp_path, arena.token)
    assert len(opens) == 1 and fd_count() == baseline
    assert (tmp_path/'old-folder'/'state.json').exists() and arena.state_path.exists()


@pytest.mark.parametrize('failure', [KeyboardInterrupt, OSError])
def test_read_interruption_closes_both_descriptors_without_retry(tmp_path, monkeypatch, failure):
    arena = state(tmp_path)
    baseline = fd_count()
    _, opens = observe_opens(monkeypatch)
    def read(*args):
        raise failure('injected')
    monkeypatch.setattr(os, 'pread', read)
    with pytest.raises(failure):
        taskfs.TaskFilesystem.from_state(tmp_path, arena.token)
    assert len(opens) == 1 and fd_count() == baseline


def test_uncertain_close_is_not_retried_or_closed_twice(tmp_path, monkeypatch):
    arena = state(tmp_path)
    baseline = fd_count()
    descriptors, opens = observe_opens(monkeypatch)
    original, closed = os.close, []
    def close(fd):
        closed.append(fd)
        original(fd)
        if fd in descriptors:
            raise OSError(errno.EIO, 'injected close uncertainty')
    monkeypatch.setattr(os, 'close', close)
    with pytest.raises(OSError):
        taskfs.TaskFilesystem.from_state(tmp_path, arena.token)
    assert len(opens) == 1 and len(closed) == len(set(closed)) == 2
    assert fd_count() == baseline


def test_mixed_v1_v2_readers_keep_exact_reservations_and_close_fds(tmp_path):
    legacy = state(tmp_path)
    native = journal_state(tmp_path)
    baseline = fd_count()
    try:
        assert taskfs._extra_reservations(tmp_path) == 2*1024**3
        replace_state(legacy)
        assert taskfs._extra_reservations(tmp_path) == 4*1024**3
        restored = taskfs.TaskFilesystem.from_state(tmp_path, native.token)
        assert type(restored) is taskfs.NativeJournalTaskFilesystem
        assert restored._state == native._state and restored._journal_fd is None
        assert fd_count() == baseline
    finally:
        os.close(native._journal_fd); native._journal_fd = None


def test_real_writer_and_reader_concurrency_never_adopts_unlinked_bytes(tmp_path):
    arena = state(tmp_path)
    baseline = fd_count()
    started, finished = Event(), Event()
    def writer():
        started.set()
        try:
            for index in range(100):
                arena._state['extra_reserved_bytes'] = (1 if index % 2 else 3)*1024**3
                arena._write()
        finally:
            finished.set()
    def reader():
        started.wait(5)
        accepted = 0
        while not finished.is_set() or accepted < 100:
            try:
                restored = taskfs.TaskFilesystem.from_state(tmp_path, arena.token)
            except taskfs.TaskFSIdentityError as error:
                assert str(error) in {'TaskFS state replacement did not stabilize',
                                      'TaskFS publication retry budget expired'}
            else:
                assert restored._state['extra_reserved_bytes'] in {1024**3, 3*1024**3}
                accepted += 1
        return accepted
    with ThreadPoolExecutor(max_workers=2) as pool:
        writes = pool.submit(writer)
        reads = pool.submit(reader)
        writes.result(timeout=10)
        assert reads.result(timeout=10) >= 100
    assert fd_count() == baseline
