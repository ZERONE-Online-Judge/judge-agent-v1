"""Trusted finite disk workspaces; never format an existing block device.

This module is canonical for Native and Editor taskFS helpers. Its caller must
stop/confirm all actors and external volume references before close/recovery.
The private state/backing image are never mounted into an untrusted actor.
"""
import json
import hashlib
import struct
import fcntl
import errno
from contextlib import contextmanager
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import time
from uuid import UUID, uuid4
from threading import RLock

from .workspace_registry import WorkspaceRegistry

DEFAULT_BYTES = 4 * 1024**3
DEFAULT_INODES = 65536
RECOVERY_RESERVE_BYTES = 2 * 1024**3
TRUSTED_EXTRA_BYTES = {1024**3, 3*1024**3, 4*1024**3}
MIN_BYTES = 64 * 1024**2
LOOP_COLUMNS = 'NAME,BACK-FILE,BACK-INO,BACK-MAJ:MIN,MAJ:MIN'
TOKEN = re.compile(r'[a-f0-9]{32}')
LOOP = re.compile(r'/dev/loop[0-9]+')
STAGES = {'intent', 'file-created', 'allocated', 'formatted', 'attached', 'mounted'}


class TaskFSError(RuntimeError):
    pass


class TaskFSIdentityError(TaskFSError):
    pass


class TaskFSUUIDMismatch(TaskFSIdentityError):
    pass


class TaskFSCleanupError(TaskFSError):
    pass


class TaskFSCapacityError(TaskFSError):
    pass


class TaskFSCommandError(TaskFSError):
    def __init__(self, tool, returncode):
        self.tool = tool
        self.returncode = returncode
        super().__init__('TaskFS command failed: ' + tool + ' exit=' + str(returncode))


def trusted_error_chain(error):
    """Bounded infrastructure diagnostics; never echo arbitrary OS messages."""
    result = []
    while error is not None and len(result) < 6:
        item = {'type': type(error).__name__, 'errno': getattr(error, 'errno', None)}
        if isinstance(error, TaskFSError):
            item['message'] = str(error)[:240]
        if isinstance(error, TaskFSCommandError):
            item.update(tool=error.tool, returncode=error.returncode)
        result.append(item)
        error = error.__cause__
    return result


def require(value, message):
    if not value:
        raise TaskFSIdentityError(message)


def _sync(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _tool(name):
    path = shutil.which(name, path='/usr/sbin:/sbin:/usr/bin:/bin')
    if path is None:
        raise TaskFSError('Required trusted taskFS tool is unavailable: ' + name)
    info = Path(path).stat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
            'Unsafe taskFS tool')
    # Preserve argv[0]: mkfs.ext4 is a trusted symlink to mke2fs, whose default
    # filesystem type otherwise changes when invoked by its resolved basename.
    return path


def _call(name, *arguments, timeout=15, missing=False):
    try:
        value = subprocess.run([_tool(name), *map(str, arguments)], capture_output=True,
                               text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as error:
        raise TaskFSError('TaskFS command timed out: ' + name) from error
    if missing and value.returncode == 1 and not value.stdout.strip() and not value.stderr.strip():
        return None
    if value.returncode:
        raise TaskFSCommandError(name, value.returncode)
    return value.stdout.strip()


def _private_namespace():
    require(os.geteuid() == 0, 'TaskFS needs its trusted privileged supervisor')
    own = os.readlink('/proc/self/ns/mnt')
    rows = [line.split() for line in Path('/proc/self/mountinfo').read_text().splitlines()
            if line.split()[4] == '/']
    require(len(rows) == 1, 'Ambiguous taskFS root mount')
    options = rows[0][6:rows[0].index('-')]
    require(not any(value.startswith(('shared:', 'master:')) for value in options),
            'TaskFS requires a private supervisor mount namespace')
    return own


def verify_mapping(mapping, image, image_dev, image_ino, device):
    require(isinstance(mapping, dict) and isinstance(device, str) and LOOP.fullmatch(device)
            and mapping.get('name') == device, 'Unexpected loop device')
    require(int(mapping.get('back-ino', -1)) == image_ino, 'Loop backing inode changed')
    require(mapping.get('back-maj:min') == f'{os.major(image_dev)}:{os.minor(image_dev)}',
            'Loop backing filesystem changed')
    path = mapping.get('back-file')
    # The kernel can print a backing path relative to its old mount root after
    # that namespace exits. Device+inode remain primary; aliases may retain
    # only this issued task directory and the fixed backing basename.
    alias = False
    if isinstance(path, str) and path.startswith('/') and not path.startswith('//'):
        parsed = PurePosixPath(path)
        expected = Path(image)
        alias = (parsed.as_posix() == path and '..' not in parsed.parts
                 and all(ord(char) >= 32 and ord(char) != 127 for char in path)
                 and re.fullmatch(r'task-[a-f0-9]{32}', expected.parent.name) is not None
                 and expected.name == 'backing.ext4'
                 and parsed.parts[-2:] == (expected.parent.name, expected.name))
    require(path == str(image) or alias, 'Loop backing path changed')


@contextmanager
def _allocation_gate(registry):
    with registry._open_lock('allocation.lock') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _extra_reservations(root):
    total = 0
    for folder in Path(root).iterdir():
        if re.fullmatch(r'task-[a-f0-9]{32}', folder.name):
            arena = TaskFilesystem.from_state(root, folder.name.removeprefix('task-'))
            total += arena._state['extra_reserved_bytes']
    return total


def _validated_state(value, token):
    required = {'version', 'token', 'size_bytes', 'inode_limit', 'extra_reserved_bytes', 'filesystem_uuid',
                'image_identity', 'loop_device', 'loop_rdev', 'namespace', 'shm', 'stage'}
    require(isinstance(value, dict) and set(value) == required and value['version'] == 1
            and value['token'] == token and value['stage'] in STAGES,
            'Invalid taskFS state')
    require(isinstance(value['size_bytes'], int) and MIN_BYTES <= value['size_bytes'] <= DEFAULT_BYTES
            and value['size_bytes'] % 4096 == 0 and isinstance(value['inode_limit'], int)
            and 64 <= value['inode_limit'] <= DEFAULT_INODES, 'Invalid taskFS stored limits')
    require(str(UUID(value['filesystem_uuid'])) == value['filesystem_uuid'], 'Invalid taskFS UUID')
    require(value['extra_reserved_bytes'] in TRUSTED_EXTRA_BYTES, 'Invalid trusted-spool reservation')
    identity = value['image_identity']
    require(identity is None or (isinstance(identity, list) and len(identity) == 2
            and all(isinstance(n, int) and n >= 0 for n in identity)), 'Invalid backing identity')
    require(value['loop_device'] is None or (isinstance(value['loop_device'], str)
            and LOOP.fullmatch(value['loop_device'])), 'Invalid stored loop device')
    require((value['loop_device'] is None and value['loop_rdev'] is None)
            or (value['loop_device'] is not None and isinstance(value['loop_rdev'], int)
                and not isinstance(value['loop_rdev'], bool) and value['loop_rdev'] > 0),
            'Invalid loop device identity')
    ram = value['shm']
    require(ram is None or (isinstance(ram, dict)
            and set(ram) == {'size_bytes', 'inode_limit', 'source', 'device'}
            and isinstance(ram['size_bytes'], int) and ram['size_bytes'] > 0
            and ram['inode_limit'] == DEFAULT_INODES
            and ram['source'] == 'zoj-taskfs-' + token + '-shm'
            and (ram['device'] is None or isinstance(ram['device'], int))),
            'Invalid taskFS shared-memory receipt')
    return value


class TaskFilesystem:
    def __init__(self, root, token):
        require(isinstance(token, str) and TOKEN.fullmatch(token), 'Invalid taskFS token')
        self.registry = WorkspaceRegistry(root)
        self.folder = self.registry.root / ('task-' + token)
        self.token = token
        self.image = self.folder / 'backing.ext4'
        self.mount_root = self.folder / 'view'
        self.work = self.mount_root / 'work'
        self.box = self.mount_root / 'box'
        self.tmp = self.mount_root / 'tmp'
        self.streams = self.mount_root / 'streams'
        self.shm = self.folder / 'shm'
        self.state_path = self.folder / 'state.json'
        self._state = None
        self._lease = None

    def _folder(self):
        info = self.folder.lstat()
        require(stat.S_ISDIR(info.st_mode) and not self.folder.is_symlink()
                and info.st_uid == os.geteuid() and not info.st_mode & 0o077,
                "Unsafe taskFS control directory")

    @property
    def device(self):
        return self._state.get('loop_device') if self._state else None

    @property
    def filesystem_uuid(self):
        return self._state.get('filesystem_uuid') if self._state else None

    def _write(self):
        temporary = self.folder / ('.state-' + uuid4().hex + '.tmp')
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, 'w') as stream:
            json.dump(self._state, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.state_path)
        _sync(self.folder)

    @classmethod
    def create(cls, root, *, extra_reserved_bytes, token=None, size_bytes=DEFAULT_BYTES, inode_limit=DEFAULT_INODES):
        require(isinstance(size_bytes, int) and not isinstance(size_bytes, bool)
                and MIN_BYTES <= size_bytes <= DEFAULT_BYTES and size_bytes % 4096 == 0,
                'Invalid finite taskFS byte limit')
        require(isinstance(inode_limit, int) and not isinstance(inode_limit, bool)
                and 64 <= inode_limit <= DEFAULT_INODES, 'Invalid finite taskFS inode limit')
        require(isinstance(extra_reserved_bytes, int) and not isinstance(extra_reserved_bytes, bool)
                and extra_reserved_bytes in TRUSTED_EXTRA_BYTES, 'Invalid trusted taskFS reservation')
        namespace = _private_namespace()
        result = cls(root, token or uuid4().hex)
        result._lease = result.registry.lease(result.folder, 'native')
        result._lease.__enter__()
        try:
            with _allocation_gate(result.registry):
                result.folder.mkdir(mode=0o700)
                result.mount_root.mkdir(mode=0o700)
                result._state = {'version': 1, 'token': result.token, 'size_bytes': size_bytes,
                    'inode_limit': inode_limit, 'extra_reserved_bytes': extra_reserved_bytes, 'filesystem_uuid': str(uuid4()),
                    'image_identity': None, 'loop_device': None, 'loop_rdev': None,
                    'namespace': namespace, 'shm': None, 'stage': 'intent'}
                result._write()
                _sync(result.registry.root)
                _sync(result.registry.directory)
                descriptor = os.open(result.image, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                try:
                    info = os.fstat(descriptor)
                    result._state.update(image_identity=[info.st_dev, info.st_ino], stage='file-created')
                    result._write()
                    available = os.fstatvfs(descriptor)
                    required = size_bytes + RECOVERY_RESERVE_BYTES + _extra_reservations(result.registry.root)
                    if available.f_bavail * available.f_frsize < required:
                        raise TaskFSCapacityError('TaskFS recovery and trusted-spool headroom is unavailable')
                    os.posix_fallocate(descriptor, 0, size_bytes)
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            info = result._image()
            require(info.st_size == size_bytes and info.st_blocks * 512 >= size_bytes,
                    'TaskFS backing image is not physically reserved')
            result._state['stage'] = 'allocated';result._write()
            _call('mkfs.ext4', '-q', '-F', '-b', '4096', '-m', '0', '-N', inode_limit,
                  '-E', 'nodiscard,lazy_itable_init=0,lazy_journal_init=0',
                  '-U', result.filesystem_uuid, result.image, timeout=120)
            require(result._image().st_blocks * 512 >= size_bytes,
                    'Formatting removed the taskFS physical reservation')
            require(_call('blkid', '-s', 'UUID', '-o', 'value', result.image) == result.filesystem_uuid,
                    'New taskFS filesystem UUID changed')
            result._state['stage'] = 'formatted';result._write()
            # losetup --find is not a transaction by itself. All taskFS
            # allocators in this pool serialize selection through the synced
            # attached receipt and device/inode verification.
            with _allocation_gate(result.registry):
                device = _call('losetup', '--find', '--show', '--nooverlap', result.image)
                require(LOOP.fullmatch(device), 'Unexpected taskFS loop allocation')
                block = Path(device).stat()
                require(stat.S_ISBLK(block.st_mode) and os.major(block.st_rdev) == 7, 'Not a loop block device')
                result._state.update(loop_device=device, loop_rdev=block.st_rdev, stage='attached')
                result._write();result._loop()
            _call('mount', '-t', 'ext4', '-o', 'rw,nodev,nosuid', device, result.mount_root)
            result._state['stage'] = 'mounted';result._write()
            result.verify()
            for directory, mode in [(result.work, 0o755), (result.box, 0o777),
                                    (result.tmp, 0o1777), (result.streams, 0o700)]:
                directory.mkdir(mode=mode)
                directory.chmod(mode)
            return result
        except BaseException as failure:
            # Any uncertain detach/identity is preserved under its durable
            # marker. Caller must quarantine before releasing worker capacity.
            try:
                result.close()
            except Exception as error:
                result._release_lease()
                raise TaskFSCleanupError('TaskFS setup cleanup is unconfirmed') from error
            if isinstance(failure, OSError):
                # Outside writers do not share the physical allocator's gate.
                # A lost space race remains retryable after verified cleanup.
                if failure.errno in {errno.ENOSPC, errno.EDQUOT}:
                    raise TaskFSCapacityError('TaskFS setup capacity is unavailable') from failure
                raise TaskFSError('TaskFS setup encountered an operating-system failure') from failure
            raise

    @classmethod
    def from_state(cls, root, token):
        result = cls(root, token)
        result._folder()
        value = json.loads(result._read_state().decode('utf-8'))
        if isinstance(value, dict) and value.get('version') == 2:
            return NativeJournalTaskFilesystem._restore(result, value)
        _validated_state(value, token)
        result._state = value
        return result

    def _read_state(self):
        """Read one linked generation; discard bounded unlinked snapshots."""
        directory = os.open(self.folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                            | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            folder = os.fstat(directory)

            def folder_identity(info):
                require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
                        and not info.st_mode & 0o077, 'Unsafe taskFS control directory')
                return info.st_dev, info.st_ino, info.st_uid, info.st_mode

            pinned_folder = folder_identity(folder)

            def check_folder():
                require(folder_identity(os.fstat(directory)) == pinned_folder
                        and folder_identity(self.folder.lstat()) == pinned_folder,
                        'TaskFS control directory changed while reading state')

            def state_identity(info):
                # Unlinked metadata is evidence for a discarded generation only.
                # No bytes from it can reach the schema reader or allocator.
                require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                        and info.st_nlink in {0, 1} and stat.S_IMODE(info.st_mode) == 0o600
                        and 0 <= info.st_size <= 4096, 'Unsafe taskFS state')
                return info.st_dev, info.st_ino

            def contents_identity(info):
                return info.st_dev, info.st_ino, info.st_uid, info.st_mode, info.st_size, info.st_mtime_ns

            publication_deadline = None
            yield_publication = False

            def discard_unlinked():
                nonlocal publication_deadline, yield_publication
                if publication_deadline is None:
                    publication_deadline = time.monotonic() + 0.1
                check_folder()
                yield_publication = True

            for _ in range(8):
                if yield_publication:
                    # The preceding state FD has already closed in finally.
                    # This bounds retry admission, not filesystem syscall time.
                    require(time.monotonic() < publication_deadline,
                            'TaskFS publication retry budget expired')
                    time.sleep(0)
                    require(time.monotonic() < publication_deadline,
                            'TaskFS publication retry budget expired')
                    yield_publication = False
                listed = before = after = current = None
                raw = None
                check_folder()
                listed = os.stat('state.json', dir_fd=directory, follow_symlinks=False)
                listed_identity = state_identity(listed)
                if listed.st_nlink == 0:
                    discard_unlinked()
                    continue
                descriptor = os.open('state.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                                     dir_fd=directory)
                try:
                    before = os.fstat(descriptor)
                    identity = state_identity(before)
                    if before.st_nlink == 0:
                        discard_unlinked()
                        continue
                    if identity != listed_identity:
                        check_folder()
                        continue
                    require(contents_identity(listed) == contents_identity(before),
                            'TaskFS state changed before reading')
                    raw = os.pread(descriptor, 4097, 0)
                    after = os.fstat(descriptor)
                    require(state_identity(after) == identity,
                            'TaskFS state descriptor identity changed')
                    if after.st_nlink == 0:
                        raw = None
                        discard_unlinked()
                        continue
                    require(contents_identity(before) == contents_identity(after),
                            'TaskFS state changed while reading')
                    current = os.stat('state.json', dir_fd=directory, follow_symlinks=False)
                    current_identity = state_identity(current)
                    if current.st_nlink == 0:
                        raw = None
                        discard_unlinked()
                        continue
                    check_folder()
                    if current_identity != identity:
                        # _write publishes by replace. Never adopt an old inode,
                        # retry a missing/unsafe path, or accept in-place writes.
                        require(after.st_nlink <= before.st_nlink <= listed.st_nlink
                                and (listed.st_ctime_ns == before.st_ctime_ns
                                     or (listed.st_nlink, before.st_nlink) == (1, 0))
                                and (before.st_ctime_ns == after.st_ctime_ns
                                     or (before.st_nlink, after.st_nlink) == (1, 0)),
                                'TaskFS discarded state changed unexpectedly')
                        continue
                    require(listed.st_nlink == before.st_nlink == after.st_nlink == current.st_nlink == 1
                            and contents_identity(after) == contents_identity(current)
                            and listed.st_ctime_ns == before.st_ctime_ns == after.st_ctime_ns == current.st_ctime_ns
                            and len(raw) == before.st_size,
                            'TaskFS state changed while reading')
                    return raw
                finally:
                    os.close(descriptor)
            raise TaskFSIdentityError('TaskFS state replacement did not stabilize')
        finally:
            os.close(directory)

    def _adopt_empty_creation_receipt(self):
        # The issued marker and durable intent precede O_EXCL. No formatter or
        # loop attach is permitted until the backing inode receipt is synced.
        # Only the precise zero-byte crash window can be reclaimed this way.
        require(self._state['stage'] == 'intent' and self._state['image_identity'] is None,
                'Missing backing receipt outside the empty creation window')
        issued = False
        for marker in self.registry.directory.glob('*.json'):
            if self.registry._record(marker) == self.folder:
                issued = True
                break
        require(issued, 'No trusted issued taskFS nonce receipt')
        descriptor = os.open(self.image, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(descriptor)
            require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
                    and info.st_mode & 0o777 == 0o600 and info.st_size == 0 and info.st_blocks == 0,
                    'Unverifiable partially created taskFS image')
            require(not self._associated(), 'An unreceipted image already has a loop association')
            current = self.image.lstat()
            require((current.st_dev, current.st_ino) == (info.st_dev, info.st_ino),
                    'Empty backing image changed while opened')
            self._state.update(image_identity=[info.st_dev, info.st_ino], stage='file-created')
            self._write()
            _sync(self.registry.root);_sync(self.registry.directory)
        finally:
            os.close(descriptor)

    def _image(self):
        info = self.image.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
                and info.st_mode & 0o777 == 0o600, 'TaskFS backing image ownership changed')
        require(self._state['image_identity'] == [info.st_dev, info.st_ino], 'TaskFS backing image identity changed')
        return info

    def _associated(self, *, timeout=15):
        value = _call('losetup', '--list', '--json', '--associated', self.image,
                      '--output', LOOP_COLUMNS, timeout=timeout)
        rows = json.loads(value).get('loopdevices')
        require(isinstance(rows, list) and len(rows) <= 1, 'Ambiguous taskFS loop associations')
        return rows

    def _loop(self):
        info = self._image()
        rows = self._associated()
        require(len(rows) == 1, 'TaskFS loop association is absent')
        return self._verify_loop_mapping(rows[0], info)

    def _verify_loop_mapping(self, mapping, info, device=None, *, timeout=15):
        device = device or mapping.get('name')
        require(isinstance(device, str) and LOOP.fullmatch(device), 'Invalid associated loop')
        verify_mapping(mapping, self.image, info.st_dev, info.st_ino, device)
        block = Path(device).stat()
        require(stat.S_ISBLK(block.st_mode) and os.major(block.st_rdev) == 7, 'Associated device is not a loop')
        if self.device is not None:
            require(self.device == device and self._state['loop_rdev'] == block.st_rdev,
                    'Active taskFS loop identity changed')
        actual_uuid = _call('blkid', '-p', '-s', 'UUID', '-o', 'value', device,
                            timeout=timeout)
        if actual_uuid != self.filesystem_uuid:
            raise TaskFSUUIDMismatch('Active taskFS filesystem UUID changed')
        return device, block.st_rdev

    def _wait_for_detach(self, device, *, timeout=5):
        # LOOP_CLR_FD may return success before the kernel's lazy destruction
        # drops the association. Never unlink the backing file until absence
        # is observed; a persistent or changed association remains an error.
        deadline = time.monotonic() + timeout
        def remaining():
            value = deadline - time.monotonic()
            require(value > 0, 'TaskFS loop detach remains unconfirmed')
            return value
        while True:
            info = self._image()
            rows = self._associated(timeout=remaining())
            if not rows:
                return
            require(len(rows) == 1, 'TaskFS association changed after detach')
            try:
                self._verify_loop_mapping(rows[0], info, device, timeout=remaining())
            except (TaskFSCommandError, TaskFSUUIDMismatch) as error:
                # The old row can vanish between losetup and blkid. Only the
                # expected unconfigured-device result or a new UUID on that
                # released number permits one fresh check of our exact image
                # and its association's absence. Never touch the reused loop.
                if isinstance(error, TaskFSCommandError) and (
                        error.tool != 'blkid' or error.returncode != 2):
                    raise
                self._image()
                if self._associated(timeout=remaining()):
                    raise
                self._image()
                return
            time.sleep(min(0.05, remaining()))

    def _mount_at(self, path):
        raw = _call('findmnt', '--json', '--mountpoint', path,
                    '--output', 'TARGET,SOURCE,FSTYPE,UUID,MAJ:MIN,OPTIONS', missing=True)
        if raw is None:
            return None
        rows = json.loads(raw).get('filesystems')
        require(isinstance(rows, list) and len(rows) == 1, 'Ambiguous taskFS mount')
        row = rows[0]
        require(row.get('target') == str(path), 'TaskFS mount target changed')
        return row

    def _mount(self):
        return self._mount_at(self.mount_root)

    def mount_shm(self, size_bytes):
        require(self._state['shm'] is None and isinstance(size_bytes, int) and size_bytes > 0,
                'Invalid Native shared-memory mount request')
        self._state['shm'] = {'size_bytes': size_bytes, 'inode_limit': DEFAULT_INODES,
            'source': 'zoj-taskfs-' + self.token + '-shm', 'device': None}
        self._write()
        self.shm.mkdir(mode=0o700);_sync(self.folder)
        _call('mount', '-t', 'tmpfs', '-o',
              f'rw,nodev,nosuid,size={size_bytes},nr_inodes={DEFAULT_INODES},mode=1777',
              self._state['shm']['source'], self.shm)
        self._state['shm']['device'] = self.shm.stat().st_dev
        self._write();self._verify_shm()

    def _verify_shm(self):
        value = self._state['shm']
        require(value is not None, 'No shared-memory receipt')
        mount = self._mount_at(self.shm)
        require(mount is not None and mount.get('source') == value['source']
                and mount.get('fstype') == 'tmpfs', 'Native shared-memory mount identity changed')
        require({'rw', 'nodev', 'nosuid'} <= set(mount.get('options', '').split(',')),
                'Unsafe shared-memory mount flags')
        if value['device'] is not None:
            require(self.shm.stat().st_dev == value['device'], 'Shared-memory device changed')
        dimensions = os.statvfs(self.shm)
        require(dimensions.f_blocks * dimensions.f_frsize <= value['size_bytes']
                and 0 < dimensions.f_files <= value['inode_limit'], 'Shared-memory dimensions exceed policy')
        return mount

    def _close_shm(self):
        value = self._state['shm']
        if value is None:
            require(not self.shm.exists(), 'Unknown shared-memory path')
            return
        mount = self._mount_at(self.shm) if self.shm.exists() else None
        if mount is not None:
            self._verify_shm()
            _call('umount', self.shm)
            require(self._mount_at(self.shm) is None, 'Shared-memory unmount is unconfirmed')
        if self.shm.exists():self.shm.rmdir()
        self._state['shm'] = None;self._write()

    def verify(self):
        device, rdev = self._loop()
        row = self._mount()
        require(row is not None and row.get('source') == device and row.get('fstype') == 'ext4'
                and row.get('uuid') == self.filesystem_uuid
                and row.get('maj:min') == f'{os.major(rdev)}:{os.minor(rdev)}', 'TaskFS mount identity changed')
        require({'rw', 'nodev', 'nosuid'} <= set(row.get('options', '').split(',')), 'Unsafe taskFS mount options')
        require(self.mount_root.stat().st_dev == rdev, 'TaskFS mount device changed')
        dimensions = os.statvfs(self.mount_root)
        require(dimensions.f_blocks * dimensions.f_frsize <= self._state['size_bytes']
                and 0 < dimensions.f_files <= self._state['inode_limit'], 'TaskFS dimensions exceed policy')
        if self._state["shm"] is not None:self._verify_shm()
        return self.status(verified=True)

    def status(self, *, verified=False):
        if not verified:
            return self.verify()
        return {**self._state, 'folder': str(self.folder), 'mount_root': str(self.mount_root),
                'work': str(self.work), 'box': str(self.box), 'tmp': str(self.tmp), 'streams': str(self.streams),
                'shm_path': str(self.shm) if self._state['shm'] is not None else None}

    def _release_lease(self):
        if self._lease is not None:
            lease, self._lease = self._lease, None
            lease.__exit__(None, None, None)

    def _control_file(self, name):
        return name == 'state.json' or re.fullmatch(r'\.state-[a-f0-9]{32}\.tmp', name)

    def _prepare_control_cleanup(self):
        pass

    def _check_control_file(self, path, info):
        pass

    def close(self):
        try:
            if not self.folder.exists() and not self.folder.is_symlink():
                self._release_lease();return
            self._folder()
            require(self._state is not None, 'Unknown taskFS cleanup state')
            names = {path.name for path in self.folder.iterdir()}
            require(all(name in {'backing.ext4', 'view', 'shm'}
                        or self._control_file(name) for name in names),
                    'Unknown files in taskFS control directory')
            self._close_shm()
            rows = []
            if self.image.exists() or self.image.is_symlink():
                if self._state['image_identity'] is None:
                    self._adopt_empty_creation_receipt()
                info = self._image();rows = self._associated()
                for mapping in rows:
                    self._verify_loop_mapping(mapping, info)
            mount = self._mount() if self.mount_root.exists() else None
            if mount is not None:
                require(len(rows) == 1 and mount.get('source') == rows[0]['name']
                        and mount.get('uuid') == self.filesystem_uuid and mount.get('fstype') == 'ext4',
                        'Refuse to unmount a changed taskFS path')
                _call('umount', self.mount_root)
                require(self._mount() is None, 'TaskFS mount is still present')
            for mapping in rows:
                # Re-read exact inode/device association immediately before the
                # destructive operation; never detach a reused loop number.
                info = self._image();current = self._associated()
                require(len(current) == 1, 'TaskFS association changed before detach')
                self._verify_loop_mapping(current[0], info, mapping['name'])
                _call('losetup', '--detach', mapping['name'])
                self._wait_for_detach(mapping['name'])
            self._prepare_control_cleanup()
            # Allocators read reservation metadata under this same gate. Keep
            # the final unlink/rmdir transaction invisible until it is done.
            # Never hold it while releasing the registry/path ownership lease.
            with _allocation_gate(self.registry):
                if self.image.exists():
                    self._image();self.image.unlink()
                if self.mount_root.exists():
                    self.mount_root.rmdir()
                for path in list(self.folder.iterdir()):
                    require(self._control_file(path.name),
                            'Unknown taskFS cleanup file')
                    info = path.lstat()
                    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                            and info.st_nlink == 1 and not info.st_mode & 0o077, 'Unsafe taskFS metadata file')
                    self._check_control_file(path, info)
                    path.unlink()
                self.folder.rmdir();_sync(self.registry.root)
            self._release_lease()
        except Exception as error:
            self._release_lease()
            raise TaskFSCleanupError('Exact taskFS cleanup could not be confirmed') from error


class NativeJournalTaskFilesystem(TaskFilesystem):
    """Opt-in native-pool storage; Editor/fresh arenas keep the v1 writer.

    The fixed journal is never exposed to an actor. Both slots must validate;
    a torn slot must not silently revive an older closed receipt. Restored
    objects are recovery-only and still require the module's caller contract:
    stop/confirm actors, namespaces and external references before cleanup.
    """
    JOURNAL = 'native-shm.journal'
    UNCERTAIN = 'native-shm.uncertain'
    SLOT_BYTES = 4096
    BACKEND = 'native-shm-journal-v1'
    MAX_SEQUENCE = 2**63 - 1

    def __init__(self, root, token):
        super().__init__(root, token)
        self._journal_envelope = None
        self._journal_fd = None
        self._journal_uncertain = False
        self._journal_uncertain_fds = set()
        self._journal_mutex = RLock()
        self._journal_sequence = self._journal_generation = 0
        self._journal_phase = 'C'
        self._recovery_only = False
        self._journal_closed = False
        self._journal_folder_identity = None
        self._recovery_namespace = None
        self._live_shm_kernel_probes = False

    @property
    def live_shm_kernel_probes(self):
        return self._live_shm_kernel_probes

    def enable_live_shm_kernel_probes(self):
        require(not self._recovery_only and self._journal_envelope is not None
                and self._journal_phase == 'C', 'Kernel shm probes require a live idle native journal')
        self._confirmed_journal()
        require(self._mount_at(self.shm) is None, 'Unknown mount before enabling native shm probes')
        self._bare_shm()
        self._live_shm_kernel_probes = True

    def _kernel_shm_mount(self):
        from .taskfs_identity import mount_snapshot, mount_at, require_writable_root, KernelProbeError
        self._live_journal()
        try:
            row = mount_at(self.shm, mount_snapshot(), strict_absence=True)
            if row is not None:
                require_writable_root(row)
                require(row['fstype'] == 'tmpfs', 'Native shm kernel mount is not tmpfs')
            return row
        except (KernelProbeError,OSError,ValueError,KeyError) as error:
            raise TaskFSIdentityError('Native shared-memory kernel identity is unconfirmed') from error

    def _mount_at(self, path):
        if self._live_shm_kernel_probes and not self._recovery_only and Path(path) == self.shm:
            return self._kernel_shm_mount()
        return super()._mount_at(path)

    def _verify_shm(self):
        if not self._live_shm_kernel_probes or self._recovery_only:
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
                and 0 < dimensions.f_files <= value['inode_limit'], 'Shared-memory dimensions exceed policy')
        return row

    @classmethod
    def create(cls, root, **kwargs):
        result = super().create(root, **kwargs)
        try:
            result._activate_journal()
            return result
        except BaseException as error:
            result._poison()
            failure = TaskFSCleanupError('Native journal activation is unconfirmed')
            failure.arena = result
            raise failure from error

    def _poison(self):
        self._journal_uncertain = True
        # Best-effort durable failure evidence, never a substitute for the
        # owner latch or a reason to claim cleanup after an I/O failure.
        expected = self._journal_folder_identity
        if expected is None:
            return
        directory = descriptor = None
        try:
            directory = os.open(self.folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            info = os.fstat(directory)
            if not (stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
                    and stat.S_IMODE(info.st_mode) == 0o700 and [info.st_dev,info.st_ino] == expected):
                return  # Never leave evidence in a replaced/foreign directory.
            descriptor = os.open(self.UNCERTAIN,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600, dir_fd=directory)
            os.write(descriptor, b'native-journal-unconfirmed\n')
            os.fsync(descriptor)
            os.fsync(directory)
        except BaseException:
            pass
        finally:
            for owned in (descriptor,directory):
                if owned is not None:
                    try: os.close(owned)
                    except BaseException: self._journal_uncertain_fds.add(owned)

    def _live_journal(self):
        require(not self._journal_uncertain
                and not os.path.lexists(self.folder/self.UNCERTAIN),
                'Native journal requires quarantine recovery')
        if not self._recovery_only and self._journal_envelope is not None:
            if not (os.readlink('/proc/self/ns/mnt') == self._state['namespace']
                    == os.readlink('/proc/thread-self/ns/mnt')):
                self._poison()
                raise TaskFSIdentityError('Native journal namespace changed')
        elif self._recovery_namespace is not None:
            if not (os.readlink('/proc/self/ns/mnt') == self._recovery_namespace
                    == os.readlink('/proc/thread-self/ns/mnt')):
                self._poison()
                raise TaskFSIdentityError('Native journal recovery namespace changed')

    def _close_owned_fd(self, descriptor):
        try:
            os.close(descriptor)
        except BaseException:
            self._journal_uncertain_fds.add(descriptor)
            self._poison()
            raise

    def _metadata_identity(self, descriptor):
        info = os.fstat(descriptor)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600
                and [info.st_dev, info.st_ino] == self._journal_envelope['journal_identity']
                and info.st_size == 2*self.SLOT_BYTES,
                'Native journal descriptor identity changed')
        listed = (self.folder/self.JOURNAL).lstat()
        require((listed.st_dev, listed.st_ino) == (info.st_dev, info.st_ino)
                and stat.S_ISREG(listed.st_mode), 'Native journal path changed')
        folder = self.folder.lstat()
        require([folder.st_dev, folder.st_ino] == self._journal_envelope['folder_identity'],
                'Native journal folder changed')
        self._folder()
        header = os.open(self.state_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            before = os.fstat(header)
            require(stat.S_ISREG(before.st_mode) and before.st_uid == os.geteuid()
                    and before.st_nlink == 1 and stat.S_IMODE(before.st_mode) == 0o600
                    and before.st_size <= 4096, 'Native journal envelope is not private')
            raw = os.pread(header, 4097, 0)
            after = os.fstat(header)
            listed = self.state_path.lstat()
            require((before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns)
                    == (after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns)
                    and (listed.st_dev,listed.st_ino) == (before.st_dev,before.st_ino)
                    and len(raw) <= 4096 and json.loads(raw) == self._journal_envelope,
                    'Native journal envelope changed')
        finally:
            self._close_owned_fd(header)

    @contextmanager
    def _journal_lock(self, descriptor, exclusive):
        deadline = time.monotonic()+5
        while True:
            try:
                fcntl.flock(descriptor, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                require(time.monotonic() < deadline, 'Native journal lock is unavailable')
                time.sleep(.01)
        try:
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)

    def _envelope_digest(self):
        return hashlib.sha256(json.dumps(self._journal_envelope,
            sort_keys=True, separators=(',', ':')).encode()).hexdigest()

    def _record(self, sequence, generation, phase):
        value = {'version': 1, 'envelope_sha256': self._envelope_digest(),
                 'sequence': sequence, 'generation': generation, 'phase': phase, 'state': self._state}
        body = json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
        require(len(body) <= self.SLOT_BYTES-36, 'Native journal record exceeds its bound')
        return (struct.pack('>I', len(body))+body+hashlib.sha256(body).digest()).ljust(self.SLOT_BYTES, b'\0')

    def _decode(self, raw):
        require(len(raw) == self.SLOT_BYTES, 'Native journal slot is truncated')
        size = struct.unpack('>I', raw[:4])[0]
        require(0 < size <= self.SLOT_BYTES-36, 'Native journal slot framing is invalid')
        body = raw[4:4+size]
        require(raw[4+size:36+size] == hashlib.sha256(body).digest()
                and not any(raw[36+size:]), 'Native journal slot integrity is unconfirmed')
        value = json.loads(body)
        require(isinstance(value, dict) and set(value) == {'version', 'envelope_sha256', 'sequence',
                'generation', 'phase', 'state'} and type(value['version']) is int and value['version'] == 1
                and value['envelope_sha256'] == self._envelope_digest(), 'Native journal envelope changed')
        require(all(type(value[key]) is int and 0 <= value[key] <= self.MAX_SEQUENCE
                    for key in ('sequence', 'generation')) and value['phase'] in {'I', 'A', 'C'},
                'Native journal generation is invalid')
        state = _validated_state(value['state'], self.token)
        baseline = self._journal_envelope['state']
        require({k:v for k,v in state.items() if k != 'shm'} == {k:v for k,v in baseline.items() if k != 'shm'},
                'Native journal arena geometry changed')
        ram = state['shm']
        require(ram is None or type(ram['size_bytes']) is int,
                'Native journal shared-memory geometry is invalid')
        require((value['phase'] == 'C' and ram is None)
                or (value['phase'] == 'I' and ram is not None and ram['device'] is None)
                or (value['phase'] == 'A' and ram is not None and type(ram['device']) is int and ram['device'] > 0),
                'Native journal phase disagrees with its device receipt')
        return value

    def _read_records(self, descriptor):
        self._live_journal(); self._metadata_identity(descriptor)
        raw = os.pread(descriptor, 2*self.SLOT_BYTES, 0)
        rows = [self._decode(raw[i*self.SLOT_BYTES:(i+1)*self.SLOT_BYTES]) for i in range(2)]
        require(all(row['sequence'] % 2 == i for i,row in enumerate(rows)),
                'Native journal slot order changed')
        previous, latest = sorted(rows, key=lambda row: row['sequence'])
        require(latest['sequence'] == previous['sequence']+1, 'Native journal sequence conflicts')
        transition = previous['phase'], latest['phase']
        initial = (previous['sequence'], latest['sequence'], previous['generation'], latest['generation']) == (0,1,0,0)
        require((initial and transition == ('C','C')) or
                (transition == ('C','I') and latest['generation'] == previous['generation']+1) or
                (transition in {('I','A'), ('I','C'), ('A','C')}
                 and latest['generation'] == previous['generation']), 'Native journal phase transition conflicts')
        if transition == ('I','A'):
            require({k:v for k,v in previous['state']['shm'].items() if k != 'device'}
                    == {k:v for k,v in latest['state']['shm'].items() if k != 'device'},
                    'Native journal mount geometry changed after intent')
        self._metadata_identity(descriptor)
        return latest

    def _load_journal(self):
        descriptor = os.open(self.folder/self.JOURNAL,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            self._metadata_identity(descriptor)
            with self._journal_lock(descriptor, False):
                latest = self._read_records(descriptor)
        finally:
            self._close_owned_fd(descriptor)
        self._state = latest['state']
        self._journal_sequence, self._journal_generation, self._journal_phase = (
            latest['sequence'], latest['generation'], latest['phase'])

    def _confirmed_journal(self):
        self._live_journal()
        if self._journal_fd is None:
            expected = self._journal_sequence, self._journal_generation, self._journal_phase, self._state
            self._load_journal()
            require(expected == (self._journal_sequence,self._journal_generation,self._journal_phase,self._state),
                    'Native journal changed outside its owner')
            return
        self._metadata_identity(self._journal_fd)
        with self._journal_lock(self._journal_fd, False):
            latest = self._read_records(self._journal_fd)
        require((latest['sequence'],latest['generation'],latest['phase'],latest['state'])
                == (self._journal_sequence,self._journal_generation,self._journal_phase,self._state),
                'Native journal owner receipt changed')

    @classmethod
    def _restore(cls, original, envelope):
        result = cls(original.registry.root, original.token)
        try:
            require(set(envelope) == {'version','backend','token','folder_identity','shm_identity',
                    'journal_identity','slot_bytes','slots','state'} and envelope['backend'] == cls.BACKEND
                    and type(envelope['version']) is int and envelope['version'] == 2
                    and envelope['token'] == result.token and envelope['slot_bytes'] == cls.SLOT_BYTES
                    and type(envelope['slot_bytes']) is type(envelope['slots']) is int
                    and envelope['slots'] == 2, 'Invalid native journal envelope')
            require(all(isinstance(envelope[key],list) and len(envelope[key]) == 2
                    and all(type(n) is int and n >= 0 for n in envelope[key])
                    for key in ('folder_identity','shm_identity','journal_identity')), 'Invalid native journal ownership')
            _validated_state(envelope['state'], result.token)
            require(envelope['state']['stage'] == 'mounted' and envelope['state']['shm'] is None,
                    'Invalid native journal baseline')
            require((envelope['state']['size_bytes'],envelope['state']['inode_limit'],
                     envelope['state']['extra_reserved_bytes']) == (DEFAULT_BYTES,DEFAULT_INODES,1024**3),
                    'Native journal cannot change the pool geometry')
            result._journal_envelope = envelope
            result._journal_folder_identity = envelope['folder_identity']
            result._recovery_only = True
            result._load_journal()
            return result
        except BaseException as error:
            result._poison()
            failure = TaskFSCleanupError('Native journal restore is unconfirmed')
            failure.arena = result
            raise failure from error

    def _activate_journal(self):
        require(self._state['stage'] == 'mounted' and self._state['shm'] is None,
                'Native journal requires a fresh completed arena')
        require((self._state['size_bytes'],self._state['inode_limit'],self._state['extra_reserved_bytes'])
                == (DEFAULT_BYTES,DEFAULT_INODES,1024**3), 'Native journal requires the original pool geometry')
        self._folder()
        folder = self.folder.lstat()
        self._journal_folder_identity = [folder.st_dev,folder.st_ino]
        self.shm.mkdir(mode=0o700)
        descriptor = os.open(self.folder/self.JOURNAL,
            os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        self._journal_fd = descriptor
        info = os.fstat(descriptor); bare = self.shm.lstat()
        self._journal_envelope = dict(version=2, backend=self.BACKEND, token=self.token,
            folder_identity=[folder.st_dev, folder.st_ino], shm_identity=[bare.st_dev,bare.st_ino],
            journal_identity=[info.st_dev,info.st_ino], slot_bytes=self.SLOT_BYTES, slots=2,
            state=json.loads(json.dumps(self._state)))
        for sequence in (0,1):
            self._pwrite_all(descriptor, self._record(sequence, 0, 'C'), sequence*self.SLOT_BYTES)
        os.fsync(descriptor)
        # Existing atomic file+directory publication is a one-time activation
        # cost; only I/A/C use the stable journal inode afterward.
        state = self._state
        try:
            self._state = self._journal_envelope
            TaskFilesystem._write(self)
        finally:
            self._state = state
        self._journal_sequence = 1
        self._bare_shm()

    @staticmethod
    def _pwrite_all(descriptor, body, offset):
        view = memoryview(body)
        while view:
            count = os.pwrite(descriptor, view, offset)
            require(count > 0, 'Native journal write made no progress')
            offset += count; view = view[count:]

    def _write(self):
        if self._journal_envelope is None:
            return super()._write()
        try:
            self._metadata_identity(self._journal_fd)
            with self._journal_mutex, self._journal_lock(self._journal_fd, True):
                latest = self._read_records(self._journal_fd)
                require(latest['sequence'] == self._journal_sequence,
                        'Native journal writer lost ownership')
                sequence = self._journal_sequence+1
                require(sequence <= self.MAX_SEQUENCE, 'Native journal sequence exhausted')
                body = self._record(sequence, self._journal_generation, self._journal_phase)
                # Validate the proposed transition before changing either slot.
                candidate = self._decode(body)
                transition = latest['phase'], candidate['phase']
                require((transition == ('C','I') and candidate['generation'] == latest['generation']+1)
                    or (transition in {('I','A'),('I','C'),('A','C')}
                        and candidate['generation'] == latest['generation']), 'Invalid native journal write transition')
                if transition == ('I','A'):
                    require({k:v for k,v in latest['state']['shm'].items() if k != 'device'}
                            == {k:v for k,v in candidate['state']['shm'].items() if k != 'device'},
                            'Native journal write geometry changed after intent')
                self._pwrite_all(self._journal_fd, body, (sequence%2)*self.SLOT_BYTES)
                os.fsync(self._journal_fd)
                self._metadata_identity(self._journal_fd)
                self._journal_sequence = sequence
        except BaseException as error:
            self._poison()
            raise TaskFSCleanupError('Native journal write is unconfirmed') from error

    def _bare_shm(self):
        info = self.shm.lstat()
        require(stat.S_ISDIR(info.st_mode) and not self.shm.is_symlink()
                and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700
                and [info.st_dev,info.st_ino] == self._journal_envelope['shm_identity']
                and not any(self.shm.iterdir()), 'Native bare shared-memory anchor changed')

    def mount_shm(self, size_bytes):
        self._live_journal()
        require(not self._recovery_only and self._journal_phase == 'C' and self._state['shm'] is None
                and type(size_bytes) is int and size_bytes > 0,
                'Native journal cannot admit this invocation')
        try:
            self._confirmed_journal()
            require(self._mount_at(self.shm) is None, 'Unknown mount on idle native shared memory')
            self._bare_shm()
            self._journal_generation += 1; self._journal_phase = 'I'
            self._state['shm'] = dict(size_bytes=size_bytes, inode_limit=DEFAULT_INODES,
                source='zoj-taskfs-'+self.token+'-shm', device=None)
            self._write()
            _call('mount','-t','tmpfs','-o', f'rw,nodev,nosuid,size={size_bytes},nr_inodes={DEFAULT_INODES},mode=1777',
                  self._state['shm']['source'], self.shm)
            self._state['shm']['device'] = self.shm.stat().st_dev
            self._verify_shm()
            self._journal_phase = 'A'; self._write()
        except BaseException:
            self._poison(); raise

    def _close_shm(self):
        if self._journal_envelope is None:
            return super()._close_shm()
        self._live_journal()
        try:
            self._confirmed_journal()
            mount = self._mount_at(self.shm)
            if self._state['shm'] is None:
                require(mount is None, 'Unknown mount on closed native shared memory')
            elif mount is not None:
                self._verify_shm()
                _call('umount', self.shm)  # Never lazy/forced: preserve the reference barrier.
                require(self._mount_at(self.shm) is None, 'Native shared-memory unmount is unconfirmed')
            self._bare_shm()
            if self._state['shm'] is not None:
                self._state['shm'] = None; self._journal_phase = 'C'; self._write()
        except BaseException:
            self._poison(); raise

    def _control_file(self, name):
        return super()._control_file(name) or (self._journal_envelope is not None and name == self.JOURNAL)

    def status(self, *, verified=False):
        if verified and self._journal_envelope is not None:
            try:
                self._confirmed_journal()
                if self._state['shm'] is None:
                    require(self._mount_at(self.shm) is None, 'Unknown mount on closed native shared memory')
                    self._bare_shm()
            except BaseException:
                self._poison(); raise
        return super().status(verified=verified)

    def _check_control_file(self, path, info):
        if path.name == self.JOURNAL:
            require([info.st_dev,info.st_ino] == self._journal_envelope['journal_identity'],
                    'Native journal changed before final removal')

    def _prepare_control_cleanup(self):
        if self._journal_envelope is None:
            return
        self._confirmed_journal(); self._bare_shm()
        require(self._journal_phase == 'C' and self._state['shm'] is None,
                'Native journal is not durably closed')
        if self._journal_fd is not None:
            descriptor, self._journal_fd = self._journal_fd, None
            try:
                self._metadata_identity(descriptor)
                os.fsync(descriptor)
                os.close(descriptor)
            except BaseException:
                self._journal_uncertain_fds.add(descriptor); self._poison(); raise
        self.shm.rmdir(); _sync(self.folder)

    def close(self):
        if self._journal_closed:
            return
        if self._journal_envelope is None:
            if self._journal_uncertain:
                raise TaskFSCleanupError('Native journal activation requires quarantine')
            value = super().close()
            self._journal_closed = True
            return value
        try:
            self._live_journal()
            if self._recovery_only and self._recovery_namespace is None:
                self._recovery_namespace = _private_namespace()
            if self._journal_fd is None:
                self._journal_fd = os.open(self.folder/self.JOURNAL,
                    os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
                with self._journal_lock(self._journal_fd, False):
                    latest = self._read_records(self._journal_fd)
                self._state = latest['state']
                self._journal_sequence, self._journal_generation, self._journal_phase = (
                    latest['sequence'],latest['generation'],latest['phase'])
            value = super().close()
            self._journal_closed = True
            return value
        except BaseException as error:
            self._poison()
            raise TaskFSCleanupError('Native journal cleanup is unconfirmed') from error


def recover(root):
    root = Path(root)
    if not root.exists():
        return {'removed': 0, 'active': 0, 'invalid': 0, 'failed': 0}
    def before_remove(path):
        if not re.fullmatch(r'task-[a-f0-9]{32}', path.name):
            return False
        try:
            if not path.exists() or (path.is_dir() and not path.is_symlink() and not any(path.iterdir())):
                return True
            TaskFilesystem.from_state(root, path.name.removeprefix('task-')).close()
            return True
        except Exception:
            return False
    return WorkspaceRegistry(root).sweep(before_remove=before_remove)


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['serve', 'status', 'close'])
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--token', required=True)
    parser.add_argument('--bytes', type=int, default=DEFAULT_BYTES)
    parser.add_argument('--inodes', type=int, default=DEFAULT_INODES)
    parser.add_argument('--extra-reserved-bytes', type=int, required=True)
    args = parser.parse_args()
    if args.action == 'serve':
        require(not Path('/var/run/docker.sock').exists(), 'The taskFS helper must not receive a Docker socket')
        arena = TaskFilesystem.create(args.root, token=args.token, size_bytes=args.bytes, inode_limit=args.inodes, extra_reserved_bytes=args.extra_reserved_bytes)
        print(json.dumps({'ready': True, **arena.status()}), flush=True)
        # Owned helper deliberately survives a client crash, preserving state.
        # Its controller must close the exact filesystem before removing it.
        while arena.folder.exists() or arena.folder.is_symlink():
            time.sleep(.25)
        arena._release_lease()
    else:
        expected = TaskFilesystem(args.root, args.token)
        if args.action == 'close' and not expected.folder.exists() and not expected.folder.is_symlink():
            print(json.dumps({'closed': True, 'token': args.token}), flush=True)
            return
        arena = TaskFilesystem.from_state(args.root, args.token)
        require((arena._state['size_bytes'], arena._state['inode_limit'], arena._state['extra_reserved_bytes'])
                == (args.bytes, args.inodes, args.extra_reserved_bytes), 'TaskFS caller geometry changed')
        if args.action == 'status':
            print(json.dumps(arena.status()), flush=True)
        else:
            arena.close();print(json.dumps({'closed': True, 'token': args.token}), flush=True)


if __name__ == '__main__':
    import sys
    try:
        main()
    except TaskFSCapacityError:
        print(json.dumps({'ready': False, 'error': 'capacity', 'retryable': True}), flush=True)
        print(json.dumps({'taskfs_error': 'capacity', 'retryable': True}), file=sys.stderr, flush=True)
        raise SystemExit(75)
    except Exception as error:
        print(json.dumps({'ready': False, 'error': 'infrastructure', 'type': type(error).__name__}), flush=True)
        print(json.dumps({'taskfs_error': 'infrastructure', 'type': type(error).__name__,
                          'causes': trusted_error_chain(error)}), file=sys.stderr, flush=True)
        raise SystemExit(70)
