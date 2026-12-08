"""Experimental job-local finite filesystems; no cross-job cache.

The caller still creates and cleans a new Isolate for every invocation. A
filesystem is reusable only after actor cleanup and all inherited FDs are
positively closed. Compilers must never use this pool.
"""
from concurrent.futures import CancelledError
from contextlib import contextmanager
from dataclasses import dataclass
import errno
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import time
from threading import Condition
from uuid import uuid4

from .memory_pool import WorkerUnhealthyError, check_healthy, quarantine
from .taskfs import (TaskFilesystem, NativeJournalTaskFilesystem, TaskFSError, TaskFSIdentityError,
                     TaskFSCapacityError, DEFAULT_INODES, _call, require)
from .taskfs_flush import FLUSH_HELPER, verify_flush_helper


class _ResetResidual(RuntimeError):
    """Known stopped actor, but resetting its filesystem was not sufficient."""


class NativeShmUnmountError(TaskFSError):
    """A normal live unmount failed; retain errno without a path or stderr."""
    def __init__(self, number, diagnostics):
        super().__init__('Native live shared-memory unmount failed')
        self.errno = number
        self.diagnostics = diagnostics


_SHM_DIAGNOSTIC_FIELDS = frozenset({
    'pre_mount_id', 'pre_device', 'pre_path_inode', 'pre_mount_namespace', 'pre_pid_namespace',
    'post_identity_complete', 'post_path_same', 'post_mount_same', 'post_device_same',
    'post_namespace_same', 'owned_process_scan_complete', 'processes_observed',
    'owned_processes_observed', 'other_processes_observed', 'other_pid_namespace_processes', 'fd_entries_observed',
    'owned_fd_device_refs', 'owned_fd_mount_refs', 'owned_cwd_refs', 'owned_root_refs',
    'owned_mmap_refs', 'other_device_refs', 'kernel_reference_absence_proven',
    'diagnostic_failed', 'helper_failed', 'helper_timed_out', 'elapsed_ms',
    'attempt_count', 'first_errno', 'last_errno', 'busy_retry_elapsed_ms',
    'busy_retry_exhausted', 'operation_deadline_expired', 'normal_unmount_returned'})

_SHM_BUSY_SECONDS = .250
_SHM_BUSY_ATTEMPTS = 4
_SHM_BUSY_BACKOFF = .020


def _normal_shm_unmount(path, *, deadline=None):
    # Keep the canonical 15-second kill/reap boundary around one normal
    # syscall. Only the new explicit C mode returns a fixed errno integer.
    target = os.fspath(path)
    require(isinstance(target, str) and '\0' not in target
            and target.startswith('/') and len(os.fsencode(target)) < 4096,
            'Native shared-memory unmount path is invalid')
    verify_flush_helper(FLUSH_HELPER)
    timeout = 15 if deadline is None else min(15, deadline-time.monotonic())
    if timeout <= 0:
        raise NativeShmUnmountError(None, {'operation_deadline_expired': True})
    try:
        result = subprocess.run([str(FLUSH_HELPER), '--umount-shm', target],
                                capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise NativeShmUnmountError(None, {'helper_timed_out': True}) from None
    except OSError:
        raise NativeShmUnmountError(None, {'helper_failed': True}) from None
    if result.returncode != 0 or not isinstance(result.stdout, bytes) or not 2 <= len(result.stdout) <= 5:
        raise NativeShmUnmountError(None, {'helper_failed': True})
    try:
        number = int(result.stdout)
    except ValueError:
        raise NativeShmUnmountError(None, {'helper_failed': True}) from None
    if not 0 <= number < 4096 or result.stdout != f'{number}\n'.encode():
        raise NativeShmUnmountError(None, {'helper_failed': True})
    if number:
        raise NativeShmUnmountError(number, {})


def _shm_fd_identity(path):
    """Read then close the probe FD before unmount: never pin our own target."""
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        opened = os.fstat(descriptor)
        body = Path(f'/proc/self/fdinfo/{descriptor}').read_text()
        require(len(body) <= 65536, 'Native shared-memory FD identity is too large')
        ids = [int(line.split(':', 1)[1]) for line in body.splitlines() if line.startswith('mnt_id:')]
        require(len(ids) == 1 and ids[0] > 0, 'Native shared-memory FD mount identity is missing')
        current = path.lstat()
        require(stat.S_ISDIR(current.st_mode) and (current.st_dev, current.st_ino) ==
                (opened.st_dev, opened.st_ino), 'Native shared-memory path changed while opened')
        return dict(mount_id=ids[0], device=opened.st_dev, path_inode=opened.st_ino,
                    mount_namespace=os.stat('/proc/thread-self/ns/mnt').st_ino,
                    pid_namespace=os.stat('/proc/self/ns/pid').st_ino)
    finally:
        os.close(descriptor)


def _proc_text(path, maximum):
    with path.open('rb') as stream:
        body = stream.read(maximum + 1)
    if len(body) > maximum:
        raise ValueError('Bounded process observation exceeded its byte cap')
    return body


def _process_stamp(root):
    body = _proc_text(root/'stat', 4096)
    fields = body[body.rindex(b')')+2:].split()
    return int(fields[1]), int(fields[19])  # ppid and start ticks; never argv/comm.


def _shm_failure_diagnostics(path, before):
    """Best-effort bounded counts only, never a kernel-reference absence proof.

    Owned means this worker and its observed descendants, including children
    in nested PID namespaces. Other visible processes and incomplete reads are
    explicit. Nothing here permits unmount retry, reuse or successful cleanup.
    """
    start = time.monotonic()
    value = {**{'pre_'+key: item for key, item in before.items()},
        'post_identity_complete': False, 'post_path_same': False, 'post_mount_same': False,
        'post_device_same': False, 'post_namespace_same': False,
        'owned_process_scan_complete': False, 'processes_observed': 0,
        'owned_processes_observed': 0, 'other_processes_observed': 0,
        'other_pid_namespace_processes': 0,
        'fd_entries_observed': 0, 'owned_fd_device_refs': 0, 'owned_fd_mount_refs': 0,
        'owned_cwd_refs': 0, 'owned_root_refs': 0, 'owned_mmap_refs': 0,
        'other_device_refs': 0, 'kernel_reference_absence_proven': False}
    try:
        after = _shm_fd_identity(path)
        value.update(post_identity_complete=True,
            post_path_same=after['path_inode'] == before['path_inode'] and after['device'] == before['device'],
            post_mount_same=after['mount_id'] == before['mount_id'],
            post_device_same=after['device'] == before['device'],
            post_namespace_same=after['mount_namespace'] == before['mount_namespace']
                and after['pid_namespace'] == before['pid_namespace'])
    except (OSError, ValueError, TaskFSError):
        pass
    try:
        def budget():
            if time.monotonic()-start >= .25:
                raise ValueError('Process observation deadline reached')
        processes = {}
        with os.scandir('/proc') as entries:
            for entry in entries:
                budget()
                if not entry.name.isdecimal():
                    continue
                if len(processes) >= 1024:
                    raise ValueError('Process observation count exceeded')
                root = Path('/proc')/entry.name
                namespace = os.stat(root/'ns/pid').st_ino
                processes[int(entry.name)] = (root, _process_stamp(root), namespace)
        if os.getpid() not in processes:
            raise ValueError('Worker process identity was not observed')
        owned = {os.getpid()}
        while True:
            added = {pid for pid, (_, (ppid, _), _) in processes.items() if ppid in owned}-owned
            if not added:
                break
            owned.update(added)
        map_bytes = 0
        for pid, (root, stamp, namespace) in processes.items():
            budget()
            ours = pid in owned
            value['processes_observed'] += 1
            value['owned_processes_observed' if ours else 'other_processes_observed'] += 1
            if namespace != before['pid_namespace']:
                value['other_pid_namespace_processes'] += 1
            for name in ('cwd', 'root'):
                if os.stat(root/name).st_dev == before['device']:
                    key = 'owned_'+name+'_refs' if ours else 'other_device_refs'
                    value[key] += 1
            with os.scandir(root/'fd') as entries:
                for entry in entries:
                    budget()
                    value['fd_entries_observed'] += 1
                    if value['fd_entries_observed'] > 8192:
                        raise ValueError('FD observation count exceeded')
                    if os.stat(entry.path).st_dev == before['device']:
                        value['owned_fd_device_refs' if ours else 'other_device_refs'] += 1
                    body = _proc_text(root/'fdinfo'/entry.name, 65536)
                    ids = [int(line.split(b':',1)[1]) for line in body.splitlines() if line.startswith(b'mnt_id:')]
                    if ours and ids == [before['mount_id']]:
                        value['owned_fd_mount_refs'] += 1
            body = _proc_text(root/'maps', min(256*1024, 1024**2-map_bytes))
            map_bytes += len(body)
            wanted = f'{os.major(before["device"]):x}:{os.minor(before["device"]):x}'.encode()
            for line in body.splitlines():
                fields = line.split(None, 5)
                if len(fields) < 5:
                    raise ValueError('Process mapping identity is incomplete')
                major, minor = fields[3].split(b':')
                if f'{int(major,16):x}:{int(minor,16):x}'.encode() == wanted:
                    value['owned_mmap_refs' if ours else 'other_device_refs'] += 1
            if _process_stamp(root) != stamp or os.stat(root/'ns/pid').st_ino != namespace:
                raise ValueError('Process identity changed during observation')
        value['owned_process_scan_complete'] = True
    except (OSError, ValueError, IndexError):
        pass
    value['elapsed_ms'] = max(0, min(1000000, int((time.monotonic()-start)*1000)))
    return value


class NativeKernelShmTaskFilesystem(TaskFilesystem):
    """Fresh native v1 only: kernel reads, canonical writes and unmounts.

    Allocation, recovery and final teardown retain the canonical metadata
    utilities. No mount, loop association or receipt is cached or reused.
    """
    def __init__(self, root, token):
        super().__init__(root, token)
        self._live_shm_kernel_probes = False

    @classmethod
    def create(cls, root, **kwargs):
        result = super().create(root, **kwargs)
        result._live_shm_kernel_probes = True
        return result

    @classmethod
    def from_state(cls, root, token):
        # A restored arena is never promoted to this live-only reader.
        return TaskFilesystem.from_state(root, token)

    def _kernel_shm_mount(self):
        from .taskfs_identity import mount_snapshot, mount_at, require_writable_root, KernelProbeError
        require(self._live_shm_kernel_probes, 'Kernel shm reads require a fresh live native arena')
        try:
            namespace = self._state['namespace']
            require(os.readlink('/proc/thread-self/ns/mnt') ==
                    os.readlink('/proc/self/ns/mnt') == namespace,
                    'Native shared-memory namespace changed')
            row = mount_at(self.shm, mount_snapshot(), strict_absence=True)
            if row is not None:
                require_writable_root(row)
                require(row['fstype'] == 'tmpfs', 'Native shared-memory mount is not tmpfs')
            require(os.readlink('/proc/thread-self/ns/mnt') ==
                    os.readlink('/proc/self/ns/mnt') == namespace,
                    'Native shared-memory namespace changed')
            return row
        except (KernelProbeError, OSError, ValueError, KeyError) as error:
            raise TaskFSIdentityError('Native shared-memory kernel identity is unconfirmed') from error

    def _mount_at(self, path):
        if self._live_shm_kernel_probes and Path(path) == self.shm:
            return self._kernel_shm_mount()
        return super()._mount_at(path)

    def _verify_shm(self):
        if not self._live_shm_kernel_probes:
            return super()._verify_shm()
        value = self._state['shm']
        require(value is not None, 'No shared-memory receipt')
        row = self._kernel_shm_mount()
        require(row is not None and row['source'] == value['source'],
                'Native shared-memory mount identity changed')
        require(value['device'] is None or row['device'] == value['device'],
                'Shared-memory device changed')
        dimensions = row['dimensions']
        require(dimensions.f_blocks * dimensions.f_frsize <= value['size_bytes']
                and 0 < dimensions.f_files <= value['inode_limit'],
                'Shared-memory dimensions exceed policy')
        return row

    def _close_shm(self, *, confirmed_cleanup=None):
        if not self._live_shm_kernel_probes or self._state['shm'] is None:
            return super()._close_shm()
        started = time.monotonic()
        deadline = started+15
        if confirmed_cleanup is not None:
            require(confirmed_cleanup() is True, 'Native same-slot actor/FD cleanup changed')
        # A live receipt requires an existing, FD-verified path even when
        # unmounted. Never turn a missing/unknown path into cleared state.
        mount = self._mount_at(self.shm)
        if mount is not None:
            self._verify_shm()
            before = _shm_fd_identity(self.shm)
            require(before['device'] == mount['device'], 'Native shared-memory identity changed before unmount')
            policy = dict(self._state['shm'])
            attempts, last_error, first_errno, busy_started, busy_deadline = 0, None, None, None, None
            unmounted = False
            try:
                while True:
                    if confirmed_cleanup is not None:
                        require(confirmed_cleanup() is True, 'Native same-slot actor/FD cleanup changed')
                    require(self._state['shm'] == policy, 'Native shared-memory receipt changed before unmount')
                    # No target FD survives this guard or enters the child.
                    self._verify_shm()
                    from .taskfs_identity import mount_snapshot
                    require(not any(row['target'].startswith(str(self.shm)+'/')
                                    for row in mount_snapshot().values()),
                            'Unexpected mount below native shared-memory target')
                    require(_shm_fd_identity(self.shm) == before,
                            'Native shared-memory identity changed immediately before unmount')
                    if confirmed_cleanup is not None:
                        require(confirmed_cleanup() is True, 'Native same-slot actor/FD cleanup changed')
                        until = min(deadline, busy_deadline) if busy_deadline is not None else deadline
                        if time.monotonic() >= until:
                            if last_error is not None:
                                last_error.diagnostics['operation_deadline_expired'] = True
                                raise last_error
                            raise NativeShmUnmountError(None, {'operation_deadline_expired': True})
                    attempts += 1
                    try:
                        if confirmed_cleanup is None:
                            _normal_shm_unmount(self.shm)  # Original one-attempt ABI.
                        else:
                            _normal_shm_unmount(self.shm, deadline=until)
                        unmounted = True
                        break
                    except NativeShmUnmountError as error:
                        last_error = error
                        if first_errno is None:
                            first_errno = error.errno
                        now = time.monotonic()
                        if (error.errno != errno.EBUSY or confirmed_cleanup is None
                                or policy['device'] != before['device']):
                            raise
                        if busy_started is None:
                            busy_started, busy_deadline = now, min(deadline, now+_SHM_BUSY_SECONDS)
                        if attempts >= _SHM_BUSY_ATTEMPTS or now >= busy_deadline:
                            error.diagnostics['busy_retry_exhausted'] = True
                            raise
                        # Only the kernel decides whether a normal unmount is
                        # possible. Ref-count observations never authorize it.
                        require(confirmed_cleanup() is True, 'Native same-slot actor/FD cleanup changed')
                        time.sleep(min(_SHM_BUSY_BACKOFF, busy_deadline-now))
                require(self._mount_at(self.shm) is None, 'Shared-memory unmount is unconfirmed')
            except BaseException as error:
                evidence = error if isinstance(error, NativeShmUnmountError) else last_error
                if evidence is not None:
                    if confirmed_cleanup is not None:
                        evidence.diagnostics.update(attempt_count=attempts,
                            normal_unmount_returned=unmounted,
                            busy_retry_elapsed_ms=max(0, int((time.monotonic()-(busy_started
                                if busy_started is not None else started))*1000)))
                        if first_errno is not None:
                            evidence.diagnostics['first_errno'] = first_errno
                        if unmounted or evidence.errno is not None:
                            evidence.diagnostics['last_errno'] = 0 if unmounted else evidence.errno
                    try:
                        evidence.diagnostics.update(_shm_failure_diagnostics(self.shm, before))
                    except Exception:
                        evidence.diagnostics.update(diagnostic_failed=True, kernel_reference_absence_proven=False)
                    if evidence is not error:
                        raise error from evidence
                raise
        self.shm.rmdir()
        self._state['shm'] = None
        self._write()
        if mount is not None and attempts > 1:
            print('[judge-agent] native shm unmount retry='+json.dumps(dict(
                attempt_count=attempts, first_errno=errno.EBUSY, last_errno=0,
                elapsed_ms=max(0, int((time.monotonic()-started)*1000)),
                normal_unmount_confirmed=True, kernel_reference_absence_proven=False),
                separators=(',', ':')), flush=True)

    def close(self):
        self._live_shm_kernel_probes = False
        return super().close()


def _free_counts(arena):
    value = os.statvfs(arena.mount_root)
    return value.f_bavail, value.f_favail


def _drop_backing_cache(arena):
    # syncfs is limited to this verified inner ext4 filesystem, never the host
    # filesystem. fsync/fadvise below use one already-verified backing inode.
    arena.verify()
    _call('sync', '-f', arena.mount_root)
    before = arena._image()
    descriptor = os.open(arena.image, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        opened = os.fstat(descriptor)
        require((opened.st_dev, opened.st_ino) == (before.st_dev, before.st_ino),
                'Cached taskFS backing identity changed while opened')
        # The image-built trusted child retains the same deadline and syscalls.
        # DONTNEED is a kernel hint, not a guarantee of zero resident memory.
        verify_flush_helper(FLUSH_HELPER)
        result = subprocess.run([str(FLUSH_HELPER), str(descriptor)],
                                pass_fds=(descriptor,), capture_output=True, timeout=15)
        if result.returncode:
            raise TaskFSError('Cached taskFS backing flush failed')
        after = arena._image()
        require((after.st_dev, after.st_ino) == (opened.st_dev, opened.st_ino),
                'Cached taskFS backing identity changed after flush')
    except (OSError, subprocess.TimeoutExpired) as error:
        raise TaskFSError('Cached taskFS backing flush is unconfirmed') from error
    finally:
        os.close(descriptor)
    arena.verify()


def _check_tree(directory, device):
    """Bound reset work; hardlink dirents can exceed the filesystem inode cap."""
    count = 0
    def visit(descriptor):
        nonlocal count
        with os.scandir(descriptor) as entries:
            for entry in entries:
                count += 1
                if count > DEFAULT_INODES:
                    raise _ResetResidual('Cached invocation has too many directory entries to reset')
                info = entry.stat(follow_symlinks=False)
                require(info.st_dev == device, 'Foreign mount in cached invocation')
                if stat.S_ISDIR(info.st_mode):
                    child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                    dir_fd=descriptor)
                    try:
                        opened = os.fstat(child)
                        require((opened.st_dev, opened.st_ino) == (info.st_dev, info.st_ino),
                                'Cached directory identity changed while opened')
                        visit(child)
                    finally:
                        os.close(child)
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        require(os.fstat(descriptor).st_dev == device, 'Cached invocation device changed')
        visit(descriptor)
    except RecursionError as error:
        raise _ResetResidual('Cached invocation is too deep to reset') from error
    finally:
        os.close(descriptor)


@dataclass(eq=False)
class _Slot:
    arena: TaskFilesystem
    baseline: tuple
    uses: int = 0
    poisoned: bool = False


class Invocation:
    def __init__(self, slot):
        self._slot = slot
        arena = slot.arena
        arena.verify()
        self.directory = arena.mount_root / ('invoke-' + uuid4().hex)
        self.directory.mkdir(mode=0o700)
        info = self.directory.lstat()
        self._identity = info.st_dev, info.st_ino
        self.work = self.directory / 'work'
        self.box = self.directory / 'box'
        self.tmp = self.directory / 'tmp'
        self.streams = self.directory / 'streams'
        for path, mode in [(self.work, 0o755), (self.box, 0o777),
                           (self.tmp, 0o1777), (self.streams, 0o700)]:
            path.mkdir(mode=mode)
            path.chmod(mode)
        self.shm = arena.shm
        # No actor exists yet. Executor flips this false immediately before
        # Isolate init and true only after confirmed cleanup plus every FD.
        self.actor_cleanup_confirmed = True

    def mount_shm(self, size_bytes):
        self._slot.arena.mount_shm(size_bytes)

    def _delete(self):
        arena = self._slot.arena
        arena.verify()
        info = self.directory.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o700
                and (info.st_dev, info.st_ino) == self._identity
                and info.st_dev == arena.mount_root.stat().st_dev,
                'Cached invocation root identity changed')
        # Do not cross any mount in the supervisor namespace, even a bind of
        # the same device. Fresh child Isolate mounts live in another namespace.
        prefix = str(self.directory) + '/'
        mounts = [line.split()[4] for line in Path('/proc/self/mountinfo').read_text().splitlines()]
        require(not any(path == str(self.directory) or path.startswith(prefix) for path in mounts),
                'Unexpected mount in cached invocation')
        require(shutil.rmtree.avoids_symlink_attacks, 'Safe descriptor-relative deletion is unavailable')
        _check_tree(self.directory, info.st_dev)
        parent = os.open(arena.mount_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            require(os.fstat(parent).st_dev == info.st_dev, 'Cached parent device changed')
            current = os.stat(self.directory.name, dir_fd=parent, follow_symlinks=False)
            require((current.st_dev, current.st_ino) == self._identity,
                    'Cached invocation changed before deletion')
            shutil.rmtree(self.directory.name, dir_fd=parent)
        finally:
            os.close(parent)


class NativeTaskFSPool:
    def __init__(self, root, *, max_arenas=2, cancelled=None, kernel_probes=False, shm_journal=False):
        require(isinstance(max_arenas, int) and not isinstance(max_arenas, bool)
                and 1 <= max_arenas <= 3, 'Native taskFS pool must be bounded to three')
        self.root = Path(root)
        self.max_arenas = max_arenas
        self.cancelled = cancelled
        self.kernel_probes = kernel_probes
        self.shm_journal = shm_journal
        self._condition = Condition()
        self._slots = []
        self._busy = set()
        self._creating = 0
        self._closed = False
        self.stats = {'created': 0, 'leases': 0, 'reused': 0, 'resets': 0,
                      'discarded': 0, 'fallbacks': 0, 'peak_arenas': 0}

    def _fatal(self, reason, error=None):
        causes = []
        cause = error
        while cause is not None and len(causes) < 6:
            item = {'type': type(cause).__name__, 'errno': getattr(cause, 'errno', None)}
            if isinstance(cause, TaskFSError):
                item['message'] = str(cause)[:240]
            if isinstance(cause, NativeShmUnmountError):
                item['shm_unmount'] = {key: value for key, value in cause.diagnostics.items()
                    if key in _SHM_DIAGNOSTIC_FIELDS and (type(value) is bool
                        or type(value) is int and 0 <= value < 2**64)}
            causes.append(item)
            cause = cause.__cause__
        # main may observe the unhealthy flag before harvesting this future.
        # Keep trusted infrastructure evidence before that ordering can hide it.
        print('[judge-agent] native taskFS pool cause=' + json.dumps(
            {'reason': reason, 'causes': causes}, separators=(',', ':')), flush=True)
        quarantine(reason)
        raise WorkerUnhealthyError(reason) from error

    def _acquire(self):
        while True:
            check_healthy()
            if self.cancelled and self.cancelled():
                raise CancelledError('Native taskFS pool wait was cancelled')
            with self._condition:
                require(not self._closed, 'Native taskFS pool is closed')
                idle = next((s for s in self._slots if s not in self._busy and not s.poisoned), None)
                if idle is not None:
                    self._busy.add(idle)
                    return idle
                if len(self._slots) + self._creating < self.max_arenas:
                    self._creating += 1
                    break
                self._condition.wait(.05)
        arena = None
        try:
            filesystem = (NativeJournalTaskFilesystem if self.shm_journal else
                          NativeKernelShmTaskFilesystem if self.kernel_probes else TaskFilesystem)
            arena = filesystem.create(self.root, extra_reserved_bytes=1024**3)
            if self.shm_journal and self.kernel_probes:
                arena.enable_live_shm_kernel_probes()
            if self.kernel_probes:
                from .taskfs_identity import KernelVerifiedTaskFilesystem
                arena = KernelVerifiedTaskFilesystem(arena)
            arena.verify()
            slot = _Slot(arena, _free_counts(arena))
            with self._condition:
                self._slots.append(slot)
                self._busy.add(slot)
                self.stats['created'] += 1
                self.stats['peak_arenas'] = max(self.stats['peak_arenas'], len(self._slots))
            return slot
        except TaskFSCapacityError:
            raise
        except BaseException as error:
            if arena is None:
                arena = getattr(error, 'arena', None)
            if arena is not None:
                # Keep the ownership lease alive until the unhealthy worker
                # exits; never lose an uncertain arena from the pool ledger.
                with self._condition:
                    self._slots.append(_Slot(arena, (), poisoned=True))
                self._fatal('native_taskfs_pool_setup_unconfirmed', error)
            raise
        finally:
            with self._condition:
                self._creating -= 1
                self._condition.notify_all()

    def _discard(self, slot):
        # Known actors are stopped. Confirm canonical teardown before freeing
        # capacity or replacing this arena; never exceed the configured bound.
        try:
            slot.arena.close()
        except BaseException as error:
            slot.poisoned = True
            self._fatal('native_taskfs_pool_discard_unconfirmed', error)
        with self._condition:
            self._slots.remove(slot)
            self.stats['discarded'] += 1

    def _reset(self, slot, invocation):
        require(invocation.actor_cleanup_confirmed, 'Native actor/FD cleanup is not confirmed')
        slot.arena.verify()
        from .taskfs_identity import KernelVerifiedTaskFilesystem
        wrapped = type(slot.arena) is KernelVerifiedTaskFilesystem
        native = slot.arena._arena if wrapped else slot.arena
        if type(native) is NativeKernelShmTaskFilesystem and native._live_shm_kernel_probes:
            require(self.kernel_probes and not self.shm_journal, 'Native live unmount policy changed')
            arena = slot.arena
            def confirmed_cleanup():
                check_healthy()
                with self._condition:
                    return (invocation.actor_cleanup_confirmed is True and invocation._slot is slot
                        and slot.arena is arena and (not wrapped or arena._arena is native)
                        and self.kernel_probes is True and self.shm_journal is False
                        and native._live_shm_kernel_probes is True
                        and slot in self._busy and slot in self._slots and not slot.poisoned and not self._closed)
            native._close_shm(confirmed_cleanup=confirmed_cleanup)
        else:
            slot.arena._close_shm()  # Canonical/journal/final-close ABI is unchanged.
        try:
            invocation._delete()
        except _ResetResidual:
            self.stats['fallbacks'] += 1
            self._discard(slot)
            return
        except OSError as error:
            if error.errno in {errno.EIO, errno.ESTALE}:
                raise TaskFSError('Cached invocation storage failed') from error
            # A stopped actor may leave permissions/depth/dirent residue. A
            # full canonical close is the safe fallback, never a fake verdict.
            slot.arena.verify()
            self.stats['fallbacks'] += 1
            self._discard(slot)
            return
        _drop_backing_cache(slot.arena)
        if _free_counts(slot.arena) != slot.baseline:
            self.stats['fallbacks'] += 1
            self._discard(slot)
            return
        with self._condition:
            self.stats['resets'] += 1

    @contextmanager
    def lease(self):
        slot = self._acquire()
        invocation = None
        try:
            invocation = Invocation(slot)
            with self._condition:
                self.stats['leases'] += 1
                self.stats['reused'] += int(slot.uses > 0)
                slot.uses += 1
            yield invocation
        finally:
            try:
                check_healthy()
                if invocation is None or not invocation.actor_cleanup_confirmed:
                    raise TaskFSIdentityError('Native actor/FD cleanup is not confirmed')
                self._reset(slot, invocation)
            except BaseException as error:
                slot.poisoned = True
                self._fatal('native_taskfs_pool_reset_unconfirmed', error)
            finally:
                with self._condition:
                    self._busy.discard(slot)
                    self._condition.notify_all()

    def close(self):
        with self._condition:
            self._closed = True
            if self._busy or self._creating:
                self._fatal('native_taskfs_pool_closed_while_active')
            slots = list(self._slots)
        error = None
        for slot in slots:
            if slot.poisoned:
                error = error or WorkerUnhealthyError('native_taskfs_pool_has_preserved_unsafe_arena')
                continue
            try:
                self._discard(slot)
            except BaseException as failure:
                error = error or failure
        if error is not None:
            self._fatal('native_taskfs_pool_close_unconfirmed', error)

    def __enter__(self):
        return self

    def __exit__(self, kind, value, traceback):
        self.close()
