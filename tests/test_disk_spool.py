from concurrent.futures import CancelledError, ThreadPoolExecutor
import ctypes
import errno
import fcntl
import gc
import hashlib
import os
from pathlib import Path
import tempfile
import threading
from unittest.mock import patch

import pytest

import app.disk_spool as disk
from app.owned_capture import CaptureOwner, PrivateSpool
from app.output_files import ExpectedOrigin, FileSnapshot, SnapshotBusy, SnapshotError, normalize_input_file
from app.workspace_registry import WorkspaceRegistry


MIB = 1024**2
OWNER = CaptureOwner('disk-job', 'attempt-1')


@pytest.fixture
def storage():
    # pytest tmp_path is tmpfs on this PC. Never use RAM to pretend that a
    # persistent physical disk reservation has been qualified.
    parent = Path('/data/project/zerone_online_judge/artifacts/judge-io-v1-20261207')
    if not parent.is_dir():
        parent = Path(__file__).resolve().parents[1]/'.pytest_cache'/'disk-reservations'
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='disk-reservation-test-', dir=parent) as temporary:
        root = Path(temporary); root.chmod(0o700)
        work = root/'job'; work.mkdir(mode=0o700)
        descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            try: disk._filesystem_type(descriptor)
            except disk.DiskReservationUnsupported as error:
                pytest.skip('A persistent ext4 fixture is required: ' + str(error))
        finally: os.close(descriptor)
        yield root, work


def reserve(storage, values=None, **kwargs):
    # Same-root standalone fixture; production uses exact work_root/.taskfs.
    return disk.DiskReservationSet.reserve(*storage, OWNER, values or {'normalized': MIB},
                                           workspace_root=storage[0], **kwargs)


def test_repeated_filesystem_checks_do_not_grow_pointer_cache(storage, monkeypatch):
    descriptor = os.open(storage[0], os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    before_fds = len(os.listdir('/proc/self/fd'))
    try:
        assert disk._filesystem_type(descriptor) == 'ext4'
        # Python 3.13 keeps a dict; 3.14 caches on the pointed-to type instead.
        # Observe actual POINTER inputs as well, without relying on that
        # private cache representation on newer test interpreters.
        cache = ctypes.__dict__.get('_pointer_type_cache')
        before = set(cache) if isinstance(cache, dict) else None
        pointer, observed_types = ctypes.POINTER, set()
        def observed(kind):
            observed_types.add(kind)
            return pointer(kind)
        monkeypatch.setattr(ctypes, 'POINTER', observed)
        for _ in range(128):
            assert disk._filesystem_type(descriptor) == 'ext4'
        gc.collect()
        assert len(observed_types) <= 1
        if before is not None:
            assert set(cache) == before
        assert len(os.listdir('/proc/self/fd')) == before_fds
    finally:
        os.close(descriptor)


def test_real_extents_logical_size_zero_and_exact_cleanup(storage):
    root, work = storage
    before = len(os.listdir('/proc/self/fd'))
    group = reserve(storage, {'normalized': MIB+1, 'empty': 0})
    assert group.info['normalized'].rounded_bytes >= MIB+1
    assert (work/'normalized').stat().st_size == 0
    assert (work/'normalized').stat().st_blocks*512 >= group.info['normalized'].rounded_bytes
    assert (work/'empty').stat().st_size == (work/'empty').stat().st_blocks == 0
    assert group.assert_reserved() and not group.cleanup_confirmed
    group.close(); group.close()
    assert group.cleanup_confirmed and not list(work.iterdir())
    assert len(os.listdir('/proc/self/fd')) == before
    # Only the canonical registry allocation lock was used: no fake task state.
    assert {p.name for p in (root/'.workspace-registry').iterdir()} == {'allocation.lock'}
    assert not list(root.glob('task-*'))


def test_tmpfs_is_rejected_before_any_fallocate_or_destination(monkeypatch):
    if not os.path.isdir('/dev/shm') or not os.access('/dev/shm',os.W_OK):
        pytest.skip('A writable existing tmpfs fixture is required')
    with tempfile.TemporaryDirectory(prefix='disk-reservation-ram-test-',dir='/dev/shm') as temporary:
        root = Path(temporary); root.chmod(0o700)
        work = root/'job'; work.mkdir(mode=0o700)
        called = []
        monkeypatch.setattr(disk, '_allocate', lambda *args: called.append(args))
        with pytest.raises(disk.DiskReservationUnsupported):
            disk.DiskReservationSet.reserve(root, work, OWNER, {'stdout': MIB}, workspace_root=root)
        assert not called and not list(work.iterdir())


@pytest.mark.parametrize('relative', ['../escape', '/absolute', 'a//b', './file', 'a/../b', 'bad\nname'])
def test_invalid_destination_paths_never_allocate(storage, relative, monkeypatch):
    called = []
    monkeypatch.setattr(disk, '_allocate', lambda *args: called.append(args))
    with pytest.raises(ValueError): reserve(storage, {relative: MIB})
    assert not called and not list(storage[1].iterdir())


@pytest.mark.parametrize('size', [-1, True, disk.FILE_LIMIT_BYTES+1, 1.5])
def test_per_file_limits_unchanged(storage, size):
    with pytest.raises(ValueError): reserve(storage, {'file': size})


def test_same_gate_and_existing_extra_recovery_floor(storage, monkeypatch):
    root, work = storage
    registry = WorkspaceRegistry(root)
    entered, allocated = threading.Event(), threading.Event()
    original = disk._allocate
    def observed(fd, size):
        entered.set(); original(fd, size); allocated.set()
    monkeypatch.setattr(disk, '_allocate', observed)
    monkeypatch.setattr(disk, '_extra_reservations', lambda path: 1024**3)
    with registry._open_lock('allocation.lock') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(reserve, storage)
            assert not entered.wait(.05) and not list(work.iterdir())
            fcntl.flock(lock, fcntl.LOCK_UN)
            group = future.result(timeout=5)
    assert allocated.is_set()
    group.close()
    monkeypatch.setattr(disk.DiskReservationSet, '_available', lambda _: disk.RECOVERY_RESERVE_BYTES+1024**3+MIB-1)
    with pytest.raises(disk.DiskReservationCapacity, match='recovery/extra'):
        reserve(storage)
    assert not list(work.iterdir())


@pytest.mark.parametrize('code,kind', [(errno.ENOSPC,disk.DiskReservationCapacity),
                                     (errno.EDQUOT,disk.DiskReservationCapacity),
                                     (errno.EOPNOTSUPP,disk.DiskReservationUnsupported),
                                     (errno.ENOSYS,disk.DiskReservationUnsupported)])
def test_partial_allocation_failure_has_confirmed_cleanup(storage, monkeypatch, code, kind):
    original, calls = disk._allocate, []
    def fail_second(fd, size):
        calls.append(fd)
        if len(calls) == 2: raise OSError(code, 'synthetic physical reservation failure')
        return original(fd, size)
    before = len(os.listdir('/proc/self/fd'))
    monkeypatch.setattr(disk, '_allocate', fail_second)
    with pytest.raises(kind): reserve(storage, {'first': MIB, 'second': MIB})
    assert len(calls) == 2 and not list(storage[1].iterdir())
    assert len(os.listdir('/proc/self/fd')) == before


def test_cancellation_after_first_extent_cleans_exact_created_files(storage, monkeypatch):
    original, flag = disk._allocate, []
    def allocate(fd,size): original(fd,size); flag.append(True)
    monkeypatch.setattr(disk, '_allocate', allocate)
    with pytest.raises(CancelledError):
        reserve(storage, {'first': MIB, 'second': MIB}, cancelled=lambda: bool(flag))
    assert len(flag) == 1 and not list(storage[1].iterdir())


def test_existing_destination_is_not_overwritten_or_deleted(storage):
    path = storage[1]/'second'; path.write_bytes(b'foreign')
    with pytest.raises(FileExistsError): reserve(storage, {'first': MIB, 'second': MIB})
    assert path.read_bytes() == b'foreign'
    assert {p.name for p in storage[1].iterdir()} == {'second'}


def test_symlink_directory_rejected_before_destination(storage):
    root, work = storage
    (root/'other').mkdir(mode=0o700)
    (work/'link').symlink_to(root/'other', target_is_directory=True)
    with pytest.raises(OSError): reserve(storage, {'link/file': MIB})
    assert not list((root/'other').iterdir())


def test_writer_normalization_keeps_extents_and_snapshot_busy_retry(storage):
    group = reserve(storage)
    descriptor = os.memfd_create('normalization-source', os.MFD_CLOEXEC)
    try:
        os.write(descriptor, b'\xef\xbb\xbfHello\xc2\xa0world\xef\xbb\xbf\xff')
        with FileSnapshot(descriptor) as source:
            writer = group.writer('normalized')
            with pytest.raises(disk.DiskReservationBusy): group.close()
            with pytest.raises(disk.DiskReservationBusy): group.actor_ready()
            with writer:
                result = writer.normalize(source, origin=ExpectedOrigin.FILE_BACKED)
            assert result.size_bytes == len(b'Hello world\xff')
        assert group.assert_reserved() and group.actor_ready()
        lease = group.snapshot_lease('normalized')
        with lease.snapshot.operation():
            with pytest.raises(Exception, match='active'): lease.close()
        assert lease in group.active_leases
        with pytest.raises(disk.DiskReservationBusy): group.close()
        with pytest.raises(disk.DiskReservationBusy): group.actor_ready()
        assert lease.snapshot.read_at(0, 64) == b'Hello world\xff'
        lease.close(); assert not group.active_leases
        group.close(); assert group.cleanup_confirmed
    finally: os.close(descriptor)


def test_normalizer_rollback_releases_extents_but_never_reports_ready(storage):
    group = reserve(storage)
    source_fd = os.memfd_create('normalization-cancel', os.MFD_CLOEXEC)
    os.write(source_fd, b'x'*(128*1024))
    writer = group.writer('normalized')
    checks = []
    def cancelled(): checks.append(1); return len(checks) > 3
    try:
        with FileSnapshot(source_fd) as source:
            with pytest.raises(CancelledError):
                writer.normalize(source, origin=ExpectedOrigin.INLINE_UTF8, cancelled=cancelled)
        assert (storage[1]/'normalized').stat().st_size == 0
        assert (storage[1]/'normalized').stat().st_blocks == 0
        with pytest.raises(disk.DiskReservationLost): writer.close()
        assert writer.closed and not group.active_leases
        with pytest.raises(disk.DiskReservationLost): group.assert_reserved()
        with pytest.raises(disk.DiskReservationLost): group.actor_ready()
        with pytest.raises(disk.DiskReservationLost): group.writer('normalized')
        group.close(); assert group.cleanup_confirmed
    finally: os.close(source_fd)


def test_changed_destination_is_preserved_and_not_capacity_fallback(storage):
    group = reserve(storage)
    path = storage[1]/'normalized'
    path.rename(storage[1]/'old')
    path.write_bytes(b'foreign'); path.chmod(0o600)
    with pytest.raises(disk.DiskReservationCleanup): group.close()
    assert not group.cleanup_confirmed and path.read_bytes() == b'foreign'
    with pytest.raises(disk.DiskReservationCleanup): group.close()
    # Explicit test-only recovery closes retained FDs, preserving both inodes.
    for entry in group._entries.values():
        for fd in (entry.descriptor,entry.parent_fd):
            if fd is not None: os.close(fd)
    os.close(group._workspace_fd); os.close(group._allocation_fd); os.close(group._root_fd)
    os.close(group._namespace_fd)


def test_bound_capture_reuses_exact_maximum_reserved_inodes(storage):
    _, work = storage
    capture_root = work/'captures'; capture_root.mkdir(mode=0o700)
    spool = PrivateSpool(capture_root, OWNER)
    relative = spool.directory.relative_to(work)
    paths = {s: (relative/s).as_posix() for s in ('stdout','stderr')}
    destinations = {path: disk.FILE_LIMIT_BYTES for path in paths.values()}
    destinations.update({'normalized': MIB, 'checker-input': MIB, 'checker-answer': MIB, 'checker-output': MIB})
    group = reserve(storage, destinations)
    identities = {s: (spool.directory/s).stat().st_ino for s in paths}
    spool.use_reserved_outputs(group, paths)
    assert group.actor_ready()
    with pytest.raises(disk.DiskReservationBusy): group.close()
    handles = [os.fdopen(os.memfd_create('reserved-capture', os.MFD_CLOEXEC),'w+b') for _ in range(2)]
    try:
        handles[0].write(b'full bytes\x00\xff'); handles[1].write(b'stderr')
        owned = spool.capture(*handles, arena_device=os.fstat(handles[0].fileno()).st_dev,
                              actor_cleanup_confirmed=True).close_sources_and_adopt()
        assert {s: (spool.directory/s).stat().st_ino for s in paths} == identities
        assert b''.join(owned.iter_chunks('stdout')) == b'full bytes\x00\xff'
        assert group.assert_reserved()
        with pytest.raises(disk.DiskReservationError, match='already started'): group.actor_ready()
        lease = owned.snapshot_lease('stdout')
        with pytest.raises(disk.DiskReservationBusy): group.close()
        with pytest.raises(Exception, match='reader'): owned.close()
        lease.close(); owned.close()
        assert spool.cleanup_confirmed and not list(capture_root.iterdir())
        assert not set(paths.values()) & set(group.info)
        assert group.assert_reserved()
        group.close(); assert group.cleanup_confirmed
        assert {p.name for p in work.iterdir()} == {'captures'}
    finally:
        for h in handles: h.close()


def _bound_pair(storage):
    work = storage[1]
    root = work/'captures'; root.mkdir(mode=0o700)
    spool = PrivateSpool(root, OWNER)
    relative = spool.directory.relative_to(work)
    paths = {s: (relative/s).as_posix() for s in ('stdout','stderr')}
    group = reserve(storage, {p: disk.FILE_LIMIT_BYTES for p in paths.values()})
    spool.use_reserved_outputs(group, paths)
    return group, spool


@pytest.mark.parametrize('failure', ['cancel', 'partial-enospc', 'zero-write'])
def test_preallocated_capture_failure_preserves_source_and_confirms_disk_cleanup(storage, monkeypatch, failure):
    group, spool = _bound_pair(storage)
    handles = [os.fdopen(os.memfd_create('reserved-failure', os.MFD_CLOEXEC),'w+b') for _ in range(2)]
    handles[0].write(b'x'*(128*1024)); handles[0].flush()
    original, calls = os.write, []
    def write(fd, body):
        calls.append(1)
        if failure == 'zero-write': return 0
        if len(calls) > 1: raise OSError(errno.ENOSPC, 'synthetic partial ENOSPC')
        return original(fd, body[:64])
    try:
        if failure != 'cancel': monkeypatch.setattr(os, 'write', write)
        expected = CancelledError if failure == 'cancel' else OSError
        with pytest.raises(expected):
            spool.capture(*handles, arena_device=os.fstat(handles[0].fileno()).st_dev,
                          actor_cleanup_confirmed=True,
                          cancelled=(lambda: True) if failure == 'cancel' else None)
        assert not any(h.closed for h in handles) and spool.cleanup_confirmed
        assert not group.info
        with pytest.raises(disk.DiskReservationError, match='consumed'): group.actor_ready()
        group.close(); assert group.cleanup_confirmed
    finally:
        for h in handles: h.close()


def _test_only_recover_fds(group, spool=None):
    # Only fault-injection tests use this. It is not a production recovery API.
    for entry in group._entries.values():
        for fd in (entry.descriptor, entry.parent_fd):
            if fd is not None:
                try: os.close(fd)
                except OSError as error: assert error.errno == errno.EBADF
    for fd in group._transient_fds:
        os.close(fd)
    for owner, attributes in ((group,('_workspace_fd','_allocation_fd','_root_fd','_namespace_fd')), (spool,('_directory_fd','_root_fd'))):
        if owner is None: continue
        for attribute in attributes:
            fd = getattr(owner, attribute)
            if fd is not None:
                try: os.close(fd)
                except OSError as error: assert error.errno == errno.EBADF


def test_filesystem_proof_is_owned_by_one_reservation_and_discarded(storage, monkeypatch):
    original, checked = disk._filesystem_type, []
    def verify(fd):
        checked.append(fd)
        return original(fd)
    monkeypatch.setattr(disk, '_filesystem_type', verify)
    for number in (1, 2):
        group = reserve(storage)
        assert len(checked) == number  # A new owner must qualify its own mount.
        for _ in range(32):
            assert group.assert_reserved()
        assert len(checked) == number
        group.close()
        assert group._filesystem_proof is group._namespace_fd is None
        with pytest.raises(disk.DiskReservationError, match='closed'):
            group._check_filesystem(0)


def test_locked_batch_reduces_real_fdinfo_reads_without_skipping_entries(storage, monkeypatch):
    import builtins
    group = reserve(storage, {'first': MIB, 'second': MIB, 'third': MIB})
    original_open, original_entry = builtins.open, group._check_entry
    reads, entries = [], []
    def opened(path, *args, **kwargs):
        if str(path).startswith('/proc/self/fdinfo/'):
            reads.append(str(path))
        return original_open(path, *args, **kwargs)
    def checked(entry):
        entries.append(entry.relative)
        return original_entry(entry)
    before = len(os.listdir('/proc/self/fd'))
    with monkeypatch.context() as scoped:
        scoped.setattr(builtins, 'open', opened)
        scoped.setattr(group, '_check_entry', checked)
        # The undecorated body retains Source16's exact per-entry checking:
        # every check obtains all three anchor mount IDs plus its own pair.
        assert group.assert_reserved.__wrapped__(group)
        assert len(reads) == 15 and entries == ['first', 'second', 'third']
        reads.clear(); entries.clear()
        assert group.actor_ready()  # Nested assert_reserved shares this call.
        assert len(reads) == 12 and entries == ['first', 'second', 'third']
        assert not group._validation_active
        reads.clear()
        assert group.actor_ready() and len(reads) == 12  # No cross-call cache.
    assert len(os.listdir('/proc/self/fd')) == before
    group.close()


@pytest.mark.parametrize('operation,old_reads,new_reads', [
    ('writer', 20, 14), ('seal', 25, 16), ('snapshot_lease', 20, 14),
])
def test_real_api_fdinfo_reads_retain_destination_mount_pairs(storage, monkeypatch,
                                                            operation, old_reads, new_reads):
    import builtins
    original_open, reads = builtins.open, []
    def opened(path, *args, **kwargs):
        if str(path).startswith('/proc/self/fdinfo/'):
            reads.append(str(path))
        return original_open(path, *args, **kwargs)
    for legacy, expected in ((True, old_reads), (False, new_reads)):
        group = reserve(storage, {'first': MIB, 'second': MIB, 'third': MIB})
        reads.clear()
        with monkeypatch.context() as scoped:
            scoped.setattr(builtins, 'open', opened)
            if legacy:
                # Bypass only the new scopes, preserving real Source16 checks
                # and actual kernel reads on the same three owned ext4 files.
                scoped.setattr(disk.DiskReservationSet, 'assert_reserved',
                               disk.DiskReservationSet.assert_reserved.__wrapped__)
                function = getattr(type(group), operation).__wrapped__
                value = function(group, 'first')
            else:
                value = getattr(group, operation)('first')
            assert len(reads) == expected
            assert not group._validation_active
        if operation != 'seal': value.close()
        group.close()


@pytest.mark.parametrize('fault', ['mode', 'link', 'replacement', 'size', 'extents'])
def test_batch_still_checks_later_destination_after_earlier_entry(storage, monkeypatch, fault):
    group = reserve(storage, {'first': MIB, 'second': MIB, 'third': MIB})
    work, original, changed = storage[1], group._check_entry, []
    target = work/'third'
    def checked(entry):
        result = original(entry)
        if entry.relative == 'first' and not changed:
            changed.append(True)
            if fault == 'mode': target.chmod(0o644)
            elif fault == 'link': os.link(target, work/'alias')
            elif fault == 'replacement':
                target.rename(work/'retained'); target.touch(mode=0o600)
            elif fault == 'size': os.truncate(target, MIB+1)
            else: os.truncate(target, 0)
        return result
    with monkeypatch.context() as scoped:
        scoped.setattr(group, '_check_entry', checked)
        with pytest.raises(disk.DiskReservationError): group.actor_ready()
    assert not group._validation_active
    if fault == 'mode': target.chmod(0o600)
    elif fault == 'link': (work/'alias').unlink()
    elif fault == 'replacement': target.unlink(); (work/'retained').rename(target)
    elif fault == 'size': os.truncate(target, 0)
    group.close(); assert group.cleanup_confirmed


@pytest.mark.parametrize('attribute', ['_root_fd', '_workspace_fd', '_allocation_fd', '_namespace_fd'])
def test_end_of_batch_rejects_recycled_anchor_without_closing_foreign_fd(storage, monkeypatch, attribute):
    group = reserve(storage, {'first': MIB, 'second': MIB, 'third': MIB})
    original, foreign = group._check_entry, []
    def checked(entry):
        result = original(entry)
        if entry.relative == 'third' and not foreign:
            target = getattr(group, attribute)
            os.close(target)
            replacement = os.memfd_create('batch-foreign-anchor', os.MFD_CLOEXEC)
            if replacement != target:
                os.dup2(replacement, target, inheritable=False); os.close(replacement)
            foreign.append(target)
        return result
    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(group, '_check_entry', checked)
            with pytest.raises(disk.DiskReservationCleanup): group.actor_ready()
        assert not group._validation_active and group._filesystem_proof is None
        assert group._uncertain and os.fstat(foreign[0])
        assert len(list(storage[1].iterdir())) == 3
        with pytest.raises(disk.DiskReservationCleanup): group.close()
        setattr(group, attribute, None)
        _test_only_recover_fds(group)
        assert os.fstat(foreign[0])
    finally:
        for descriptor in foreign: os.close(descriptor)


@pytest.mark.parametrize('changed', ['namespace', 'mount'])
def test_end_of_batch_rechecks_common_namespace_and_mount(storage, monkeypatch, changed):
    group = reserve(storage, {'first': MIB, 'second': MIB, 'third': MIB})
    original_entry, original_namespace, original_mount = group._check_entry, group._namespace_identity, disk._mount_id
    complete = []
    def checked(entry):
        result = original_entry(entry)
        if entry.relative == 'third': complete.append(True)
        return result
    def namespace():
        value = original_namespace()
        return (value[0], value[1]+1) if changed == 'namespace' and complete else value
    def mount(descriptor):
        return original_mount(descriptor) + int(changed == 'mount' and bool(complete)
                                                 and descriptor == group._root_fd)
    with monkeypatch.context() as scoped:
        scoped.setattr(group, '_check_entry', checked)
        scoped.setattr(group, '_namespace_identity', namespace)
        scoped.setattr(disk, '_mount_id', mount)
        with pytest.raises(disk.DiskReservationCleanup): group.actor_ready()
    assert not group._validation_active and group._uncertain
    assert group._filesystem_proof is None
    _test_only_recover_fds(group)


def test_cancelled_batch_clears_scope_and_next_call_revalidates(storage, monkeypatch):
    group = reserve(storage, {'first': MIB, 'second': MIB, 'third': MIB})
    original, calls = group._check_entry, []
    def checked(entry):
        calls.append(entry.relative)
        if entry.relative == 'second': raise CancelledError('synthetic batch cancellation')
        return original(entry)
    with monkeypatch.context() as scoped:
        scoped.setattr(group, '_check_entry', checked)
        with pytest.raises(CancelledError): group.actor_ready()
    assert calls == ['first', 'second'] and not group._validation_active
    with patch.object(group, '_filesystem_anchors', wraps=group._filesystem_anchors) as anchors:
        assert group.actor_ready() and anchors.call_count == 2
    group.close(); assert group.cleanup_confirmed


@pytest.mark.parametrize('operation', ['writer', 'snapshot_lease'])
def test_end_validation_failure_retains_new_lease_for_quarantine(storage, monkeypatch, operation):
    before = len(os.listdir('/proc/self/fd'))
    group = reserve(storage, {'first': MIB, 'second': MIB, 'third': MIB})
    original, calls = group._filesystem_anchors, []
    def anchors():
        result = original()
        calls.append(True)
        if len(calls) == 2:
            fd, identity, mount = result[0]
            return ((fd, identity, mount+1), *result[1:])
        return result
    with monkeypatch.context() as scoped:
        scoped.setattr(group, '_filesystem_anchors', anchors)
        with pytest.raises(disk.DiskReservationCleanup):
            getattr(group, operation)('first')
    assert group._uncertain and not group._validation_active
    assert group._filesystem_proof is None and len(group.active_leases) == 1
    # The unpublished return value remains registered. No guessing a close or
    # capacity release after a failed final identity check.
    lease, = group.active_leases
    with pytest.raises(disk.DiskReservationCleanup): group.close()
    assert not lease.closed
    # Test-only recovery of the still-known aliases, never a production retry.
    if operation == 'writer':
        with pytest.raises(disk.DiskReservationCleanup): lease.close()
    else:
        lease.close()
    _test_only_recover_fds(group)
    assert len(os.listdir('/proc/self/fd')) == before


def test_other_thread_cannot_share_a_live_public_validation_scope(storage, monkeypatch):
    group = reserve(storage, {'first': MIB, 'second': MIB, 'third': MIB})
    original_entry, original_anchors = group._check_entry, group._filesystem_anchors
    held, release, other_started, other_done = (threading.Event() for _ in range(4))
    checks, anchors, thread_ids = [], [], {}
    def checked(entry):
        value = original_entry(entry)
        checks.append(entry.relative)
        if len(checks) == 4:  # Three group checks, then this writer's inode.
            assert group._validation_active
            held.set()
            assert release.wait(5)
        return value
    def common():
        anchors.append(threading.get_ident())
        return original_anchors()
    def writer():
        thread_ids['writer'] = threading.get_ident()
        return group.writer('first')
    def other():
        thread_ids['other'] = threading.get_ident()
        other_started.set()
        try:
            with pytest.raises(disk.DiskReservationBusy): group.actor_ready()
            assert not group._validation_active
        finally:
            other_done.set()
    with monkeypatch.context() as scoped:
        scoped.setattr(group, '_check_entry', checked)
        scoped.setattr(group, '_filesystem_anchors', common)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(writer)
            try:
                assert held.wait(5)
                second = pool.submit(other)
                assert other_started.wait(5) and not other_done.wait(.05)
                assert anchors == [thread_ids['writer']]
            finally:
                release.set()
            lease = first.result(timeout=5)
            second.result(timeout=5)
    assert anchors == [thread_ids['writer']]*2 + [thread_ids['other']]*2
    assert not group._validation_active
    lease.close(); group.close(); assert group.cleanup_confirmed


def test_distinct_parent_mount_is_fully_verified_every_time_without_caching(storage, monkeypatch):
    group = reserve(storage)
    original_mount, original_type, checked = disk._mount_id, disk._filesystem_type, []
    def mount_id(fd):
        return original_mount(fd) + (1 if fd in group._transient_fds else 0)
    def full_check(fd):
        checked.append(fd)
        assert fd in group._transient_fds
        # Model a separately qualified bind mount. It must never be added to
        # the one root-mount proof, even when its inode/device are identical.
        return 'ext4'
    proof = group._filesystem_proof
    with monkeypatch.context() as patch:
        patch.setattr(disk, '_mount_id', mount_id)
        patch.setattr(disk, '_filesystem_type', full_check)
        for number in range(1, 4):
            assert group.assert_reserved() and len(checked) == number
            assert group._filesystem_proof == proof
    # With the real verifier, a mount-ID/table mismatch still fails closed.
    with monkeypatch.context() as patch:
        patch.setattr(disk, '_mount_id', mount_id)
        patch.setattr(disk, '_filesystem_type', original_type)
        with pytest.raises(disk.DiskReservationUnsupported): group.assert_reserved()
    group.close()


def test_namespace_change_quarantines_the_scoped_proof(storage, monkeypatch):
    group, original_stat = reserve(storage), os.stat
    def changed(path, *args, **kwargs):
        value = original_stat(path, *args, **kwargs)
        if path == '/proc/thread-self/ns/mnt':
            from types import SimpleNamespace
            return SimpleNamespace(st_dev=value.st_dev, st_ino=value.st_ino + 1)
        return value
    with monkeypatch.context() as patch:
        patch.setattr(os, 'stat', changed)
        with pytest.raises(disk.DiskReservationCleanup): group.assert_reserved()
    assert group._filesystem_proof is None and group._uncertain
    with pytest.raises(disk.DiskReservationCleanup): group.close()
    _test_only_recover_fds(group)


@pytest.mark.parametrize('attribute', ['_root_fd', '_workspace_fd', '_allocation_fd', '_namespace_fd'])
@pytest.mark.parametrize('released', [False, True])
def test_recycled_owned_anchor_never_reuses_the_proof_or_closes_foreign_fd(storage, attribute, released):
    if released:
        group, spool = _bound_pair(storage)
        spool.close()  # Normal capture release leaves no live entry to check.
        assert all(entry.released for entry in group._entries.values())
    else:
        group = reserve(storage)
    target = getattr(group, attribute)
    os.close(target)
    foreign = os.memfd_create('foreign-filesystem-proof', os.MFD_CLOEXEC)
    if foreign != target:
        os.dup2(foreign, target, inheritable=False); os.close(foreign); foreign = target
    try:
        if not released:
            with pytest.raises((disk.DiskReservationError, OSError)): group.assert_reserved()
        # Any later identity error is also caught by close before removal.
        with pytest.raises(disk.DiskReservationCleanup): group.close()
        assert os.fstat(foreign) and not group.cleanup_confirmed
        setattr(group, attribute, None)  # Explicit fault-test recovery only.
        _test_only_recover_fds(group)
        assert os.fstat(foreign)
    finally:
        os.close(foreign)


def test_namespace_close_is_once_only_when_fd_is_recycled(storage, monkeypatch):
    group, original_close = reserve(storage), os.close
    target, foreign, attempts = group._namespace_fd, [], []
    def close(fd):
        if fd == target:
            attempts.append(fd)
            original_close(fd)
            replacement = os.memfd_create('namespace-close-foreign', os.MFD_CLOEXEC)
            if replacement != fd:
                os.dup2(replacement, fd, inheritable=False); original_close(replacement)
                replacement = fd
            foreign.append(replacement)
            raise OSError(errno.EIO, 'synthetic namespace close uncertainty')
        return original_close(fd)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, 'close', close)
            with pytest.raises(disk.DiskReservationCleanup): group.close()
            with pytest.raises(disk.DiskReservationCleanup): group.close()
        assert attempts == [target] and group._uncertain_fds == {target}
        assert group._namespace_fd is group._filesystem_proof is None
        assert os.fstat(foreign[0]) and not group.cleanup_confirmed
    finally:
        for fd in foreign: original_close(fd)


@pytest.mark.parametrize('rows', ['mnt_id: 1\nmnt_id: 2\n', 'missing: 1\n', 'x' * 4097])
def test_mount_identity_parser_is_bounded_and_unambiguous(monkeypatch, rows):
    from io import StringIO
    monkeypatch.setattr('builtins.open', lambda *args, **kwargs: StringIO(rows))
    with pytest.raises(disk.DiskReservationError): disk._mount_id(123)


def test_ambiguous_reserved_capture_writer_close_retains_owner_and_extents(storage, monkeypatch):
    import app.owned_capture as capture
    group, spool = _bound_pair(storage)
    handles = [os.fdopen(os.memfd_create('reserved-close', os.MFD_CLOEXEC),'w+b') for _ in range(2)]
    handles[0].write(b'complete')
    target, calls = [], []
    original_open, original_close = group._open_capture, os.close
    def opened(*args):
        fd = original_open(*args); target.append(fd); return fd
    def close(fd):
        if fd in target:
            calls.append(fd); original_close(fd)
            raise OSError(errno.EIO, 'synthetic ambiguous writer close')
        original_close(fd)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(group, '_open_capture', opened)
            patch.setattr(os, 'close', close)
            with pytest.raises(capture.CaptureCleanupError):
                spool.capture(*handles, arena_device=os.fstat(handles[0].fileno()).st_dev,
                              actor_cleanup_confirmed=True)
        assert calls == target and not spool.cleanup_confirmed and not group.cleanup_confirmed
        assert len(group.active_leases) == 1
        assert (spool.directory/'stdout').stat().st_blocks*512 >= disk.FILE_LIMIT_BYTES
        with pytest.raises(disk.DiskReservationCleanup): group.close()
        _test_only_recover_fds(group, spool)
    finally:
        for h in handles: h.close()


def test_unknown_writer_close_is_not_retried_or_called_free(storage, monkeypatch):
    group = reserve(storage)
    writer = group.writer('normalized')
    target, calls, original = writer.fileno(), [], os.close
    def close(fd):
        if fd == target:
            calls.append(fd); original(fd)
            raise OSError(errno.EIO, 'synthetic ambiguous close')
        return original(fd)
    with monkeypatch.context() as patch:
        patch.setattr(os, 'close', close)
        with pytest.raises(disk.DiskReservationCleanup): writer.close()
        with pytest.raises(disk.DiskReservationCleanup): writer.close()
    assert calls == [target] and not writer.closed and writer in group.active_leases
    with pytest.raises(disk.DiskReservationCleanup): group.close()
    assert (storage[1]/'normalized').stat().st_blocks*512 >= MIB
    _test_only_recover_fds(group)


def test_failed_partial_reservation_cleanup_cannot_be_reported_as_capacity(storage, monkeypatch):
    original, count = disk._allocate, []
    def allocate(fd,size):
        count.append(1)
        if len(count) == 2: raise OSError(errno.ENOSPC, 'synthetic capacity race')
        original(fd,size)
    unlink = os.unlink
    def fail_unlink(name, **kwargs):
        if name == 'first': raise OSError(errno.EIO, 'synthetic unknown cleanup')
        return unlink(name, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(disk, '_allocate', allocate)
        patch.setattr(os, 'unlink', fail_unlink)
        with pytest.raises(disk.DiskReservationCleanup) as caught:
            reserve(storage, {'first':MIB, 'second':MIB})
    group = caught.value.reservation
    assert not group.cleanup_confirmed and (storage[1]/'first').exists()
    with pytest.raises(disk.DiskReservationCleanup): group.close()
    _test_only_recover_fds(group)


def test_capture_binding_checks_both_paths_before_first_handoff(storage):
    work = storage[1]
    root = work/'captures'; root.mkdir(mode=0o700)
    spool = PrivateSpool(root, OWNER)
    relative = spool.directory.relative_to(work)
    paths = {s: (relative/s).as_posix() for s in ('stdout','stderr')}
    group = reserve(storage, {p:disk.FILE_LIMIT_BYTES for p in paths.values()})
    with pytest.raises(disk.DiskReservationError, match='mismatch'):
        spool.use_reserved_outputs(group, {'stdout':paths['stdout'],'stderr':paths['stdout']})
    assert not spool._reserved and not group.active_leases
    assert all(e.bound is None and e.descriptor is not None for e in group._entries.values())
    group.close(); spool.close()
    assert group.cleanup_confirmed and spool.cleanup_confirmed


@pytest.mark.parametrize('site', ['parent-walk','entry-check'])
def test_parent_temporary_close_is_owned_once_even_after_fd_reuse(storage, monkeypatch, site):
    root, work = storage
    (work/'private').mkdir(mode=0o700)
    original_fcntl, original_close = fcntl.fcntl, os.close
    duplicated, target, calls = [], [], []
    def duplicate(fd, command, *args):
        result = original_fcntl(fd, command, *args)
        if command == fcntl.F_DUPFD_CLOEXEC:
            duplicated.append(result)
            if len(duplicated) == (1 if site == 'parent-walk' else 2): target.append(result)
        return result
    def close(fd):
        if target and fd == target[0]:
            calls.append(fd); original_close(fd)
            raise OSError(errno.EIO, 'synthetic ambiguous directory close')
        return original_close(fd)
    with monkeypatch.context() as patch:
        patch.setattr(fcntl,'fcntl',duplicate); patch.setattr(os,'close',close)
        with pytest.raises(disk.DiskReservationCleanup) as caught:
            reserve(storage, {('private/file' if site == 'parent-walk' else 'file'):MIB})
    group = caught.value.reservation
    assert calls == target and group._uncertain_fds == set(target)
    assert not group._transient_fds
    foreign = os.memfd_create('fd-reuse-must-survive',os.MFD_CLOEXEC)
    if foreign != target[0]:
        os.dup2(foreign,target[0],inheritable=False); original_close(foreign); foreign = target[0]
    try:
        assert foreign == target[0]  # The kernel reused the ambiguous descriptor.
        with pytest.raises(disk.DiskReservationCleanup): group.close()
        assert os.fstat(foreign) and calls == target
        _test_only_recover_fds(group)
        assert os.fstat(foreign)
    finally: original_close(foreign)


def test_returned_parent_remains_tracked_until_entry_registration(storage, monkeypatch):
    original, opened = disk.DiskReservationSet._open_parent, []
    fstat = os.fstat
    def parent(owner, parts):
        result = original(owner, parts); opened.append(result); return result
    def fail(fd):
        if opened and fd == opened[0]: raise OSError(errno.EIO, 'synthetic entry-before-registration failure')
        return fstat(fd)
    before = len(os.listdir('/proc/self/fd'))
    with monkeypatch.context() as patch:
        patch.setattr(disk.DiskReservationSet,'_open_parent',parent); patch.setattr(os,'fstat',fail)
        with pytest.raises(OSError): reserve(storage)
    assert not list(storage[1].iterdir()) and len(os.listdir('/proc/self/fd')) == before


@pytest.mark.parametrize('constructor',['writer','normalizer'])
def test_partial_lease_construction_never_passes_actor_ready(storage, monkeypatch, constructor):
    before = len(os.listdir('/proc/self/fd'))
    group = reserve(storage)
    def fail(*_): raise MemoryError('synthetic lease constructor failure after owned dup')
    if constructor == 'writer':
        with monkeypatch.context() as patch:
            patch.setattr(disk,'DiskWriterLease',fail)
            with pytest.raises(MemoryError): group.writer('normalized')
    else:
        writer = group.writer('normalized')
        source_fd = os.memfd_create('normalizer-constructor-source',os.MFD_CLOEXEC)
        try:
            with FileSnapshot(source_fd) as source, monkeypatch.context() as patch:
                patch.setattr(disk,'NormalizationDuplicate',fail)
                with pytest.raises(MemoryError): writer.normalize(source,origin=ExpectedOrigin.INLINE_UTF8)
            writer.close()
        finally: os.close(source_fd)
    assert len(group._transient_fds) == 1 and not group.active_leases
    with pytest.raises(disk.DiskReservationBusy): group.actor_ready()
    group.close()
    assert group.cleanup_confirmed and not list(storage[1].iterdir())
    assert len(os.listdir('/proc/self/fd')) == before


def test_created_destination_initial_stat_failure_is_not_a_false_cleanup(storage, monkeypatch):
    opened, failed = [], []
    original_open, original_stat = os.open, os.fstat
    def open_file(name, *args, **kwargs):
        fd = original_open(name,*args,**kwargs)
        if name == 'normalized': opened.append(fd)
        return fd
    def stat_file(fd):
        if opened and fd == opened[0] and not failed:
            failed.append(fd); raise OSError(errno.EIO,'synthetic first destination stat failure')
        return original_stat(fd)
    before = len(os.listdir('/proc/self/fd'))
    with monkeypatch.context() as patch:
        patch.setattr(os,'open',open_file); patch.setattr(os,'fstat',stat_file)
        with pytest.raises(OSError): reserve(storage)
    assert failed and not list(storage[1].iterdir())
    assert len(os.listdir('/proc/self/fd')) == before


def test_normalization_alias_is_owned_until_final_close_even_if_it_is_ambiguous(storage, monkeypatch):
    group = reserve(storage)
    writer = group.writer('normalized')
    source_fd = os.memfd_create('normalization-alias-fault',os.MFD_CLOEXEC)
    os.write(source_fd,b'complete')
    original_close, target, calls = os.close, [], []
    def close(fd):
        aliases = writer.normalization_aliases
        if aliases and fd == aliases[0].descriptor:
            target.append(fd); calls.append(fd); original_close(fd)
            raise OSError(errno.EIO, 'synthetic internal normalization alias close')
        return original_close(fd)
    try:
        with FileSnapshot(source_fd) as source:
            with monkeypatch.context() as patch:
                patch.setattr(os,'close',close)
                with pytest.raises(SnapshotError,match='alias close is unconfirmed') as caught:
                    writer.normalize(source,origin=ExpectedOrigin.INLINE_UTF8)
        alias = writer.normalization_aliases[0]
        assert caught.value.destination_alias is alias and alias.quarantined and not alias.closed
        with pytest.raises(SnapshotError,match='quarantine'): alias.close()
        assert calls == target and len(calls) == 1
        with pytest.raises(disk.DiskReservationCleanup): writer.close()
        with pytest.raises(disk.DiskReservationCleanup): group.close()
        assert writer in group.active_leases and not group.cleanup_confirmed
        assert (storage[1]/'normalized').stat().st_blocks*512 >= MIB
        original_close(writer._fd)
        _test_only_recover_fds(group)
    finally: original_close(source_fd)


def test_concurrent_normalization_cannot_close_its_live_duplicate_or_destination(storage, monkeypatch):
    group = reserve(storage)
    writer = group.writer('normalized')
    source_fd = os.memfd_create('normalization-live-alias',os.MFD_CLOEXEC)
    os.write(source_fd,b'data')
    entered, proceed = threading.Event(), threading.Event()
    original = os.pwrite
    def write(fd, body, offset):
        entered.set(); assert proceed.wait(3)
        return original(fd,body,offset)
    try:
        with FileSnapshot(source_fd) as source, monkeypatch.context() as patch:
            patch.setattr(os,'pwrite',write)
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(writer.normalize,source,origin=ExpectedOrigin.INLINE_UTF8)
                assert entered.wait(3)
                try:
                    with pytest.raises(disk.DiskReservationBusy): writer.close()
                    with pytest.raises(disk.DiskReservationBusy): group.actor_ready()
                    with pytest.raises(SnapshotBusy): writer.normalization_aliases[0].close()
                finally:
                    proceed.set(); assert future.result(timeout=3).size_bytes == 4
        assert not writer.normalization_aliases
        writer.close(); assert group.actor_ready()
        group.close(); assert group.cleanup_confirmed
    finally: os.close(source_fd)


def test_actual_executor_paths_use_taskfs_gate_and_registered_755_job(storage):
    root, work = storage
    work.chmod(0o755)
    taskfs = root/'.taskfs'; taskfs.mkdir(mode=0o700)
    private = work/'.case-file-io'; private.mkdir(mode=0o700)
    registry = WorkspaceRegistry(root)
    with registry.lease(work,'native'):
        group = disk.DiskReservationSet.reserve(taskfs,work,OWNER,{'.case-file-io/normalized':MIB},
                                                workspace_root=root)
        assert group.actor_ready()
        assert (taskfs/'.workspace-registry'/'allocation.lock').is_file()
        assert not (root/'.workspace-registry'/'allocation.lock').exists()
        assert len(list((root/'.workspace-registry').glob('*.json'))) == 1  # Existing job lease only.
        assert not list(taskfs.glob('task-*'))
        group.close(); assert group.cleanup_confirmed and not list(private.iterdir())
    with pytest.raises(disk.DiskReservationError,match='not private'):
        disk.DiskReservationSet.reserve(taskfs,work,OWNER,{'direct-job-file':MIB},workspace_root=root)


def test_arbitrary_allocation_anchor_is_rejected(storage):
    root, work = storage
    wrong = root/'somewhere'; wrong.mkdir(mode=0o700)
    with pytest.raises(disk.DiskReservationError,match='exact'):
        disk.DiskReservationSet.reserve(wrong,work,OWNER,{'file':MIB},workspace_root=root)
    assert not list(work.iterdir())


def test_raw_normalizer_retains_ambiguous_alias_owner_without_close_retry(monkeypatch):
    import app.output_files as files
    source_fd = os.memfd_create('raw-normalizer-source',os.MFD_CLOEXEC)
    destination_fd = os.memfd_create('raw-normalizer-destination',os.MFD_CLOEXEC)
    os.fchmod(destination_fd,0o600)
    os.write(source_fd,b'data')
    original_dup, original_close, target, calls = fcntl.fcntl, os.close, [], []
    try:
        with FileSnapshot(source_fd) as source:
            def duplicate(fd, command, *args):
                value = original_dup(fd,command,*args)
                if fd == destination_fd and command == fcntl.F_DUPFD_CLOEXEC: target.append(value)
                return value
            def close(fd):
                if target and fd == target[0]:
                    calls.append(fd); original_close(fd)
                    raise OSError(errno.EIO,'synthetic raw normalization alias ambiguity')
                original_close(fd)
            with monkeypatch.context() as patch:
                patch.setattr(fcntl,'fcntl',duplicate); patch.setattr(os,'close',close)
                with pytest.raises(SnapshotError,match='alias close is unconfirmed') as caught:
                    normalize_input_file(source,destination_fd,origin=ExpectedOrigin.INLINE_UTF8)
        alias = caught.value.destination_alias
        assert alias.quarantined and not alias.closed
        with pytest.raises(SnapshotError,match='quarantine'): alias.close()
        assert calls == target and len(calls) == 1
        assert os.pread(destination_fd,4,0) == b'data'
    finally:
        original_close(source_fd); original_close(destination_fd)


def test_reservation_repeated_parallel_cycles_have_no_fd_or_file_leak(storage):
    root, work = storage
    before = len(os.listdir('/proc/self/fd'))
    def cycle(index):
        group = reserve(storage, {f'f-{index}': 64*1024})
        with group.writer(f'f-{index}') as writer:
            os.write(writer.fileno(), b'complete')
        with group.snapshot_lease(f'f-{index}') as snapshot:
            assert snapshot.read_at(0,64) == b'complete'
        group.close(); assert group.cleanup_confirmed
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(cycle, range(32)))
    assert not list(work.iterdir()) and len(os.listdir('/proc/self/fd')) == before


def test_state_reader_delta_preserves_filesystem_and_memory_policies():
    root = Path(disk.__file__).resolve().parent.parent
    # No dependence on local-only Git objects or shallow history.
    expected = {
        'workspace_registry.py':'7f86571b15a57841d67a68b2773aff35e93d2d84c9a41e936872cae6660f8eae',
    }
    for name, digest in expected.items():
        assert hashlib.sha256((root/'app'/name).read_bytes()).hexdigest() == digest
    # First-failure diagnostics may change without changing memory admission,
    # its budget/margin, health rejection, or resource exception types.
    import ast
    names = {'WorkerUnhealthyError','ResourceCapacityError','physical_budget_mib','MemoryPool','check_healthy'}
    tree = ast.parse((root/'app/memory_pool.py').read_bytes())
    policies = [node for node in tree.body
                if isinstance(node,(ast.FunctionDef,ast.ClassDef)) and node.name in names]
    assert {node.name for node in policies} == names
    policy = ast.dump(ast.Module(body=policies,type_ignores=[]),include_attributes=False).encode()
    assert hashlib.sha256(policy).hexdigest() == 'eeb3a445df4eaf8f22a27861eac3d2b0b34d8d784eba70ab154af7807b142213'
    # dev.25 replaces only the shared state reader. All constants, schema,
    # writer, creation, reservation, journal, recovery and cleanup nodes retain
    # their Source24 AST; no local Git history is needed to verify that delta.
    canonical = ast.parse((root/'app/taskfs.py').read_bytes())
    engine = next(node for node in canonical.body
                  if isinstance(node,ast.ClassDef) and node.name == 'TaskFilesystem')
    reader_names = {'from_state','_read_state'}
    assert {node.name for node in engine.body
            if isinstance(node,ast.FunctionDef) and node.name in reader_names} == reader_names
    # dev.26 changes only _read_state's final dirent confirmation; preserve
    # dev.25's dispatch into both strict schemas as well as every other node.
    dispatch = next(node for node in engine.body
                    if isinstance(node,ast.FunctionDef) and node.name == 'from_state')
    assert hashlib.sha256(ast.dump(dispatch,include_attributes=False).encode()).hexdigest() == '76afc0c08f3c7e6c9d4b208cd51b45979595bc74e2889d99279a7492b9a71422'
    engine.body = [node for node in engine.body
                   if not(isinstance(node,ast.FunctionDef) and node.name in reader_names)]
    retained = ast.dump(canonical,include_attributes=False).encode()
    assert hashlib.sha256(retained).hexdigest() == '4679f98c47185a972cc2cb615157c5090add1a12dc11e8fe0db6b40fbc921dc2'
    # dev.11 deliberately adds a default-off native storage backend. Keep its
    # canonical provenance strict rather than pretending the bytes are old.
    import json,inspect
    from app.taskfs import DEFAULT_BYTES,DEFAULT_INODES
    from app.native_taskfs_pool import NativeTaskFSPool
    provenance=json.loads((root/'app/taskfs.provenance.json').read_text())
    assert provenance['legacy_v1_engine_sha256']=='e13ee3325de569a8ae2de27a7afecf791b85e3a9486993191fd1ef691c34db28'
    assert provenance['sha256']==hashlib.sha256((root/'app/taskfs.py').read_bytes()).hexdigest()
    assert provenance['previous_engine_revision']=='34fe91247fe7d68d90835b670d379ebaad997ef1'
    assert provenance['previous_engine_sha256']=='35ed400bc28629127c65906a10e67709ba8bae63582adbc2b7cee40cf0acda25'
    assert provenance['helper_source_requalification_required'] is True
    assert (DEFAULT_BYTES,DEFAULT_INODES)==(4*1024**3,65536)
    parameters=inspect.signature(NativeTaskFSPool.__init__).parameters
    assert parameters['max_arenas'].default==2 and parameters['shm_journal'].default is False
    assert 'disk_spool' not in (root/'app'/'executor.py').read_text()


def test_reservation_syncs_each_file_then_each_unique_parent_before_publication(storage, monkeypatch):
    import stat
    work=storage[1]
    for name in ('one','two'):(work/name).mkdir(mode=0o700)
    destinations={'one/a':MIB,'one/b':MIB,'one/c':MIB,'two/a':MIB,'two/b':MIB}
    original,events=os.fsync,[]
    def sync(fd):
        value=os.fstat(fd)
        events.append(('directory' if stat.S_ISDIR(value.st_mode) else 'file',(value.st_dev,value.st_ino)))
        if stat.S_ISDIR(value.st_mode):
            assert len([kind for kind,_ in events if kind=='file'])==5
            assert all((work/path).stat().st_blocks*512>=MIB for path in destinations)
        return original(fd)
    before=len(os.listdir('/proc/self/fd'))
    with monkeypatch.context() as patch:
        patch.setattr(os,'fsync',sync)
        group=reserve(storage,destinations)
    assert [kind for kind,_ in events]==['file']*5+['directory']*2
    assert len({identity for kind,identity in events if kind=='directory'})==2
    assert group.actor_ready()
    group.close();assert group.cleanup_confirmed
    assert all(not list((work/name).iterdir())for name in ('one','two'))
    assert len(os.listdir('/proc/self/fd'))==before


@pytest.mark.parametrize('fault',['eio','capacity','cancel'])
def test_unique_parent_barrier_failure_never_returns_ready_and_cleans_exact_names(storage,monkeypatch,fault):
    import stat
    original,failed=os.fsync,[]
    error=CancelledError('synthetic pre-publication cancellation') if fault=='cancel' else OSError(
        errno.EIO if fault=='eio' else errno.ENOSPC,'synthetic parent publication failure')
    def sync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) and not failed:
            failed.append(1);raise error
        return original(fd)
    before=len(os.listdir('/proc/self/fd'));returned=[]
    with monkeypatch.context()as patch:
        patch.setattr(os,'fsync',sync)
        kind=CancelledError if fault=='cancel'else disk.DiskReservationCapacity if fault=='capacity'else OSError
        with pytest.raises(kind):returned.append(reserve(storage,{'first':MIB,'second':MIB}))
    assert not returned and failed and not list(storage[1].iterdir())
    assert len(os.listdir('/proc/self/fd'))==before


def test_cancel_after_last_file_sync_cannot_publish_unsynced_parent(storage,monkeypatch):
    import stat
    original,files,parents=os.fsync,[],[]
    def sync(fd):
        value=os.fstat(fd)
        (parents if stat.S_ISDIR(value.st_mode)else files).append(fd)
        return original(fd)
    before=len(os.listdir('/proc/self/fd'))
    with monkeypatch.context()as patch:
        patch.setattr(os,'fsync',sync)
        with pytest.raises(CancelledError):reserve(storage,{'first':MIB,'second':MIB},cancelled=lambda:len(files)==2)
    # All later directory barriers belong to exact rollback, not admission.
    assert len(files)==2 and parents and not list(storage[1].iterdir())
    assert len(os.listdir('/proc/self/fd'))==before


def test_parent_fd_reuse_during_batch_sync_is_quarantined_without_closing_foreign_fd(storage,monkeypatch):
    import stat
    original_sync,original_close=os.fsync,os.close
    foreign=os.memfd_create('reservation-parent-reuse',os.MFD_CLOEXEC);target=[]
    def sync(fd):
        if not target and stat.S_ISDIR(os.fstat(fd).st_mode):
            target.append(fd);original_close(fd);os.dup2(foreign,fd,inheritable=False)
        return original_sync(fd)
    group=None
    try:
        with monkeypatch.context()as patch:
            patch.setattr(os,'fsync',sync)
            with pytest.raises(disk.DiskReservationCleanup)as caught:reserve(storage,{'first':MIB,'second':MIB})
        group=caught.value.reservation
        assert target and not group.cleanup_confirmed and all((storage[1]/name).exists()for name in ('first','second'))
        with pytest.raises(disk.DiskReservationCleanup):group.actor_ready()
        with pytest.raises(disk.DiskReservationCleanup):group.close()
        assert os.fstat(target[0]) and os.fstat(foreign)
        # Test-only recovery knows this descriptor now belongs to the injected foreign inode.
        for entry in group._entries.values():
            if entry.parent_fd==target[0]:entry.parent_fd=None
        _test_only_recover_fds(group)
        assert os.fstat(target[0])
    finally:
        if target:original_close(target[0])
        original_close(foreign)


def _batch_reservation_flag(monkeypatch, enabled):
    from dataclasses import replace
    import app.settings as settings_module
    monkeypatch.setattr(settings_module, 'settings', replace(settings_module.settings,
                        native_batch_reservation_fsync=enabled))


@pytest.mark.parametrize('batch', [False, True])
def test_reservation_batch_retains_each_inode_barrier_before_parent_and_admission(storage, monkeypatch, batch):
    import stat
    _batch_reservation_flag(monkeypatch, batch)
    work = storage[1]
    for name in ('one', 'two'): (work/name).mkdir(mode=0o700)
    values = {'one/data': MIB+1, 'one/empty': 0, 'two/data': MIB}
    allocate, sync, events = disk._allocate, os.fsync, []
    identity = lambda fd: (os.fstat(fd).st_dev, os.fstat(fd).st_ino)
    def allocation(fd, size):
        events.append(('allocate', identity(fd)))
        return allocate(fd, size)
    def barrier(fd):
        kind = 'parent' if stat.S_ISDIR(os.fstat(fd).st_mode) else 'file'
        events.append((kind, identity(fd)))
        if kind == 'file' and batch:
            assert sum(kind == 'allocate' for kind, _ in events) == len(values)
        if kind == 'parent':
            assert sum(kind == 'file' for kind, _ in events) == len(values)
        return sync(fd)
    before = len(os.listdir('/proc/self/fd'))
    with monkeypatch.context() as patch:
        patch.setattr(disk, '_allocate', allocation)
        patch.setattr(os, 'fsync', barrier)
        group = reserve(storage, values)
    kinds = [kind for kind, _ in events]
    assert kinds == (['allocate']*3+['file']*3 if batch else ['allocate', 'file']*3)+['parent']*2
    assert [inode for kind, inode in events if kind == 'allocate'] == [inode for kind, inode in events if kind == 'file']
    assert len({inode for kind, inode in events if kind == 'parent'}) == 2
    assert group.actor_ready() and all((work/name).stat().st_size == 0 for name in values)
    assert all((work/name).stat().st_blocks*512 >= value.rounded_bytes for name, value in group.info.items())
    group.close()
    assert group.cleanup_confirmed and len(os.listdir('/proc/self/fd')) == before
    assert all(not list((work/name).iterdir()) for name in ('one', 'two'))


@pytest.mark.parametrize('stage,position', [(stage, position)
    for stage in ('create', 'allocate', 'file-sync', 'parent-sync')
    for position in (range(1, 2) if stage == 'parent-sync' else range(1, 4))])
@pytest.mark.parametrize('code', [errno.EIO, errno.ENOSPC])
def test_batch_pre_admission_failure_at_each_file_has_exact_cleanup(storage, monkeypatch, stage, position, code):
    import stat
    _batch_reservation_flag(monkeypatch, True)
    work, names = storage[1], ('first', 'second', 'third')
    open_file, allocate, sync, seen, returned = os.open, disk._allocate, os.fsync, [], []
    def fail_here():
        seen.append(1)
        if len(seen) == position:
            raise OSError(code, 'synthetic pre-admission barrier failure')
    def opening(path, flags, *args, **kwargs):
        if stage == 'create' and flags & os.O_CREAT and path in names: fail_here()
        return open_file(path, flags, *args, **kwargs)
    def allocation(fd, size):
        if stage == 'allocate': fail_here()
        return allocate(fd, size)
    def barrier(fd):
        parent = stat.S_ISDIR(os.fstat(fd).st_mode)
        if (stage == 'file-sync' and not parent) or (stage == 'parent-sync' and parent): fail_here()
        return sync(fd)
    before = len(os.listdir('/proc/self/fd'))
    with monkeypatch.context() as patch:
        patch.setattr(os, 'open', opening)
        patch.setattr(disk, '_allocate', allocation)
        patch.setattr(os, 'fsync', barrier)
        with pytest.raises(disk.DiskReservationCapacity if code == errno.ENOSPC else OSError):
            returned.append(reserve(storage, {name: MIB for name in names}))
    assert len(seen) >= position and not returned and not list(work.iterdir())
    assert len(os.listdir('/proc/self/fd')) == before


@pytest.mark.parametrize('stage', ['allocate', 'file-sync'])
@pytest.mark.parametrize('position', [1, 2, 3])
def test_batch_cancellation_between_allocations_or_file_barriers_cannot_admit(storage, monkeypatch, stage, position):
    import stat
    _batch_reservation_flag(monkeypatch, True)
    allocate, sync, reached, returned = disk._allocate, os.fsync, [], []
    def allocation(fd, size):
        result = allocate(fd, size)
        if stage == 'allocate': reached.append(1)
        return result
    def barrier(fd):
        result = sync(fd)
        if stage == 'file-sync' and not stat.S_ISDIR(os.fstat(fd).st_mode): reached.append(1)
        return result
    before = len(os.listdir('/proc/self/fd'))
    with monkeypatch.context() as patch:
        patch.setattr(disk, '_allocate', allocation)
        patch.setattr(os, 'fsync', barrier)
        with pytest.raises(CancelledError):
            returned.append(reserve(storage, {name: MIB for name in ('first', 'second', 'third')},
                                    cancelled=lambda: len(reached) >= position))
    assert len(reached) == position and not returned and not list(storage[1].iterdir())
    assert len(os.listdir('/proc/self/fd')) == before


@pytest.mark.parametrize('fault', ['logical-size', 'extents', 'identity'])
def test_batch_rechecks_earlier_inode_after_all_allocations(storage, monkeypatch, fault):
    _batch_reservation_flag(monkeypatch, True)
    allocate, descriptors, returned = disk._allocate, [], []
    work = storage[1]
    def allocation(fd, size):
        allocate(fd, size); descriptors.append(fd)
        if len(descriptors) == 3:
            if fault == 'logical-size': os.pwrite(descriptors[0], b'x', 0)
            elif fault == 'extents':
                os.ftruncate(descriptors[0], 1); os.ftruncate(descriptors[0], 0)
            else:
                (work/'first').rename(work/'retained')
                (work/'first').touch(mode=0o600)
    before = len(os.listdir('/proc/self/fd'))
    with monkeypatch.context() as patch:
        patch.setattr(disk, '_allocate', allocation)
        with pytest.raises(disk.DiskReservationError) as caught:
            returned.append(reserve(storage, {name: MIB for name in ('first', 'second', 'third')}))
    assert not returned
    if fault == 'identity':
        assert isinstance(caught.value, disk.DiskReservationCleanup)
        group = caught.value.reservation
        assert not group.cleanup_confirmed and (work/'retained').stat().st_blocks*512 >= MIB
        assert (work/'first').stat().st_size == 0
        with pytest.raises(disk.DiskReservationCleanup): group.actor_ready()
        _test_only_recover_fds(group)
    else:
        assert not list(work.iterdir())
    assert len(os.listdir('/proc/self/fd')) == before


def test_batch_barrier_failure_with_unknown_cleanup_retains_quarantine(storage, monkeypatch):
    import stat
    _batch_reservation_flag(monkeypatch, True)
    sync, unlink, failed = os.fsync, os.unlink, []
    def barrier(fd):
        if not failed and not stat.S_ISDIR(os.fstat(fd).st_mode):
            failed.append(1); raise OSError(errno.ENOSPC, 'synthetic reservation barrier failure')
        return sync(fd)
    def removal(name, **kwargs):
        if name == 'first': raise OSError(errno.EIO, 'synthetic unconfirmed cleanup')
        return unlink(name, **kwargs)
    before = len(os.listdir('/proc/self/fd'))
    with monkeypatch.context() as patch:
        patch.setattr(os, 'fsync', barrier)
        patch.setattr(os, 'unlink', removal)
        with pytest.raises(disk.DiskReservationCleanup) as caught:
            reserve(storage, {name: MIB for name in ('first', 'second', 'third')})
    group = caught.value.reservation
    assert len(failed) == 1 and not group.cleanup_confirmed
    assert all((storage[1]/name).exists() for name in ('first', 'second', 'third'))
    with pytest.raises(disk.DiskReservationCleanup): group.actor_ready()
    with pytest.raises(disk.DiskReservationCleanup): group.close()
    _test_only_recover_fds(group)
    assert len(os.listdir('/proc/self/fd')) == before


def test_batch_flag_defaults_off_and_is_in_the_runtime_fingerprint(monkeypatch):
    from dataclasses import replace
    import json
    import subprocess
    import sys
    import app.runtime_policy as policy
    import app.settings as settings_module
    import app.taskfs_flush as flush
    env = {key: value for key, value in os.environ.items() if key != 'JUDGE_NATIVE_BATCH_RESERVATION_FSYNC'}
    env['PYTHONPATH'] = str(Path(__file__).resolve().parents[1])
    value = subprocess.check_output([sys.executable, '-P', '-B', '-c',
        'from app.settings import settings;print(int(settings.native_batch_reservation_fsync))'], env=env, timeout=10)
    assert value.strip() == b'0'
    value = subprocess.check_output([sys.executable, '-P', '-B', '-c',
        'from app.settings import settings;print(int(settings.native_batch_reservation_fsync))'],
        env={**env, 'JUDGE_NATIVE_BATCH_RESERVATION_FSYNC': 'true'}, timeout=10)
    assert value.strip() == b'1'
    monkeypatch.setattr(policy, 'verify_go_cache_helper', lambda: None)
    monkeypatch.setattr(policy, 'verify_go_telemetry_config', lambda: None)
    monkeypatch.setattr(policy, 'TOOLS', {})
    monkeypatch.setattr(flush, 'verify_flush_helper', lambda: {'binary_sha256': 'fixed'})
    encode, payloads = json.dumps, []
    def encoded(value, **kwargs):
        payloads.append(value)
        return encode(value, **kwargs)
    monkeypatch.setattr(policy.json, 'dumps', encoded)
    monkeypatch.setattr(settings_module, 'settings', replace(settings_module.settings,
                        native_batch_reservation_fsync=False, native_loop_query=False))
    before = policy.runtime_fingerprint()
    monkeypatch.setattr(settings_module, 'settings', replace(settings_module.settings,
                        native_batch_reservation_fsync=True))
    assert policy.runtime_fingerprint() != before
    assert [value[-2]['native_batch_reservation_fsync'] for value in payloads] == [False, True]
    assert all(value[-2]['native_loop_query'] is False for value in payloads)
