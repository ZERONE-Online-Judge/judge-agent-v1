"""Experimental, disconnected native-participant capture ownership.

Copy only stopped actors' regular stdout/stderr FDs, at most 128MiB each,
in bounded chunks to a private, caller-budgeted spool outside the arena.
PendingCapture owns no source FD: abort leaves those handles to the caller.
Only close_sources_and_adopt() releases both supplied source handles and
creates a consumer-owned capture. No arena, memory or disk lease is released
here. Byte caps are not a disk reservation, nor proof of reduced memory use.
"""
from concurrent.futures import CancelledError
from dataclasses import dataclass
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
from threading import RLock
from types import MappingProxyType
from uuid import uuid4

from .snapshot_lease import SnapshotLease
from .output_files import SnapshotError


STREAM_LIMIT_BYTES = 128 * 1024**2
CHUNK_BYTES = 64 * 1024
PREVIEW_LIMIT_BYTES = 256 * 1024
_STREAMS = ('stdout', 'stderr')
_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}')


class CaptureError(RuntimeError):
    pass


class CaptureIdentityError(CaptureError):
    pass


class CaptureBusy(CaptureError):
    pass


class CaptureSourceError(CaptureError):
    """The caller-owned source could not be flushed or released reliably."""


class CaptureCleanupError(CaptureError):
    """Unknown inode/contents are preserved for explicit recovery."""


class CaptureLimitExceeded(CaptureError):
    def __init__(self, stream, actual_bytes):
        self.stream = stream
        self.actual_bytes = actual_bytes
        self.limit_bytes = STREAM_LIMIT_BYTES
        super().__init__('Capture stream exceeds its unchanged byte limit')


def _require(value, message):
    if not value:
        raise CaptureIdentityError(message)


def _cancel(cancelled):
    if cancelled is not None and cancelled():
        raise CancelledError('Capture operation was cancelled')


def _flush_source(source):
    try:
        source.flush()
    except Exception as error:
        raise CaptureSourceError('Source buffer flush is unconfirmed') from error


def _inode(info):
    return info.st_dev, info.st_ino


def _snapshot(info):
    return (_inode(info), info.st_uid, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns, stat.S_IMODE(info.st_mode))


def _regular(info, *, links=(1,)):
    _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
             and info.st_nlink in links, 'Capture file type, owner or link count changed')


def _write_all(descriptor, body, cancelled=None):
    view = memoryview(body)
    while view:
        _cancel(cancelled)
        count = os.write(descriptor, view)
        if count <= 0:
            raise OSError(errno.EIO, 'Capture write made no progress')
        view = view[count:]


@dataclass(frozen=True)
class CaptureOwner:
    job_id: str
    attempt_id: str

    def __post_init__(self):
        if any(not isinstance(value, str) or not _ID.fullmatch(value)
               for value in (self.job_id, self.attempt_id)):
            raise ValueError('Capture requires bounded job and attempt identifiers')


@dataclass(frozen=True)
class CaptureInfo:
    size_bytes: int
    sha256: str


class PrivateSpool:
    """One capture pair under an existing trusted 0700 disk directory.

    The caller must separately reserve disk capacity and inode/headroom using
    the eventual integration's admission contract. max_bytes is only this
    pair's byte quota; this class never alters TaskFS reservation policy.
    Use a case/job workspace covered by existing crash recovery. This class
    does not register a new persistent result store or sweep unknown files.
    """

    def __init__(self, root, owner, *, max_bytes=2 * STREAM_LIMIT_BYTES):
        if not isinstance(owner, CaptureOwner):
            raise TypeError('CaptureOwner is required')
        if type(max_bytes) is not int or not 0 <= max_bytes <= 2 * STREAM_LIMIT_BYTES:
            raise ValueError('Spool byte quota exceeds the unchanged stream limits')
        self.owner, self.max_bytes = owner, max_bytes
        self.root = Path(root)
        _require(self.root.is_absolute() and self.root.resolve(strict=True) == self.root,
                 'Spool root must be a canonical existing directory')
        self._lock = RLock()
        self._state, self._readers, self._files = 'new', set(), {}
        self._reserved = {}
        self._root_fd = self._directory_fd = None
        self._directory_identity = None
        self._cleanup_uncertain = False
        self._uncertain_fds = set()
        self.name = 'capture-' + uuid4().hex
        try:
            self._root_fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            parent = os.fstat(self._root_fd)
            _require(stat.S_ISDIR(parent.st_mode) and parent.st_uid == os.geteuid()
                     and stat.S_IMODE(parent.st_mode) == 0o700, 'Spool root is not private')
            self._root_identity = _inode(parent)
            os.mkdir(self.name, mode=0o700, dir_fd=self._root_fd)
            # Record before open too, so an open failure still permits exact
            # cleanup of our newly created, empty directory.
            self._directory_identity = _inode(os.stat(self.name, dir_fd=self._root_fd, follow_symlinks=False))
            self._directory_fd = os.open(self.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                         dir_fd=self._root_fd)
            self._check_directory()
            owner_body = (json.dumps({'schema': 'private-capture/v1', 'job': owner.job_id,
                                      'attempt': owner.attempt_id, 'nonce': self.name[8:]}, sort_keys=True) + '\n').encode()
            descriptor = self._new_file('owner.json')
            try:
                _write_all(descriptor, owner_body)
                os.fsync(descriptor)
            finally:
                self._close_writer('owner.json', descriptor)
            os.fsync(self._directory_fd)
            os.fsync(self._root_fd)
            self._state = 'open'
        except BaseException:
            self._state = 'failed'
            self.close()
            raise

    @property
    def directory(self):
        """Diagnostic ownership path; consumers use bounded iterators."""
        return self.root / self.name

    @property
    def cleanup_confirmed(self):
        return self._state == 'closed' and not self._cleanup_uncertain

    def _check_directory(self):
        _require(self._root_fd is not None and self._directory_fd is not None, 'Spool is closed')
        root_now = os.stat(self.root, follow_symlinks=False)
        _require(_inode(root_now) == self._root_identity and stat.S_ISDIR(root_now.st_mode)
                 and stat.S_IMODE(root_now.st_mode) == 0o700 and root_now.st_uid == os.geteuid(),
                 'Spool parent identity changed')
        listed = os.stat(self.name, dir_fd=self._root_fd, follow_symlinks=False)
        opened = os.fstat(self._directory_fd)
        _require(_inode(listed) == _inode(opened) == self._directory_identity
                 and stat.S_ISDIR(opened.st_mode) and opened.st_uid == os.geteuid()
                 and stat.S_IMODE(opened.st_mode) == 0o700, 'Spool directory identity changed')

    def _new_file(self, name):
        self._check_directory()
        if name in self._reserved:
            reservation, relative = self._reserved[name]
            return reservation._open_capture(relative, self)
        descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                             0o600, dir_fd=self._directory_fd)
        try:
            info = os.fstat(descriptor)
            _regular(info)
            _require(info.st_dev == self._directory_identity[0]
                     and stat.S_IMODE(info.st_mode) == 0o600, 'Spool file device or mode changed')
            self._files[name] = _inode(info)
            return descriptor
        except BaseException:
            self._close_writer(name, descriptor)
            raise

    def use_reserved_outputs(self, reservation, paths):
        """Bind the two actual KEEP_SIZE inodes before an actor may start.

        The physical allocator owns every normalized/checker destination too.
        Its close remains Busy until this capture has closed all aliases and
        removed its exact stdout/stderr inodes. No new files replace them.
        """
        if not isinstance(paths, dict) or set(paths) != set(_STREAMS):
            raise ValueError('Both stdout and stderr reservation paths are required')
        with self._lock:
            if self._state != 'open' or self._reserved or set(self._files) != {'owner.json'}:
                raise CaptureBusy('Output destinations were already configured or used')
            self._check_directory()
            reservation._bind_capture_outputs(self, paths)

    def _close_writer(self, name, descriptor):
        try:
            if name in self._reserved:
                reservation, relative = self._reserved[name]
                reservation._close_capture(relative, self, descriptor)
            else:
                os.close(descriptor)
        except BaseException as error:
            # Never unlink a potentially open writer and then report that its
            # physical reservation/arena has been released.
            self._cleanup_uncertain = True
            self._uncertain_fds.add(descriptor)
            failure = CaptureCleanupError('Capture writer close is unconfirmed')
            failure.spool_owner = self
            raise failure from error

    def capture(self, stdout, stderr, *, arena_device, actor_cleanup_confirmed, cancelled=None):
        """Borrow still-open sources after actor cleanup; never return a prefix.

        arena_device comes from the verified canonical arena. The stopped
        actor must have no surviving aliases/writers; caller retains that
        responsibility and must abort/quarantine if it is unconfirmed.
        """
        with self._lock:
            if self._state != 'open':
                raise CaptureBusy('Spool already owns a capture or is closed')
            self._state = 'copying'
        try:
            _require(actor_cleanup_confirmed is True, 'Actor cleanup is unconfirmed')
            _require(type(arena_device) is int and arena_device >= 0
                     and arena_device != self._directory_identity[0], 'Spool must live outside the source arena')
            sources, snapshots = {}, {}
            for name, source in zip(_STREAMS, (stdout, stderr)):
                _require(isinstance(source, io.IOBase) and not source.closed, 'Source is not an open owned file handle')
                _flush_source(source)  # Include buffered bytes before snapshotting the FD.
                descriptor = source.fileno()
                info = os.fstat(descriptor)
                _regular(info, links=(0, 1))
                _require(info.st_dev == arena_device, 'Source does not belong to the verified arena device')
                if info.st_size > STREAM_LIMIT_BYTES:
                    raise CaptureLimitExceeded(name, info.st_size)
                sources[name], snapshots[name] = source, _snapshot(info)
            _require(_inode(os.fstat(stdout.fileno())) != _inode(os.fstat(stderr.fileno())),
                     'stdout and stderr must be distinct source inodes')
            _require(sum(s[3] for s in snapshots.values()) <= self.max_bytes, 'Spool byte quota is insufficient')
            _cancel(cancelled)
            captured = {}
            for name in _STREAMS:
                descriptor = self._new_file(name)
                digest, position = hashlib.sha256(), 0
                try:
                    size = snapshots[name][3]
                    while position < size:
                        _cancel(cancelled)
                        body = os.pread(sources[name].fileno(), min(CHUNK_BYTES, size - position), position)
                        _require(body, 'Source ended before its verified size')
                        _write_all(descriptor, body, cancelled)
                        digest.update(body); position += len(body)
                    _cancel(cancelled)
                    _require(_snapshot(os.fstat(sources[name].fileno())) == snapshots[name],
                             'Source snapshot changed while copied')
                    os.fchmod(descriptor, 0o400)
                    os.fsync(descriptor)
                    captured[name] = (CaptureInfo(size, digest.hexdigest()), _snapshot(os.fstat(descriptor)))
                finally:
                    self._close_writer(name, descriptor)
            self._check_directory()
            os.fsync(self._directory_fd)
            _cancel(cancelled)
            with self._lock:
                self._state = 'pending'
            return PendingCapture(self, sources, snapshots, captured, cancelled)
        except BaseException:
            with self._lock:
                self._state = 'failed'
            self.close()
            raise

    def close(self):
        """Remove exact owned entries only; never wait for or close a reader FD."""
        with self._lock:
            if self._cleanup_uncertain:
                failure = CaptureCleanupError('Spool cleanup needs explicit recovery')
                failure.spool_owner = self
                raise failure
            if self._state == 'closed':
                return
            if self._state == 'copying' or self._readers:
                raise CaptureBusy('Capture operation or reader is still active')
            try:
                if self._directory_fd is not None:
                    self._check_directory()
                    _require(set(os.listdir(self._directory_fd)) == set(self._files), 'Unexpected spool entry; preserve it')
                    # Validate all before deleting any; hardlinks, foreign
                    # inodes and directories must never be swept recursively.
                    for name, identity in self._files.items():
                        info = os.stat(name, dir_fd=self._directory_fd, follow_symlinks=False)
                        _regular(info)
                        _require(_inode(info) == identity, 'Spool file identity changed before cleanup')
                    for name in self._files:
                        if name in self._reserved:
                            reservation, relative = self._reserved[name]
                            reservation._release_capture(relative, self)
                        else:
                            os.unlink(name, dir_fd=self._directory_fd)
                    os.fsync(self._directory_fd)
                if self._directory_identity is not None:
                    info = os.stat(self.name, dir_fd=self._root_fd, follow_symlinks=False)
                    _require(stat.S_ISDIR(info.st_mode) and _inode(info) == self._directory_identity,
                             'Spool directory changed before removal')
                    os.rmdir(self.name, dir_fd=self._root_fd)
                    os.fsync(self._root_fd)
                self._state = 'closed'
            except BaseException as error:
                self._cleanup_uncertain = True
                self._state = 'uncertain'
                raise CaptureCleanupError('Spool cleanup is unconfirmed; preserve ownership evidence') from error
            finally:
                for name in ('_directory_fd', '_root_fd'):
                    descriptor = getattr(self, name)
                    if descriptor is not None:
                        # Move ownership BEFORE close; Linux errors may already
                        # have released the FD, so never retry a recycled number.
                        setattr(self, name, None)
                        try:
                            os.close(descriptor)
                        except BaseException as error:
                            self._uncertain_fds.add(descriptor)
                            self._cleanup_uncertain = True
                            self._state = 'uncertain'
                            failure = CaptureCleanupError('Spool directory close is unconfirmed')
                            failure.spool_owner = self
                            raise failure from error

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class PendingCapture:
    """Full copies are sealed, but consumer ownership has not moved yet."""
    def __init__(self, spool, sources, snapshots, captured, cancelled):
        self._spool, self._sources, self._snapshots = spool, sources, snapshots
        self._captured, self._cancelled = captured, cancelled
        self._adopted = False

    def close_sources_and_adopt(self):
        spool = self._spool
        with spool._lock:
            if self._adopted or spool._state != 'pending':
                raise CaptureBusy('Pending capture was already consumed or closed')
            try:
                _cancel(self._cancelled)
                spool._check_directory()
                for name, source in self._sources.items():
                    _require(not source.closed, 'Source was released outside the tracked handoff')
                    _flush_source(source)
                    _require(not source.closed and _snapshot(os.fstat(source.fileno())) == self._snapshots[name],
                             'Source changed before its final release')
                errors = []
                for source in self._sources.values():
                    try:
                        source.close()
                    except BaseException as error:
                        errors.append(error)
                _require(not errors and all(source.closed for source in self._sources.values()),
                         'Original capture source release is unconfirmed')
                _cancel(self._cancelled)
                result = OwnedCapture(spool, self._captured)
                spool._state = 'owned'
                self._adopted = True
                self._sources = self._snapshots = None
                return result
            except BaseException:
                spool._state = 'failed'
                spool.close()
                raise

    def close(self):
        if not self._adopted:
            self._spool.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class OwnedCapture:
    """Consumer-owned full bytes; only bounded iteration/preview are exposed."""
    def __init__(self, spool, captured):
        self._spool, self._captured = spool, captured
        self._snapshot_leases = {}
        self.owner = spool.owner
        self.info = MappingProxyType({name: value[0] for name, value in captured.items()})

    @property
    def active_snapshot_leases(self):
        """Strong retained handles allow explicit retry after a failed with-exit."""
        with self._spool._lock:
            return MappingProxyType(dict(self._snapshot_leases))

    def snapshot_lease(self, stream):
        if stream not in _STREAMS:
            raise ValueError('Unknown capture stream')
        spool = self._spool
        with spool._lock:
            if spool._state != 'owned' or stream in spool._readers:
                raise CaptureBusy('Capture is closed or this stream already has a reader')
            spool._check_directory()
            descriptor = os.open(stream, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=spool._directory_fd)
            def release(lease):
                with spool._lock:
                    _require(self._snapshot_leases.get(stream) is lease and stream in spool._readers,
                             'Snapshot reader ownership changed')
                    del self._snapshot_leases[stream]
                    spool._readers.remove(stream)
            lease = SnapshotLease._pending(descriptor, release)
            self._snapshot_leases[stream] = lease
            spool._readers.add(stream)
            try:
                _require(_snapshot(os.fstat(descriptor)) == self._captured[stream][1], 'Sealed capture identity changed')
            except BaseException:
                lease.close(); raise
        try:
            lease._initialize()
        except BaseException:
            lease.close()
            raise
        return lease

    def iter_chunks(self, stream, *, cancelled=None):
        lease = self.snapshot_lease(stream)
        try:
            snapshot = lease.snapshot
            # Keep the snapshot operation active across yields. An external
            # close cannot invalidate this generator's live FD or return its
            # owner token; failed close remains explicitly retryable.
            with snapshot.operation():
                size, digest, position = self.info[stream].size_bytes, hashlib.sha256(), 0
                while position < size:
                    _cancel(cancelled)
                    body = snapshot.read_at(position, min(CHUNK_BYTES, size-position), cancelled=cancelled)
                    _require(body, 'Sealed capture ended unexpectedly')
                    digest.update(body); position += len(body)
                    yield body
                _cancel(cancelled)
                _require(digest.hexdigest() == self.info[stream].sha256, 'Sealed capture content changed')
        except SnapshotError as error:
            raise CaptureIdentityError('Sealed capture changed while read') from error
        finally:
            lease.close()

    def preview(self, stream, maximum=PREVIEW_LIMIT_BYTES):
        if stream not in _STREAMS:
            raise ValueError('Unknown capture stream')
        if type(maximum) is not int or not 0 <= maximum <= PREVIEW_LIMIT_BYTES:
            raise ValueError('Preview must retain its bounded byte limit')
        with self._spool._lock:
            if self._spool._state != 'owned':
                raise CaptureBusy('Capture is closed')
        chunks, left = [], maximum
        iterator = self.iter_chunks(stream)
        try:
            while left:
                try:
                    body = next(iterator)
                except StopIteration:
                    break
                chunks.append(body[:left]); left -= min(left, len(body))
        finally:
            iterator.close()
        return b''.join(chunks)

    def close(self):
        self._spool.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
