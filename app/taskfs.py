"""Trusted finite disk workspaces; never format an existing block device.

This module is canonical for Native and Editor taskFS helpers. Its caller must
stop/confirm all actors and external volume references before close/recovery.
The private state/backing image are never mounted into an untrusted actor.
"""
import json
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
        info = result.state_path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and info.st_nlink == 1 and info.st_mode & 0o777 == 0o600 and info.st_size <= 4096,
                'Unsafe taskFS state')
        descriptor = os.open(result.state_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor) as stream:
            value = json.loads(stream.read(4097))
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
        result._state = value
        return result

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

    def close(self):
        try:
            if not self.folder.exists() and not self.folder.is_symlink():
                self._release_lease();return
            self._folder()
            require(self._state is not None, 'Unknown taskFS cleanup state')
            names = {path.name for path in self.folder.iterdir()}
            require(all(name in {'state.json', 'backing.ext4', 'view', 'shm'}
                        or re.fullmatch(r'\.state-[a-f0-9]{32}\.tmp', name) for name in names),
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
            # Allocators read reservation metadata under this same gate. Keep
            # the final unlink/rmdir transaction invisible until it is done.
            # Never hold it while releasing the registry/path ownership lease.
            with _allocation_gate(self.registry):
                if self.image.exists():
                    self._image();self.image.unlink()
                if self.mount_root.exists():
                    self.mount_root.rmdir()
                for path in list(self.folder.iterdir()):
                    require(path.name == 'state.json' or re.fullmatch(r'\.state-[a-f0-9]{32}\.tmp', path.name),
                            'Unknown taskFS cleanup file')
                    info = path.lstat()
                    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                            and info.st_nlink == 1 and not info.st_mode & 0o077, 'Unsafe taskFS metadata file')
                    path.unlink()
                self.folder.rmdir();_sync(self.registry.root)
            self._release_lease()
        except Exception as error:
            self._release_lease()
            raise TaskFSCleanupError('Exact taskFS cleanup could not be confirmed') from error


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
