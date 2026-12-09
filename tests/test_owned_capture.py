from concurrent.futures import CancelledError, ThreadPoolExecutor
import errno
import hashlib
import io
import os
from pathlib import Path
import shutil
import stat
import tempfile
import threading

import pytest

import app.owned_capture as capture


@pytest.fixture
def root(tmp_path):
    directory = tmp_path/'spools'
    directory.mkdir(mode=0o700)
    return directory


@pytest.fixture
def streams():
    """Anonymous regular FD models the normal nlink=0 arena output handles.

    memfd and pytest's disk directory have different st_dev without mounts.
    The module does not itself treat memfd as an approved production arena.
    """
    handles = []
    for name in ('stdout', 'stderr'):
        descriptor = os.memfd_create('capture-unit-'+name, os.MFD_CLOEXEC)
        handles.append(os.fdopen(descriptor, 'w+b'))
    try:
        yield handles
    finally:
        for handle in handles:
            handle.close()


def new(root, *, job='job', attempt='attempt', **kwargs):
    return capture.PrivateSpool(root, capture.CaptureOwner(job, attempt), **kwargs)


def copy(spool, streams, **kwargs):
    return spool.capture(*streams, arena_device=os.fstat(streams[0].fileno()).st_dev,
                         actor_cleanup_confirmed=True, **kwargs)


def put(stream, body):
    stream.write(body); stream.flush()


def test_full_bytes_nul_invalid_utf8_and_bounded_preview(root, streams):
    body = (b'\x00\xff\xfe\r\n'+bytes(range(256)))*2000
    put(streams[0], body); put(streams[1], b'warning\x00\xff')
    spool = new(root)
    pending = copy(spool, streams)
    assert not any(handle.closed for handle in streams)
    assert os.fstat(streams[0].fileno()).st_nlink == 0
    owned = pending.close_sources_and_adopt()
    assert all(handle.closed for handle in streams)
    assert owned.owner == capture.CaptureOwner('job', 'attempt')
    assert b''.join(owned.iter_chunks('stdout')) == body
    assert b''.join(owned.iter_chunks('stderr')) == b'warning\x00\xff'
    assert owned.info['stdout'] == capture.CaptureInfo(len(body), hashlib.sha256(body).hexdigest())
    assert owned.preview('stdout', 19) == body[:19]
    assert len(owned.preview('stdout')) == capture.PREVIEW_LIMIT_BYTES
    assert stat.S_IMODE((spool.directory/'stdout').stat().st_mode) == 0o400
    assert stat.S_IMODE(spool.directory.stat().st_mode) == 0o700
    owned.close(); owned.close()
    assert spool.cleanup_confirmed and not list(root.iterdir())


def test_unflushed_python_buffer_is_included_in_full_snapshot(root, streams):
    streams[0].write(b'not-yet-flushed')
    spool = new(root); pending = copy(spool, streams)
    owned = pending.close_sources_and_adopt()
    assert b''.join(owned.iter_chunks('stdout')) == b'not-yet-flushed'
    owned.close()


def test_named_regular_sources_with_one_link_are_supported(root):
    with tempfile.TemporaryDirectory(dir='/dev/shm',prefix='zoj-capture-unit-') as directory:
        path = Path(directory)
        if path.stat().st_dev == root.stat().st_dev:
            pytest.skip('Local named-source device is not distinct from the spool device')
        values = [(path/name).open('w+b') for name in ('stdout','stderr')]
        try:
            put(values[0],b'named regular output')
            assert os.fstat(values[0].fileno()).st_nlink == 1
            spool = new(root); owned = copy(spool,values).close_sources_and_adopt()
            assert b''.join(owned.iter_chunks('stdout')) == b'named regular output'
            owned.close()
        finally:
            for value in values: value.close()


def test_no_consumer_capture_until_original_sources_released(root, streams, monkeypatch):
    spool = new(root); pending = copy(spool, streams)
    original = capture.OwnedCapture
    def construct(*args):
        assert all(handle.closed for handle in streams)
        return original(*args)
    monkeypatch.setattr(capture, 'OwnedCapture', construct)
    owned = pending.close_sources_and_adopt()
    with pytest.raises(capture.CaptureBusy): pending.close_sources_and_adopt()
    pending.close()  # Producer no longer owns deletion after the handoff.
    assert spool.directory.exists()
    owned.close()


def test_abort_before_adoption_leaves_originals_caller_owned(root, streams):
    put(streams[0], b'full')
    spool = new(root); pending = copy(spool, streams)
    pending.close()
    assert not any(handle.closed for handle in streams)
    assert spool.cleanup_confirmed and not list(root.iterdir())
    with pytest.raises(capture.CaptureBusy): pending.close_sources_and_adopt()


def test_external_source_close_is_not_silently_adopted(root, streams):
    spool = new(root); pending = copy(spool, streams)
    streams[0].close()
    with pytest.raises(capture.CaptureIdentityError, match='outside'):
        pending.close_sources_and_adopt()
    assert not streams[1].closed and spool.cleanup_confirmed


def test_buffered_mutation_after_copy_rejects_handoff(root, streams):
    put(streams[0], b'old')
    spool = new(root); pending = copy(spool, streams)
    streams[0].write(b'changed')  # Must flush and detect this before close.
    with pytest.raises(capture.CaptureIdentityError, match='changed'):
        pending.close_sources_and_adopt()
    assert spool.cleanup_confirmed and not any(h.closed for h in streams)


@pytest.mark.parametrize('phase', ['copy','adopt'])
def test_flush_failure_is_typed_and_never_transfers_ownership(root, streams, phase):
    class FlushFailure(io.IOBase):
        fail = phase == 'copy'
        def fileno(self): return streams[0].fileno()
        def flush(self):
            if self.fail: raise OSError(errno.EIO, 'synthetic buffered flush failure')
            streams[0].flush()
    wrapped = FlushFailure()
    spool = new(root)
    try:
        if phase == 'copy':
            with pytest.raises(capture.CaptureSourceError,match='flush is unconfirmed'):
                spool.capture(wrapped, streams[1], arena_device=os.fstat(streams[0].fileno()).st_dev,
                              actor_cleanup_confirmed=True)
        else:
            pending = spool.capture(wrapped, streams[1], arena_device=os.fstat(streams[0].fileno()).st_dev,
                                    actor_cleanup_confirmed=True)
            wrapped.fail = True
            with pytest.raises(capture.CaptureSourceError,match='flush is unconfirmed'):
                pending.close_sources_and_adopt()
        assert spool.cleanup_confirmed and not list(root.iterdir())
        assert not any(h.closed for h in streams) and not wrapped.closed
    finally:
        wrapped.fail = False
        wrapped.close()


def test_source_close_failure_does_not_create_owned_capture(root, streams):
    class RefusesClose(io.IOBase):
        def fileno(self): return streams[0].fileno()
        def flush(self): streams[0].flush()
        def close(self): raise OSError(errno.EIO, 'synthetic close failure')
    wrapped = RefusesClose()
    spool = new(root)
    pending = spool.capture(wrapped, streams[1], arena_device=os.fstat(streams[0].fileno()).st_dev,
                            actor_cleanup_confirmed=True)
    with pytest.raises(capture.CaptureIdentityError, match='release is unconfirmed'):
        pending.close_sources_and_adopt()
    assert not wrapped.closed and not streams[0].closed and streams[1].closed
    assert spool.cleanup_confirmed
    # Avoid a destructor using a dead underlying file; this is a test-only
    # close-failure proxy, not a production source object.
    wrapped.close = lambda: None


@pytest.mark.parametrize('size', [0, capture.STREAM_LIMIT_BYTES-1, capture.STREAM_LIMIT_BYTES])
def test_real_stream_limit_full_bytes_are_copied_without_truncation(root, streams, size):
    if shutil.disk_usage(root).free < 3*capture.STREAM_LIMIT_BYTES:
        pytest.skip('Insufficient local temporary disk for the real legal-limit copy test')
    os.ftruncate(streams[0].fileno(), size)  # Sparse input; destination writes every byte.
    spool = new(root); pending = copy(spool, streams)
    owned = pending.close_sources_and_adopt()
    actual, digest, largest = 0, hashlib.sha256(), 0
    for block in owned.iter_chunks('stdout'):
        actual += len(block); digest.update(block); largest = max(largest, len(block))
    assert actual == size and largest <= capture.CHUNK_BYTES
    assert digest.hexdigest() == owned.info['stdout'].sha256
    assert (spool.directory/'stdout').stat().st_size == size
    owned.close(); assert not list(root.iterdir())


@pytest.mark.parametrize('stream', [0,1])
def test_one_byte_over_limit_rejects_with_exact_ole_evidence(root, streams, stream):
    size = capture.STREAM_LIMIT_BYTES+1
    os.ftruncate(streams[stream].fileno(), size)
    spool = new(root)
    with pytest.raises(capture.CaptureLimitExceeded) as error:
        copy(spool, streams)
    assert error.value.actual_bytes == size and error.value.stream == ('stdout','stderr')[stream]
    assert not any(handle.closed for handle in streams)
    assert spool.cleanup_confirmed and not list(root.iterdir())


def test_both_streams_can_reach_the_independent_limit(root, streams):
    if shutil.disk_usage(root).free < 4*capture.STREAM_LIMIT_BYTES:
        pytest.skip('Insufficient local temporary disk for both legal-limit streams')
    for stream in streams: os.ftruncate(stream.fileno(), capture.STREAM_LIMIT_BYTES)
    spool = new(root); owned = copy(spool, streams).close_sources_and_adopt()
    assert sum(row.size_bytes for row in owned.info.values()) == 2*capture.STREAM_LIMIT_BYTES
    for name in ('stdout','stderr'):
        assert sum(map(len, owned.iter_chunks(name))) == capture.STREAM_LIMIT_BYTES
    owned.close()


def test_copy_and_reader_never_request_unbounded_io(root, streams, monkeypatch):
    body = b'ab'*100000
    put(streams[0],body)
    original, calls = os.pread, []
    def bounded(fd, count, offset):
        assert 0 < count <= capture.CHUNK_BYTES
        calls.append(count); return original(fd,count,offset)
    monkeypatch.setattr(capture.os,'pread',bounded)
    spool = new(root); owned = copy(spool, streams).close_sources_and_adopt()
    assert b''.join(owned.iter_chunks('stdout')) == body and len(calls) >= 8
    owned.close()


def test_short_writes_are_completed_and_zero_write_aborts(root, streams, monkeypatch):
    put(streams[0], b'0123456789'*1000)
    original = os.write
    monkeypatch.setattr(capture.os,'write',lambda fd,body: original(fd,body[:31]))
    spool = new(root); owned = copy(spool, streams).close_sources_and_adopt()
    assert b''.join(owned.iter_chunks('stdout')) == b'0123456789'*1000
    owned.close()
    monkeypatch.setattr(capture.os,'write',original)
    # A fresh owner pair is needed after source release.


def test_enospc_after_partial_copy_cleans_exact_spool(root, streams, monkeypatch):
    put(streams[0],b'x'*(capture.CHUNK_BYTES*3))
    spool = new(root); original = os.write; written = 0
    def fail(fd, body):
        nonlocal written
        if written >= capture.CHUNK_BYTES: raise OSError(errno.ENOSPC, 'synthetic full disk')
        count = original(fd,body); written += count; return count
    monkeypatch.setattr(capture.os,'write',fail)
    with pytest.raises(OSError) as error: copy(spool, streams)
    assert error.value.errno == errno.ENOSPC and spool.cleanup_confirmed
    assert not list(root.iterdir()) and not any(h.closed for h in streams)


def test_source_mutation_during_bounded_copy_aborts_the_snapshot(root, streams, monkeypatch):
    put(streams[0],b'x'*(capture.CHUNK_BYTES*2))
    original = os.pread; changed = False
    def mutate(fd, count, offset):
        nonlocal changed
        body = original(fd,count,offset)
        if not changed:
            changed = True; os.pwrite(fd,b'y',capture.CHUNK_BYTES+1)
        return body
    monkeypatch.setattr(capture.os,'pread',mutate)
    spool = new(root)
    with pytest.raises(capture.CaptureIdentityError,match='changed while copied'):
        copy(spool,streams)
    assert spool.cleanup_confirmed and not list(root.iterdir())
    assert not any(value.closed for value in streams)


def test_destination_fsync_error_cleans_partial_spool_without_adoption(root, streams, monkeypatch):
    put(streams[0],b'data')
    spool = new(root); original = os.fsync; failed = False
    def fail_once(fd):
        nonlocal failed
        if not failed:
            failed = True; raise OSError(errno.EIO,'synthetic fsync failure')
        return original(fd)
    monkeypatch.setattr(capture.os,'fsync',fail_once)
    with pytest.raises(OSError) as error: copy(spool,streams)
    assert error.value.errno == errno.EIO and spool.cleanup_confirmed
    assert not list(root.iterdir()) and not any(value.closed for value in streams)


def test_zero_write_cannot_spin_forever(root, streams, monkeypatch):
    put(streams[0], b'data')
    spool = new(root)
    monkeypatch.setattr(capture.os,'write',lambda *a:0)
    with pytest.raises(OSError) as error: copy(spool, streams)
    assert error.value.errno == errno.EIO and spool.cleanup_confirmed


@pytest.mark.parametrize('cancel_phase', ['copy','adopt','read'])
def test_cooperative_cancellation_has_no_spool_or_reader_leak(root, streams, cancel_phase):
    put(streams[0],b'x'*(capture.CHUNK_BYTES*3))
    cancelled = threading.Event()
    spool = new(root)
    if cancel_phase == 'copy':
        calls = 0
        def cancel():
            nonlocal calls
            calls += 1; return calls >= 5
        with pytest.raises(CancelledError): copy(spool,streams,cancelled=cancel)
        assert not any(h.closed for h in streams)
    elif cancel_phase == 'adopt':
        pending = copy(spool,streams,cancelled=cancelled.is_set)
        cancelled.set()
        with pytest.raises(CancelledError): pending.close_sources_and_adopt()
        assert not any(h.closed for h in streams)
    else:
        owned = copy(spool,streams).close_sources_and_adopt()
        iterator = owned.iter_chunks('stdout',cancelled=cancelled.is_set)
        assert len(next(iterator)) == capture.CHUNK_BYTES
        cancelled.set()
        with pytest.raises(CancelledError): next(iterator)
        owned.close()
    assert spool.cleanup_confirmed and not list(root.iterdir())


def test_concurrent_reader_and_close_do_not_reuse_or_close_live_fd(root, streams):
    put(streams[0],b'x'*(capture.CHUNK_BYTES*2)); put(streams[1],b'y'*(capture.CHUNK_BYTES*2))
    spool = new(root); owned = copy(spool,streams).close_sources_and_adopt()
    entered, release = threading.Event(), threading.Event()
    def reader():
        iterator = owned.iter_chunks('stdout')
        try:
            assert next(iterator) == b'x'*capture.CHUNK_BYTES
            entered.set(); assert release.wait(3)
            assert b''.join(iterator) == b'x'*capture.CHUNK_BYTES
        finally: iterator.close()
    with ThreadPoolExecutor(max_workers=1) as workers:
        future = workers.submit(reader); assert entered.wait(3)
        with pytest.raises(capture.CaptureBusy): owned.close()
        with pytest.raises(capture.CaptureBusy): next(owned.iter_chunks('stdout'))
        assert b''.join(owned.iter_chunks('stderr')) == b'y'*(capture.CHUNK_BYTES*2)
        assert spool.directory.exists()
        release.set(); future.result(timeout=3)
    owned.close(); assert spool.cleanup_confirmed


def test_independent_jobs_and_attempts_are_disjoint_under_concurrency(root):
    def work(number):
        a, b = [os.fdopen(os.memfd_create('parallel',os.MFD_CLOEXEC),'w+b') for _ in range(2)]
        try:
            put(a,str(number).encode())
            spool = new(root,job='same-job',attempt='attempt-'+str(number))
            owned = copy(spool,[a,b]).close_sources_and_adopt()
            assert b''.join(owned.iter_chunks('stdout')) == str(number).encode()
            name = spool.name; owned.close(); return name
        finally: a.close(); b.close()
    with ThreadPoolExecutor(max_workers=4) as workers:
        names = list(workers.map(work,range(20)))
    assert len(set(names)) == 20 and not list(root.iterdir())


@pytest.mark.parametrize('change', ['replace','symlink','hardlink','unknown'])
def test_cleanup_never_deletes_foreign_entries(root, streams, tmp_path, change):
    spool = new(root); pending = copy(spool,streams)
    path = spool.directory/'stdout'; foreign = tmp_path/'foreign'; foreign.write_bytes(b'private-foreign')
    if change == 'replace':
        path.rename(tmp_path/'original-owned-inode')
        path.write_bytes(b'foreign-replacement')
    elif change == 'symlink': path.unlink(); path.symlink_to(foreign)
    elif change == 'hardlink': os.link(path,tmp_path/'second-link')
    else: (spool.directory/'unknown').write_bytes(b'unknown')
    with pytest.raises(capture.CaptureCleanupError): pending.close()
    assert foreign.read_bytes() == b'private-foreign' and spool.directory.exists()
    assert not spool.cleanup_confirmed
    with pytest.raises(capture.CaptureCleanupError): spool.close()


def test_sealed_output_mutation_rejects_reads(root, streams):
    put(streams[0],b'old')
    spool = new(root); owned = copy(spool,streams).close_sources_and_adopt()
    path = spool.directory/'stdout'; path.chmod(0o600); path.write_bytes(b'new')
    with pytest.raises(capture.CaptureIdentityError): b''.join(owned.iter_chunks('stdout'))
    owned.close()


def test_sealed_snapshot_change_during_read_releases_reader_fd(root, streams):
    put(streams[0],b'x'*(capture.CHUNK_BYTES*2))
    spool = new(root); owned = copy(spool,streams).close_sources_and_adopt()
    iterator = owned.iter_chunks('stdout')
    assert len(next(iterator)) == capture.CHUNK_BYTES
    path = spool.directory/'stdout'; path.chmod(0o600)
    with path.open('r+b') as writer: writer.write(b'y')
    with pytest.raises(capture.CaptureIdentityError,match='changed while read'):
        b''.join(iterator)
    owned.close(); assert spool.cleanup_confirmed


@pytest.mark.parametrize('maximum', [-1, capture.PREVIEW_LIMIT_BYTES+1, True])
def test_preview_limit_cannot_be_bypassed(root, streams, maximum):
    spool = new(root); owned = copy(spool,streams).close_sources_and_adopt()
    with pytest.raises(ValueError): owned.preview('stdout',maximum)
    with pytest.raises(ValueError): owned.preview('not-a-stream',0)
    owned.close()
    with pytest.raises(capture.CaptureBusy): owned.preview('stdout',0)


@pytest.mark.parametrize('reason', ['actor','same-device','quota','same-inode','source-link'])
def test_invalid_copy_conditions_fail_without_ownership_transfer(root, streams, tmp_path, reason):
    put(streams[0],b'data')
    spool = new(root,max_bytes=1 if reason == 'quota' else 2*capture.STREAM_LIMIT_BYTES)
    args = dict(arena_device=os.fstat(streams[0].fileno()).st_dev,actor_cleanup_confirmed=True)
    values = streams
    if reason == 'actor': args['actor_cleanup_confirmed'] = False
    if reason == 'same-device': args['arena_device'] = root.stat().st_dev
    if reason == 'same-inode': values = [streams[0],streams[0]]
    if reason == 'source-link':
        disk = tmp_path/'named-source'; disk.write_bytes(b'data'); os.link(disk,tmp_path/'source-alias')
        named = disk.open('r+b'); values = [named,streams[1]]
    try:
        with pytest.raises(capture.CaptureIdentityError): spool.capture(*values,**args)
        assert not any(h.closed for h in streams) and spool.cleanup_confirmed
    finally:
        if reason == 'source-link': named.close()


def test_originals_external_dup_is_outside_tracked_scope(root, streams):
    put(streams[0],b'source')
    alias = os.dup(streams[0].fileno())
    try:
        spool = new(root); owned = copy(spool,streams).close_sources_and_adopt()
        assert all(h.closed for h in streams)
        assert os.pread(alias,6,0) == b'source'  # This module cannot prove no caller aliases.
        owned.close()
    finally: os.close(alias)


def test_repeated_capture_read_cancel_and_cleanup_has_no_fd_growth(root):
    before = len(list(Path('/proc/self/fd').iterdir()))
    for number in range(60):
        values = [os.fdopen(os.memfd_create('repeat',os.MFD_CLOEXEC),'w+b') for _ in range(2)]
        try:
            put(values[0],b'x'*1000)
            spool = new(root,attempt='repeat-'+str(number)); pending = copy(spool,values)
            if number%2:
                pending.close()
            else:
                owned = pending.close_sources_and_adopt()
                assert sum(map(len,owned.iter_chunks('stdout'))) == 1000
                owned.close()
        finally:
            for value in values: value.close()
    assert len(list(Path('/proc/self/fd').iterdir())) == before and not list(root.iterdir())


def test_root_and_owner_reject_symlinks_permissions_and_path_escape(root, tmp_path):
    for job,attempt in [('../job','attempt'),('job','../attempt'),('job','a'*129),('','attempt')]:
        with pytest.raises(ValueError): capture.CaptureOwner(job,attempt)
    linked = tmp_path/'linked'; linked.symlink_to(root,target_is_directory=True)
    with pytest.raises(capture.CaptureIdentityError): new(linked)
    root.chmod(0o755)
    with pytest.raises(capture.CaptureIdentityError): new(root)
    root.chmod(0o700)
    assert not list(root.iterdir())


def test_module_is_disconnected_and_release_identity_includes_it():
    root = Path(__file__).parents[1]
    for name in ('executor.py','main.py','settings.py','native_taskfs_pool.py','memory_pool.py'):
        assert 'owned_capture' not in (root/'app'/name).read_text()
    assert '"owned_capture.py"' in (root/'app/runtime_policy.py').read_text()
    from app.version import AGENT_VERSION
    from scripts.check_agent_version import version_precedence
    assert version_precedence(AGENT_VERSION) >= version_precedence('0.4.2-dev.2')
