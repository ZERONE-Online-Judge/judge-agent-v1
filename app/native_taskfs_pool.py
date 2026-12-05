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
import sys
from threading import Condition
from uuid import uuid4

from .memory_pool import WorkerUnhealthyError, check_healthy, quarantine
from .taskfs import (TaskFilesystem, TaskFSError, TaskFSIdentityError,
                     TaskFSCapacityError, DEFAULT_INODES, _call, require)


class _ResetResidual(RuntimeError):
    """Known stopped actor, but resetting its filesystem was not sufficient."""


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
        # A short trusted child provides a deadline around filesystem flush.
        # DONTNEED is a kernel hint, not a guarantee of zero resident memory.
        code = ('import os,sys;f=int(sys.argv[1]);os.fsync(f);'
                'os.posix_fadvise(f,0,0,os.POSIX_FADV_DONTNEED)')
        result = subprocess.run([sys.executable, '-I', '-B', '-c', code, str(descriptor)],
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
    def __init__(self, root, *, max_arenas=2, cancelled=None):
        require(isinstance(max_arenas, int) and not isinstance(max_arenas, bool)
                and 1 <= max_arenas <= 2, 'Native taskFS pool must be bounded to two')
        self.root = Path(root)
        self.max_arenas = max_arenas
        self.cancelled = cancelled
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
            arena = TaskFilesystem.create(self.root, extra_reserved_bytes=1024**3)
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
        # capacity or replacing this arena; there can never be a third image.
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
        slot.arena._close_shm()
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
