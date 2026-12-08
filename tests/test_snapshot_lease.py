"""Explicit reader-token handoff, including retry after a failed with-exit."""
from concurrent.futures import ThreadPoolExecutor
import errno
import os
import threading

import pytest

import app.owned_capture as capture
from app.output_files import SnapshotBusy, SnapshotError


@pytest.fixture
def owned(tmp_path):
    root = tmp_path / 'spools'; root.mkdir(mode=0o700)
    handles = [os.fdopen(os.memfd_create('snapshot-lease-unit', os.MFD_CLOEXEC), 'w+b') for _ in range(2)]
    handles[0].write(b'full output\x00\xff')
    spool = capture.PrivateSpool(root, capture.CaptureOwner('job', 'attempt'))
    result = spool.capture(*handles, arena_device=os.fstat(handles[0].fileno()).st_dev,
                           actor_cleanup_confirmed=True).close_sources_and_adopt()
    try:
        yield result
    finally:
        # Quarantine-error tests perform their own explicitly verified recovery.
        if not spool._readers and not spool._cleanup_uncertain:
            result.close()
        for handle in handles: handle.close()


def test_explicit_snapshot_close_releases_both_fds_before_token(owned):
    before = len(os.listdir('/proc/self/fd'))
    lease = owned.snapshot_lease('stdout')
    assert owned.active_snapshot_leases == {'stdout': lease}
    assert len(os.listdir('/proc/self/fd')) == before + 2
    snapshot_fd, source_fd = lease.snapshot._fd, lease._descriptor
    assert not os.get_inheritable(snapshot_fd) and not os.get_inheritable(source_fd)
    assert lease.snapshot.read_at(0, 64) == b'full output\x00\xff'
    with pytest.raises(capture.CaptureBusy): owned.close()
    lease.close(); lease.close()
    assert lease.closed and not lease.quarantined and not owned.active_snapshot_leases
    for descriptor in (snapshot_fd, source_fd):
        with pytest.raises(OSError): os.fstat(descriptor)
    assert len(os.listdir('/proc/self/fd')) == before
    owned.close()


def test_busy_with_exit_retains_owner_handle_and_explicit_retry(owned):
    entered, release = threading.Event(), threading.Event()
    lease = owned.snapshot_lease('stdout')
    def active_reader():
        with lease.snapshot.operation():
            entered.set(); assert release.wait(3)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(active_reader)
        assert entered.wait(3)
        try:
            with pytest.raises(SnapshotBusy):
                with lease as snapshot:
                    assert snapshot.read_at(0, 4) == b'full'
            assert owned.active_snapshot_leases['stdout'] is lease
            assert not lease.closed and not lease.quarantined
            assert os.fstat(lease._descriptor) and os.fstat(lease.snapshot._fd)
            with pytest.raises(capture.CaptureBusy): owned.close()
        finally:
            release.set(); future.result(timeout=3)
    owned.active_snapshot_leases['stdout'].close()
    assert not owned.active_snapshot_leases
    owned.close()


def test_two_stream_leases_and_repeat_cycles_do_not_leak(owned):
    before = len(os.listdir('/proc/self/fd'))
    for _ in range(50):
        a, b = owned.snapshot_lease('stdout'), owned.snapshot_lease('stderr')
        with pytest.raises(capture.CaptureBusy): owned.snapshot_lease('stdout')
        with a as first, b as second:
            assert first.size_bytes == 13 and second.size_bytes == 0
        assert not owned.active_snapshot_leases
    assert len(os.listdir('/proc/self/fd')) == before


def test_consumer_exception_closes_snapshot_before_owner_can_delete(owned):
    with pytest.raises(ValueError):
        with owned.snapshot_lease('stdout'):
            raise ValueError('synthetic compare failure')
    assert not owned.active_snapshot_leases
    owned.close()


def test_initialize_failure_returns_registered_token_without_leak(owned, monkeypatch):
    before = len(os.listdir('/proc/self/fd'))
    import app.output_files as module
    def fail(_): raise SnapshotError('synthetic initialization failure')
    monkeypatch.setattr(module, '_regular', fail)
    with pytest.raises(SnapshotError, match='initialization'):
        owned.snapshot_lease('stdout')
    assert not owned.active_snapshot_leases and len(os.listdir('/proc/self/fd')) == before


def test_initialize_verification_and_ambiguous_dup_close_keep_token(owned, monkeypatch):
    import app.output_files as files
    original_fstat, original_close = os.fstat, os.close
    calls, target = [], []
    original_dup = files.fcntl.fcntl
    def duplicate(fd, command, *args):
        result = original_dup(fd, command, *args)
        if command == files.fcntl.F_DUPFD_CLOEXEC:
            target.append(result)
        return result
    def fail_duplicate_stat(fd):
        if target and fd == target[0]: raise OSError(errno.EIO, 'synthetic duplicate verification error')
        return original_fstat(fd)
    def fail_duplicate_close(fd):
        if target and fd == target[0]:
            calls.append(fd); original_close(fd)
            raise OSError(errno.EIO, 'synthetic ambiguous close')
        original_close(fd)
    with monkeypatch.context() as patch:
        patch.setattr(files.fcntl, 'fcntl', duplicate)
        patch.setattr(os, 'fstat', fail_duplicate_stat)
        patch.setattr(os, 'close', fail_duplicate_close)
        with pytest.raises(SnapshotError, match='unconfirmed'):
            owned.snapshot_lease('stdout')
    lease = owned.active_snapshot_leases['stdout']
    assert lease.quarantined and not lease.closed and calls == target
    with pytest.raises(SnapshotError, match='quarantine'): lease.close()
    original_close(lease._descriptor)
    spool = owned._spool
    spool._readers.clear(); owned._snapshot_leases.clear(); spool.close()


def test_verification_before_snapshot_init_retains_ambiguous_open_fd(owned, monkeypatch):
    original_open, original_stat, original_close = os.open, os.fstat, os.close
    target, calls = [], []
    def opened(name, *args, **kwargs):
        result = original_open(name, *args, **kwargs)
        if name == 'stdout': target.append(result)
        return result
    def stat_fail(fd):
        if target and fd == target[0]: raise OSError(errno.EIO, 'synthetic pre-snapshot verification failure')
        return original_stat(fd)
    def close_fail(fd):
        if target and fd == target[0]:
            calls.append(fd); original_close(fd)
            raise OSError(errno.EIO, 'synthetic close ambiguity')
        original_close(fd)
    with monkeypatch.context() as patch:
        patch.setattr(os,'open',opened); patch.setattr(os,'fstat',stat_fail); patch.setattr(os,'close',close_fail)
        with pytest.raises(SnapshotError, match='unconfirmed'): owned.snapshot_lease('stdout')
    lease = owned.active_snapshot_leases['stdout']
    assert lease.quarantined and lease._snapshot is None and calls == target
    with pytest.raises(capture.CaptureBusy): owned.close()
    spool = owned._spool
    spool._readers.clear(); owned._snapshot_leases.clear(); spool.close()


def test_bounded_iterator_uses_same_retryable_owner_token(owned):
    iterator = owned.iter_chunks('stdout')
    assert next(iterator) == b'full output\x00\xff'
    lease = owned.active_snapshot_leases['stdout']
    with pytest.raises(SnapshotBusy): lease.close()
    assert not lease.closed and not lease.quarantined
    iterator.close()
    assert lease.closed and not owned.active_snapshot_leases


def test_spool_directory_close_cannot_report_success_after_ambiguous_close(owned, monkeypatch):
    spool = owned._spool
    target, original, calls = spool._directory_fd, os.close, []
    def close(fd):
        if fd == target:
            calls.append(fd); original(fd)
            raise OSError(errno.EIO,'synthetic directory close ambiguity')
        return original(fd)
    with monkeypatch.context() as patch:
        patch.setattr(os,'close',close)
        with pytest.raises(capture.CaptureCleanupError,match='directory close') as caught:
            owned.close()
    assert caught.value.spool_owner is spool and not spool.cleanup_confirmed
    assert target in spool._uncertain_fds and calls == [target]
    with pytest.raises(capture.CaptureCleanupError): owned.close()
    # The inode files were removed, but directory FD release is not asserted.
    if spool._root_fd is not None:
        original(spool._root_fd); spool._root_fd = None


@pytest.mark.parametrize('which', ['duplicate', 'source'])
def test_unknown_close_quarantines_without_retry_or_returning_token(owned, monkeypatch, which):
    lease = owned.snapshot_lease('stdout')
    snapshot_fd, source_fd = lease.snapshot._fd, lease._descriptor
    target = snapshot_fd if which == 'duplicate' else source_fd
    original, calls = os.close, []
    def uncertain(descriptor):
        if descriptor == target:
            calls.append(descriptor)
            original(descriptor)  # Linux-style ambiguity: the FD is already gone.
            raise OSError(errno.EIO, 'synthetic ambiguous close')
        return original(descriptor)
    with monkeypatch.context() as patch:
        patch.setattr(os, 'close', uncertain)
        with pytest.raises(SnapshotError, match='unconfirmed'): lease.close()
        with pytest.raises(SnapshotError, match='quarantine'): lease.close()
    assert calls == [target] and lease.quarantined and not lease.closed
    assert owned.active_snapshot_leases['stdout'] is lease
    with pytest.raises(capture.CaptureBusy): owned.close()
    # Test-only exact recovery; production intentionally has no guessed retry.
    for descriptor in (snapshot_fd, source_fd):
        try: original(descriptor)
        except OSError as error: assert error.errno == errno.EBADF
    spool = owned._spool
    spool._readers.clear(); owned._snapshot_leases.clear()
    spool.close()
