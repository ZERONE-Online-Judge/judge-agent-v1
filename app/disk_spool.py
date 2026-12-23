"""Disconnected ext4 reservations of the actual private destination inodes.

No actor, arena, admission constant or TaskFS state is changed here. Callers
must hold the existing native workspace lease until every owner is closed.
Only the canonical allocation.lock is shared with TaskFS creation: real
KEEP_SIZE extents, not a second promise/counter, consume the free capacity.
"""
from concurrent.futures import CancelledError
from contextlib import contextmanager
from dataclasses import dataclass
from functools import wraps
import ctypes
import errno
import fcntl
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import stat
from threading import RLock
from types import MappingProxyType

from .owned_capture import CaptureInfo, CaptureOwner
from .output_files import CHUNK_BYTES, NormalizationDuplicate, normalize_input_file
from .snapshot_lease import SnapshotLease
from .taskfs import RECOVERY_RESERVE_BYTES, _allocation_gate, _extra_reservations
from .workspace_registry import WorkspaceRegistry


FILE_LIMIT_BYTES = 128 * 1024**2
MAX_DESTINATIONS = 12
_EXT4_MAGIC = 0xef53
_KEEP_SIZE = 1
_CAPACITY = {errno.ENOSPC, errno.EDQUOT}
_UNSUPPORTED = {errno.ENOSYS, errno.EOPNOTSUPP}


class _StatFS(ctypes.Structure):
    _fields_ = [('kind', ctypes.c_long), ('rest', ctypes.c_byte * 112)]


# ctypes caches POINTER types strongly. Recreating the structure in each
# identity check would retain a new structure/pointer pair on every call.
_STATFS_POINTER = ctypes.POINTER(_StatFS)


class DiskReservationError(RuntimeError):
    pass


class DiskReservationCapacity(DiskReservationError):
    """Confirmed pre-actor cleanup; the existing capacity-defer path may run."""


class DiskReservationUnsupported(DiskReservationError):
    """Confirmed pre-actor cleanup; only the legacy capability path may run."""


class DiskReservationBusy(DiskReservationError):
    pass


class DiskReservationLost(DiskReservationError):
    """Actual allocated extents changed. Never declare this group actor-ready."""


class DiskReservationCleanup(DiskReservationError):
    """Unknown aliases/identity/cleanup require the existing quarantine path."""


def _need(value, reason):
    if not value:
        raise DiskReservationError(reason)


def _cancel(cancelled):
    if cancelled is not None and cancelled():
        raise CancelledError('Disk reservation was cancelled before actor admission')


def _inode(info):
    return info.st_dev, info.st_ino


def _private_directory(info):
    _need(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
          and stat.S_IMODE(info.st_mode) == 0o700, 'Destination directory is not private')


def _trusted_directory(info):
    _need(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
          and not info.st_mode & 0o022, 'Workspace/allocator directory is not trusted')


def _regular(info):
    _need(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
          and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) in (0o600, 0o400),
          'Destination type, owner, mode or link count changed')


def _mount_id(descriptor):
    with open('/proc/self/fdinfo/' + str(descriptor), encoding='ascii') as source:
        rows = source.read(4097)
    matches = re.findall(r'^mnt_id:\s*(\d+)\s*$', rows, re.MULTILINE)
    _need(len(rows) <= 4096 and len(matches) == 1,
          'Destination mount identity is unavailable')
    return int(matches[0])


def _filesystem_type(descriptor):
    """Fail closed on unqualified RAM/overlay/other filesystems.

    Linux ext2/3/4 share f_type; mountinfo's exact ext4 type is additionally
    required. fdinfo/mountinfo are read-only kernel facts, never shell tools.
    This intentionally supports the currently qualified Linux x86-64 ABI.
    """
    if ctypes.sizeof(ctypes.c_long) != 8 or os.uname().machine != 'x86_64':
        raise DiskReservationUnsupported('Persistent filesystem ABI is not qualified')
    value = _StatFS()
    libc = ctypes.CDLL(None, use_errno=True)
    call = libc.fstatfs
    call.argtypes, call.restype = [ctypes.c_int, _STATFS_POINTER], ctypes.c_int
    if call(descriptor, ctypes.byref(value)) != 0:
        raise OSError(ctypes.get_errno(), 'Cannot verify reservation filesystem')
    if value.kind != _EXT4_MAGIC:
        raise DiskReservationUnsupported('Only persistent ext4 destinations are qualified')
    wanted, found = _mount_id(descriptor), []
    device = os.fstat(descriptor).st_dev
    with open('/proc/self/mountinfo', encoding='utf-8', errors='surrogateescape') as source:
        for number, row in enumerate(source):
            _need(number < 65536 and len(row) <= 65536, 'Mount table exceeds the bounded parser')
            left, separator, right = row.partition(' - ')
            fields, details = left.split(), right.split()
            if fields and fields[0] == str(wanted):
                _need(separator and len(fields) >= 6 and len(details) >= 3,
                      'Destination mount record is invalid')
                found.append((fields[2], details[0]))
    if found != [(f'{os.major(device)}:{os.minor(device)}', 'ext4')]:
        raise DiskReservationUnsupported('Destination is not an exact persistent ext4 mount')
    return 'ext4'


def _allocate(descriptor, size):
    if size == 0:
        return
    libc = ctypes.CDLL(None, use_errno=True)
    call = getattr(libc, 'fallocate', None)
    if call is None:
        raise DiskReservationUnsupported('KEEP_SIZE allocation is unavailable')
    call.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_longlong, ctypes.c_longlong]
    call.restype = ctypes.c_int
    if call(descriptor, _KEEP_SIZE, 0, size) != 0:
        raise OSError(ctypes.get_errno(), 'KEEP_SIZE physical reservation failed')


def _validated_operation(function):
    """Share common anchors only inside one locked, non-yielding API call."""
    @wraps(function)
    def validated(self, *args, **kwargs):
        with self._lock:
            self._reject_prepare_reentry()
            if self._sealed_write_failed:
                raise DiskReservationBusy('Failed sealed preparation permits cleanup only')
            with self._validation_scope():
                return function(self, *args, **kwargs)
    return validated


@dataclass(frozen=True)
class ReservationInfo:
    maximum_bytes: int
    rounded_bytes: int
    allocated_bytes: int
    device: int
    inode: int


@dataclass(frozen=True)
class CheckerCasePolicy:
    """A finite named policy, never a generic public-directory exception."""
    order: int

    def __post_init__(self):
        if type(self.order) is not int or not 0 <= self.order <= 2147483647:
            raise ValueError('Checker case order must be a nonnegative bounded integer')

    @property
    def case_name(self):
        return f'{self.order:03d}'

    @property
    def paths(self):
        return {name:f'checker/checker-cases/{self.case_name}/{name}.txt'
                for name in ('input','actual','expected')}

    def validate_parent(self, parts, index, info):
        _need(tuple(parts) == ('checker','checker-cases',self.case_name),
              'Checker policy cannot authorize another destination parent')
        if index < 2:
            _trusted_directory(info)
            _need(stat.S_IMODE(info.st_mode) in (0o700,0o755), 'Checker ancestor mode is not qualified')
        else:
            _private_directory(info)


class _Entry:
    def __init__(self, relative, maximum, parent_fd, parent_identity, basename):
        self.relative, self.maximum = relative, maximum
        self.parent_fd, self.parent_identity, self.basename = parent_fd, parent_identity, basename
        self.descriptor = self.identity = None
        self.rounded = self.allocated = 0
        self.bound = None
        self.leases = set()
        self.released = self.lost = False


class DiskReservationSet:
    """Own bounded actual final paths, never escrow or dummy TaskFS states.

    reserve() returns with allocation.lock RELEASED, before the caller may
    acquire CPU/arena leases. No resource lease is obtained by this module.
    Paths are workspace-relative existing private directories + new files.
    Caller must not duplicate exposed tracked FDs or pass them to an actor.
    """
    @classmethod
    def reserve(cls, taskfs_root, workspace, owner, destinations, *, workspace_root, cancelled=None):
        return cls._create(taskfs_root,workspace,owner,destinations,workspace_root=workspace_root,
                           cancelled=cancelled,checker_policy=None)

    @classmethod
    def reserve_checker_case(cls, taskfs_root, workspace, owner, maxima, *, workspace_root, order, cancelled=None):
        """Reserve ONLY the three actual final host checker-case inodes."""
        policy = CheckerCasePolicy(order)
        if not isinstance(maxima,dict) or set(maxima) != {'input','actual','expected'}:
            raise ValueError('Checker reservation requires exactly input, actual and expected')
        destinations = {relative:maxima[name] for name,relative in policy.paths.items()}
        return cls._create(taskfs_root,workspace,owner,destinations,workspace_root=workspace_root,
                           cancelled=cancelled,checker_policy=policy)

    @classmethod
    def _create(cls, taskfs_root, workspace, owner, destinations, *, workspace_root, cancelled, checker_policy):
        value = cls.__new__(cls)
        value.owner = owner
        value._checker_policy = checker_policy
        value._lock, value._entries = RLock(), {}
        value._transient_fds, value._uncertain_fds = set(), set()
        value._closed = value._uncertain = False
        value._workspace_fd = value._root_fd = value._allocation_fd = None
        value._namespace_fd = value._filesystem_proof = None
        value._validation_active = False
        value._preparing = value._prepare_callback_active = value._prepare_reentered = False
        value._sealed_write_failed = False
        try:
            value._reserve(taskfs_root, workspace_root, workspace, destinations, cancelled)
            return value
        except BaseException as error:
            try:
                value.close()
            except BaseException as cleanup:
                # Retain the exact object for quarantine/recovery; do not
                # misclassify partial allocation as an ordinary capacity miss.
                failure = DiskReservationCleanup('Reservation cleanup is unconfirmed')
                failure.reservation = value
                raise failure from cleanup
            if isinstance(error, OSError) and error.errno in _CAPACITY:
                raise DiskReservationCapacity('Pre-actor disk capacity is unavailable') from error
            if isinstance(error, OSError) and error.errno in _UNSUPPORTED:
                raise DiskReservationUnsupported('KEEP_SIZE filesystem support is unavailable') from error
            raise

    def _reserve(self, taskfs_root, workspace_root, workspace, destinations, cancelled):
        if not isinstance(self.owner, CaptureOwner):
            raise TypeError('A bounded job/attempt owner is required')
        if not isinstance(destinations, dict) or not 1 <= len(destinations) <= MAX_DESTINATIONS:
            raise ValueError('A bounded destination mapping is required')
        if self._checker_policy is not None:
            _need(set(destinations) == set(self._checker_policy.paths.values()),
                  'Checker policy requires its exact three final paths')
        paths = []
        for relative, maximum in destinations.items():
            if (not isinstance(relative, str) or len(relative) > 512
                    or any(ord(c) < 32 or ord(c) == 127 for c in relative)):
                raise ValueError('Destination path must be a bounded relative path')
            parsed = PurePosixPath(relative)
            if (parsed.is_absolute() or parsed.as_posix() != relative
                    or not parsed.parts or any(p in ('.', '..') for p in parsed.parts)):
                raise ValueError('Destination path must be canonical and relative')
            if type(maximum) is not int or not 0 <= maximum <= FILE_LIMIT_BYTES:
                raise ValueError('Destination exceeds the unchanged individual file limit')
            paths.append((relative, maximum, parsed))
        allocation, root, work = Path(taskfs_root), Path(workspace_root), Path(workspace)
        _need(root.is_absolute() and root.resolve(strict=True) == root,
              'Workspace root must be canonical and preexisting')
        _need(allocation.is_absolute() and allocation.resolve(strict=True) == allocation
              and allocation in (root, root/'.taskfs'), 'Allocator must be the exact workspace-root TaskFS anchor')
        _need(work.is_absolute() and work.resolve(strict=True) == work and work.parent == root,
              'Workspace must be an existing immediate workspace-root child')
        # Match the existing registry's actual native job-name/path contract.
        WorkspaceRegistry(root)._path(work, 'native')
        self.root, self.taskfs_root, self.workspace = root, allocation, work
        self._root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        self._root_identity = _inode(os.fstat(self._root_fd))
        _trusted_directory(os.fstat(self._root_fd))
        self._allocation_fd = os.open(allocation, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        _trusted_directory(os.fstat(self._allocation_fd))
        self._allocation_identity = _inode(os.fstat(self._allocation_fd))
        self._workspace_fd = os.open(work.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                     dir_fd=self._root_fd)
        _trusted_directory(os.fstat(self._workspace_fd))
        self._workspace_identity = _inode(os.fstat(self._workspace_fd))
        _need(self._workspace_identity[0] == self._root_identity[0] == self._allocation_identity[0],
              'Workspace must share the TaskFS filesystem')
        self._pin_filesystem()
        registry = WorkspaceRegistry(allocation)
        from .settings import settings
        batch_fsync = getattr(settings, 'native_batch_reservation_fsync', False)
        with _allocation_gate(registry), self._lock, self._validation_scope():
            _cancel(cancelled)
            self._check_workspace()
            block = os.fstatvfs(self._workspace_fd).f_frsize
            _need(0 < block <= 1024**2, 'Unsupported allocation block size')
            rounded = sum(((maximum + block - 1) // block) * block for _, maximum, _ in paths)
            floor = RECOVERY_RESERVE_BYTES + _extra_reservations(allocation)
            if self._available() < floor + rounded:
                raise DiskReservationCapacity('Pre-actor space would consume existing recovery/extra reserves')
            for relative, maximum, parsed in paths:
                _cancel(cancelled)
                parent_fd = self._open_parent(parsed.parts[:-1])
                entry = _Entry(relative, maximum, parent_fd, _inode(os.fstat(parent_fd)), parsed.name)
                self._entries[relative] = entry
                self._transient_fds.remove(parent_fd)  # Transfer to the entry.
                entry.descriptor = os.open(entry.basename, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                                           0o600, dir_fd=parent_fd)
                entry.identity = _inode(os.fstat(entry.descriptor))
                entry.rounded = ((maximum + block - 1) // block) * block
                self._check_entry(entry)
                _allocate(entry.descriptor, entry.rounded)
                if not batch_fsync:
                    os.fsync(entry.descriptor)
                info = self._check_entry(entry)
                _need(info.st_size == 0 and info.st_blocks * 512 >= entry.rounded,
                      'Actual destination extents were not reserved with logical size zero')
                entry.allocated = info.st_blocks * 512
            if batch_fsync:
                # Keep every inode's original fsync, but finish this group's
                # allocations first. No actor or owner handoff can intervene.
                for entry in self._entries.values():
                    _cancel(cancelled)
                    info = self._check_entry(entry)
                    _need(info.st_size == 0 and info.st_blocks * 512 >= entry.rounded,
                          'Actual destination extents were not reserved with logical size zero')
                    os.fsync(entry.descriptor)
                    info = self._check_entry(entry)
                    _need(info.st_size == 0 and info.st_blocks * 512 >= entry.rounded,
                          'Actual destination extents were not reserved with logical size zero')
                    entry.allocated = info.st_blocks * 512
            # Each inode's actual extents remain durable before admission.
            # Publish all new names once per still-owned parent inode, not
            # once per sibling. Nothing is actor-ready before this barrier.
            parents = {}
            for entry in self._entries.values():
                parents.setdefault(entry.parent_identity, entry.parent_fd)
            for identity, descriptor in parents.items():
                _cancel(cancelled)
                info = os.fstat(descriptor)
                _private_directory(info)
                _need(_inode(info) == identity, 'Destination parent descriptor changed')
                os.fsync(descriptor)
            _cancel(cancelled)
            self.assert_reserved()
            if self._available() < floor:
                raise DiskReservationCapacity('Physical allocation consumed protected recovery/extra reserves')

    def _available(self):
        info = os.fstatvfs(self._workspace_fd)
        return info.f_bavail * info.f_frsize

    def _namespace_identity(self):
        # The namespace FD pins this kernel identity for this owner lifetime.
        # mountinfo below describes the process leader, so a caller which has
        # independently changed its thread namespace is never allowed reuse.
        wanted = _inode(os.fstat(self._namespace_fd))
        _need(_inode(os.stat('/proc/thread-self/ns/mnt')) == wanted
              == _inode(os.stat('/proc/self/ns/mnt')),
              'Reservation mount namespace changed')
        return wanted

    def _filesystem_anchors(self):
        anchors = []
        for name in ('root', 'workspace', 'allocation'):
            descriptor = getattr(self, '_' + name + '_fd')
            info = os.fstat(descriptor)
            _trusted_directory(info)
            _need(_inode(info) == getattr(self, '_' + name + '_identity'),
                  'Reservation filesystem anchor changed')
            anchors.append((descriptor, _inode(info), _mount_id(descriptor)))
        return tuple(anchors)

    def _pin_filesystem(self):
        self._namespace_fd = os.open('/proc/thread-self/ns/mnt', os.O_RDONLY | os.O_CLOEXEC)
        namespace, anchors = self._namespace_identity(), self._filesystem_anchors()
        # Only this first, still-owned mount receives a reusable type proof.
        # Distinct mounts always retain the original full verification path.
        _filesystem_type(self._root_fd)
        for descriptor, identity, mount_id in anchors[1:]:
            if (identity[0], mount_id) != (anchors[0][1][0], anchors[0][2]):
                _filesystem_type(descriptor)
        _need((namespace, anchors) == (self._namespace_identity(), self._filesystem_anchors()),
              'Reservation filesystem changed during qualification')
        self._filesystem_proof = namespace, anchors

    def _check_filesystem_proof(self):
        self._live()
        try:
            _need(self._filesystem_proof is not None
                  and self._filesystem_proof == (self._namespace_identity(), self._filesystem_anchors()),
                  'Reservation filesystem proof changed')
        except BaseException as error:
            # Do not close or retry an anchor FD whose identity is unknown.
            self._filesystem_proof = None
            self._uncertain = True
            raise DiskReservationCleanup('Reservation filesystem ownership is unconfirmed') from error

    @contextmanager
    def _validation_scope(self):
        # The RLock excludes another caller. Nested public helpers belong to
        # this same synchronous operation, never to an actor or a returned lease.
        if self._validation_active:
            yield
            return
        self._check_filesystem_proof()
        self._validation_active = True
        try:
            yield
        finally:
            self._validation_active = False
            # Recheck even when the operation raised or was cancelled. Unknown
            # anchors quarantine rather than returning an apparently safe lease.
            self._check_filesystem_proof()

    def _check_filesystem(self, descriptor):
        self._live()
        if not self._validation_active:
            self._check_filesystem_proof()
        # Every destination still verifies its own FD and mount before/after;
        # only the common namespace/three-anchor proof above is shared.
        before, mount_id = os.fstat(descriptor), _mount_id(descriptor)
        root = self._filesystem_proof[1][0]
        if (before.st_dev, mount_id) != (root[1][0], root[2]):
            _filesystem_type(descriptor)  # No second-mount/global/TTL cache.
        _need(_inode(os.fstat(descriptor)) == _inode(before)
              and _mount_id(descriptor) == mount_id,
              'Destination filesystem identity changed')

    def _check_workspace(self):
        root_now = os.stat(self.root, follow_symlinks=False)
        _trusted_directory(root_now)
        _need(_inode(root_now) == self._root_identity, 'Workspace root identity changed')
        allocation = os.stat(self.taskfs_root, follow_symlinks=False)
        _trusted_directory(allocation)
        _need(_inode(allocation) == _inode(os.fstat(self._allocation_fd)) == self._allocation_identity,
              'TaskFS allocator identity changed')
        listed = os.stat(self.workspace.name, dir_fd=self._root_fd, follow_symlinks=False)
        _trusted_directory(listed)
        _need(_inode(listed) == _inode(os.fstat(self._workspace_fd)) == self._workspace_identity,
              'Workspace identity changed')

    def _open_parent(self, parts):
        descriptor = fcntl.fcntl(self._workspace_fd, fcntl.F_DUPFD_CLOEXEC, 0)
        self._transient_fds.add(descriptor)
        try:
            for index,name in enumerate(parts):
                following = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                    dir_fd=descriptor)
                self._transient_fds.add(following)  # Own the new FD BEFORE closing the old one.
                previous, descriptor = descriptor, following
                self._close_transient(previous)
                if self._checker_policy is None:
                    _private_directory(os.fstat(descriptor))
                else:
                    self._checker_policy.validate_parent(parts,index,os.fstat(descriptor))
                _need(os.fstat(descriptor).st_dev == self._root_identity[0], 'Destination crosses a filesystem')
            _private_directory(os.fstat(descriptor))
            self._check_filesystem(descriptor)
            return descriptor
        except BaseException:
            if descriptor in self._transient_fds:
                self._close_transient(descriptor)
            raise

    def _close_transient(self, descriptor):
        _need(descriptor in self._transient_fds, 'Temporary descriptor ownership changed')
        self._transient_fds.remove(descriptor)  # Attempt exactly once, even if Linux already closed it.
        try:
            os.close(descriptor)
        except BaseException as error:
            self._uncertain_fds.add(descriptor)
            self._filesystem_proof = None
            self._uncertain = True
            raise DiskReservationCleanup('Temporary destination descriptor close is unconfirmed') from error

    def _check_entry(self, entry):
        self._check_workspace()
        _private_directory(os.fstat(entry.parent_fd))
        # Re-walk from the trusted workspace so a renamed ancestor cannot
        # leave an unreachable reservation falsely reported as actor-ready.
        current = self._open_parent(PurePosixPath(entry.relative).parts[:-1])
        try:
            _need(_inode(os.fstat(current)) == entry.parent_identity, 'Destination parent identity changed')
        finally:
            self._close_transient(current)
        info = os.stat(entry.basename, dir_fd=entry.parent_fd, follow_symlinks=False)
        _regular(info)
        _need(_inode(info) == entry.identity and info.st_dev == self._root_identity[0],
              'Destination identity changed')
        if entry.descriptor is not None:
            _need(_inode(os.fstat(entry.descriptor)) == entry.identity, 'Owned destination descriptor changed')
        _need(info.st_size <= entry.maximum, 'Destination exceeds its unchanged byte cap')
        return info

    def _live(self):
        if self._uncertain:
            raise DiskReservationCleanup('Reservation requires quarantine recovery')
        _need(not self._closed, 'Reservation is closed')

    def _reject_prepare_reentry(self):
        if self._prepare_callback_active:
            self._prepare_reentered = True
            raise DiskReservationBusy('Sealed preparation callback cannot reenter its owner')

    def _prepare_callback(self, function, *args):
        self._prepare_callback_active = True
        try:
            result = function(*args)
            if self._prepare_reentered:
                raise DiskReservationBusy('Sealed preparation callback attempted owner reentry')
            return result
        finally:
            self._prepare_callback_active = False

    @property
    def cleanup_confirmed(self):
        return self._closed and not self._uncertain

    @property
    def info(self):
        with self._lock:
            self._live()
            return MappingProxyType({name: ReservationInfo(e.maximum, e.rounded, e.allocated, *e.identity)
                                     for name, e in self._entries.items() if not e.released})

    @_validated_operation
    def assert_reserved(self):
        """Capacity identity only; actor admission additionally calls actor_ready."""
        with self._lock:
            self._live()
            for entry in self._entries.values():
                if entry.released:
                    continue
                info = self._check_entry(entry)
                if entry.lost or info.st_blocks * 512 < entry.rounded:
                    entry.lost = True
                    raise DiskReservationLost('Actual destination reservation was lost; cleanup before retry')
            return True

    @_validated_operation
    def actor_ready(self, *, require_empty=False):
        """Pre-actor barrier only, never an actor/resource lease acquisition.

        Preparation aliases must be closed, all destinations must still exist,
        and any bound capture must not have started consuming its reservation.
        The future caller must serialize this with its own case lifecycle.
        """
        with self._lock:
            self._live()
            if self._transient_fds or any(e.leases for e in self._entries.values()):
                raise DiskReservationBusy('Preparation reader/writer is still active')
            _need(not any(e.released for e in self._entries.values()),
                  'A consumed destination reservation cannot admit another actor')
            _need(all(e.bound is None or e.bound._state == 'open' for e in self._entries.values()),
                  'A capture already started consuming its reservation')
            if require_empty:
                _need(all(self._check_entry(entry).st_size == 0 for entry in self._entries.values()),
                      'Only unwritten reserved files may be reused')
            return self.assert_reserved()

    @_validated_operation
    def writer(self, relative):
        with self._lock:
            self._live(); self.assert_reserved()
            entry = self._entries[relative]
            if entry.released or entry.bound is not None or entry.leases:
                raise DiskReservationBusy('Destination is already owned or in use')
            info = self._check_entry(entry)
            _need(info.st_size == 0 and stat.S_IMODE(info.st_mode) == 0o600,
                  'Writer requires the actual empty private reserved inode')
            descriptor = fcntl.fcntl(entry.descriptor, fcntl.F_DUPFD_CLOEXEC, 0)
            self._transient_fds.add(descriptor)
            lease = DiskWriterLease(self, entry, descriptor)
            entry.leases.add(lease)
            self._transient_fds.remove(descriptor)
            return lease

    @_validated_operation
    def seal(self, relative):
        """Seal the exact reserved inode after ALL writer/normalizer aliases.

        No FD changes owners: the already tracked internal descriptor performs
        fchmod/fsync. Subsequent writer() calls require0600 and are rejected.
        The internal descriptor is never exposed as a writable actor handle.
        """
        with self._lock:
            self._live(); self.assert_reserved()
            entry = self._entries[relative]
            if self._transient_fds or entry.leases or entry.bound is not None or entry.released:
                raise DiskReservationBusy('Destination cannot seal while an alias/owner is active')
            try:
                before = self._check_entry(entry)
                os.fchmod(entry.descriptor,0o400)
                os.fsync(entry.descriptor)
                final = self._check_entry(entry)
                _need(stat.S_IMODE(final.st_mode) == 0o400
                      and final.st_size == before.st_size and final.st_mtime_ns == before.st_mtime_ns,
                      'Sealed destination content or mode changed')
            except BaseException as error:
                self._uncertain = True
                raise DiskReservationCleanup('Destination sealing is unconfirmed') from error

    @_validated_operation
    def write_sealed(self, relative, blocks, total, *, cancelled=None):
        """One checker-only synchronous write/close/seal; expose no writer.

        Reuse the original per-file checks and fsync under one entry/exit
        common proof. No scope survives this return, an actor or a snapshot.
        A failed producer cannot admit an actor or reuse a partial write.
        """
        with self._lock:
            self._live()
            _need(self._checker_policy is not None, 'Sealed writes require the exact checker policy')
            entry = self._entries[relative]
            if type(total) is not int or not 0 <= total <= entry.maximum:
                raise ValueError('Checker content exceeds its pre-reserved byte cap')
            if self._preparing or self._transient_fds or any(e.leases or e.bound is not None
                                                           for e in self._entries.values()):
                raise DiskReservationBusy('Sealed preparation requires exclusive destination ownership')
            self._preparing, self._prepare_reentered = True, False
            digest, offset = hashlib.sha256(), 0
            try:
                with self.writer(relative) as writer:
                    iterator = self._prepare_callback(iter, blocks)
                    while True:
                        try:
                            block = self._prepare_callback(next, iterator)
                        except StopIteration:
                            break
                        _need(isinstance(block, bytes), 'Checker source is not bounded bytes')
                        view = memoryview(block)
                        _need(len(view) <= CHUNK_BYTES, 'Checker source block exceeds its byte cap')
                        while view:
                            self._prepare_callback(_cancel, cancelled)
                            _need(offset + len(view) <= total, 'Checker source exceeded its fixed byte length')
                            count = os.pwrite(writer.fileno(), view, offset)
                            if not 0 < count <= len(view):
                                raise OSError(errno.EIO, 'Checker write made no progress')
                            digest.update(view[:count]); offset += count; view = view[count:]
                    self._prepare_callback(_cancel, cancelled)
                    _need(not self._prepare_reentered and offset == total,
                          'Checker source ended early or attempted owner reentry')
                self.seal(relative)
                return CaptureInfo(total, digest.hexdigest())
            except BaseException:
                self._sealed_write_failed = True
                raise
            finally:
                self._preparing = self._prepare_callback_active = False

    @_validated_operation
    def snapshot_lease(self, relative):
        with self._lock:
            self._live(); self.assert_reserved()
            entry = self._entries[relative]
            if entry.released or entry.bound is not None or entry.leases:
                raise DiskReservationBusy('Destination is already owned or in use')
            self._check_entry(entry)
            descriptor = os.open(entry.basename, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=entry.parent_fd)
            self._transient_fds.add(descriptor)
            try:
                _need(_inode(os.fstat(descriptor)) == entry.identity, 'Read descriptor identity changed')
            except BaseException:
                self._close_transient(descriptor); raise
            def release(lease):
                with self._lock:
                    _need(lease in entry.leases, 'Snapshot lease token changed')
                    entry.leases.remove(lease)
            lease = SnapshotLease._pending(descriptor, release)
            entry.leases.add(lease)
            self._transient_fds.remove(descriptor)
        try:
            lease._initialize()
        except BaseException:
            lease.close(); raise
        return lease

    @property
    def active_leases(self):
        with self._lock:
            return tuple(lease for entry in self._entries.values() for lease in entry.leases)

    @_validated_operation
    def _bind_capture_outputs(self, spool, paths):
        with self._lock:
            self._live(); self.assert_reserved()
            entries = []
            for stream in ('stdout', 'stderr'):
                entry = self._entries[paths[stream]]
                if entry.bound is not None or entry.leases or entry.released:
                    raise DiskReservationBusy('Capture destination is already owned')
                _need(self.owner == spool.owner and entry.basename == stream
                      and entry.parent_identity == spool._directory_identity
                      and entry.maximum == FILE_LIMIT_BYTES, 'Capture reservation owner/path/limit mismatch')
                _need(self._check_entry(entry).st_size == 0, 'Capture destination is not empty')
                entries.append((stream, entry))
            # Validate BOTH before mutating either. A bad second path/owner is
            # a pre-actor caller error, not a half-transferred capture.
            for stream, entry in entries:
                try:
                    os.close(entry.descriptor); entry.descriptor = None
                except BaseException as error:
                    self._uncertain = True
                    raise DiskReservationCleanup('Capture descriptor handoff is unconfirmed') from error
                entry.bound = spool
                spool._files[stream] = entry.identity
                spool._reserved[stream] = self, entry.relative

    @_validated_operation
    def _open_capture(self, relative, spool):
        with self._lock:
            self._live(); self.assert_reserved()
            entry = self._entries[relative]
            _need(entry.bound is spool and not entry.leases and not entry.released,
                  'Capture does not own this reserved inode')
            _need(self._check_entry(entry).st_size == 0, 'Capture destination was already written')
            descriptor = os.open(entry.basename, os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=entry.parent_fd)
            self._transient_fds.add(descriptor)
            try:
                _need(_inode(os.fstat(descriptor)) == entry.identity, 'Capture opened a different reserved inode')
            except BaseException:
                self._close_transient(descriptor); raise
            entry.leases.add(descriptor)
            self._transient_fds.remove(descriptor)
            return descriptor

    def _close_capture(self, relative, spool, descriptor):
        with self._lock:
            self._reject_prepare_reentry()
            entry = self._entries[relative]
            _need(entry.bound is spool and descriptor in entry.leases, 'Capture writer ownership changed')
            try:
                os.close(descriptor)
            except BaseException as error:
                self._uncertain = True
                raise DiskReservationCleanup('Capture writer close is unconfirmed') from error
            entry.leases.remove(descriptor)

    @_validated_operation
    def _release_capture(self, relative, spool):
        with self._lock:
            self._live()
            entry = self._entries[relative]
            if entry.bound is not spool or entry.leases:
                raise DiskReservationBusy('Capture still has a writer or ownership changed')
            try:
                self._remove(entry)
                entry.bound = None
            except BaseException as error:
                self._uncertain = True
                raise DiskReservationCleanup('Bound capture reservation cleanup is unconfirmed') from error

    def _remove(self, entry):
        if entry.released:
            return
        if entry.identity is not None:
            self._check_entry(entry)
        if entry.descriptor is not None:
            # Linux close errors are ambiguous: never retry an FD which may
            # have been recycled, and never declare its disk capacity free.
            os.close(entry.descriptor); entry.descriptor = None
        if entry.identity is not None:
            os.unlink(entry.basename, dir_fd=entry.parent_fd)
            os.fsync(entry.parent_fd)
            try:
                os.stat(entry.basename, dir_fd=entry.parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise DiskReservationCleanup('Reserved destination removal is unconfirmed')
        os.close(entry.parent_fd); entry.parent_fd = None
        entry.released = True

    def close(self):
        with self._lock:
            self._reject_prepare_reentry()
            if self._uncertain:
                raise DiskReservationCleanup('Reservation cleanup requires explicit recovery')
            if self._closed:
                return
            if any(e.leases or e.bound is not None for e in self._entries.values()):
                raise DiskReservationBusy('Destination reader/writer/capture owner is still active')
            try:
                for entry in self._entries.values():
                    if not entry.released and entry.identity is None and entry.descriptor is not None:
                        # O_EXCL succeeded but its initial fstat may have
                        # failed. Recover identity from our still-owned FD and
                        # prove the dirent matches before deleting anything.
                        entry.identity = _inode(os.fstat(entry.descriptor))
                    if not entry.released and entry.identity is not None:
                        self._check_entry(entry)  # Validate all before removing any.
                for entry in self._entries.values():
                    self._remove(entry)
                for descriptor in tuple(self._transient_fds):
                    self._close_transient(descriptor)
                if self._filesystem_proof is not None:
                    # Captures can already have released every entry. Their
                    # absence does not prove these final anchor FDs are ours.
                    self._check_filesystem(self._root_fd)
                self._filesystem_proof = None
                for attribute in ('_workspace_fd', '_allocation_fd', '_root_fd', '_namespace_fd'):
                    descriptor = getattr(self, attribute)
                    if descriptor is not None:
                        setattr(self, attribute, None)  # A close is attempted only once.
                        try:
                            os.close(descriptor)
                        except BaseException:
                            self._uncertain_fds.add(descriptor)
                            raise
                self._closed = True
            except BaseException as error:
                self._uncertain = True
                raise DiskReservationCleanup('Physical reservation cleanup is unconfirmed') from error

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class DiskWriterLease:
    """Explicit tracked raw FD; close before snapshot, actor or reservation close.

    The owner retains the lease on unknown close. ftruncate rollback can drop
    KEEP_SIZE extents; detect that after closing the alias and forbid reuse.
    """
    def __init__(self, owner, entry, descriptor):
        self._owner, self._entry, self._fd = owner, entry, descriptor
        self._closed = self._uncertain = False
        self._aliases = set()

    def fileno(self):
        with self._owner._lock:
            self._owner._reject_prepare_reentry()
            _need(not self._closed and not self._uncertain, 'Destination writer is closed or quarantined')
            return self._fd

    @property
    def closed(self):
        return self._closed

    @property
    def normalization_aliases(self):
        with self._owner._lock:
            return tuple(self._aliases)

    def _normalization_duplicate(self, descriptor):
        owner = self._owner
        with owner._lock:
            owner._reject_prepare_reentry()
            _need(descriptor == self.fileno() and self in self._entry.leases,
                  'Normalization destination lease does not own this descriptor')
            if self._aliases:
                raise DiskReservationBusy('Destination normalization is already active')
            owned_fd = fcntl.fcntl(descriptor, fcntl.F_DUPFD_CLOEXEC, 0)
            owner._transient_fds.add(owned_fd)
            def released(alias):
                with owner._lock:
                    _need(alias in self._aliases, 'Normalization alias token changed')
                    self._aliases.remove(alias)
            def uncertain(_):
                with owner._lock:
                    self._uncertain = owner._uncertain = True
            alias = NormalizationDuplicate(owned_fd, released, uncertain)
            self._aliases.add(alias)
            owner._transient_fds.remove(owned_fd)
            return alias

    def normalize(self, source, *, origin, cancelled=None):
        return normalize_input_file(source, self.fileno(), origin=origin,
                                    cancelled=cancelled, destination_lease=self)

    def close(self):
        owner, entry = self._owner, self._entry
        with owner._lock:
            owner._reject_prepare_reentry()
            if self._closed:
                return
            if self._uncertain:
                raise DiskReservationCleanup('Writer close requires quarantine recovery')
            if self._aliases:
                raise DiskReservationBusy('Normalization still owns a destination duplicate')
            try:
                os.close(self._fd)
            except BaseException as error:
                self._uncertain = owner._uncertain = True
                raise DiskReservationCleanup('Destination writer close is unconfirmed') from error
            self._fd = None
            entry.leases.remove(self)
            self._closed = True
            info = owner._check_entry(entry)
            if info.st_blocks * 512 < entry.rounded:
                entry.lost = True
                raise DiskReservationLost('Writer lost physical extents; cleanup before capacity retry')

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
