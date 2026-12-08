"""Read live mount/device identity without spawning metadata utilities.

The allocation and destructive cleanup paths keep their canonical utilities.
The native job pool uses these probes only for repeated, live verification.
Loop discovery defaults to canonical losetup; an unqualified opt-in uses the
same image-built trusted child to read the complete global loop inventory.
"""
import os
from pathlib import Path
import re
import stat
from uuid import UUID


class KernelProbeError(RuntimeError):
    pass


def require(condition):
    if not condition:
        raise KernelProbeError("Live task filesystem identity could not be confirmed")


def _unescape(value):
    replacements = {"040": " ", "011": "\t", "012": "\n", "134": "\\"}
    def replace(match):
        require(match.group(1) in replacements)
        return replacements[match.group(1)]
    result = re.sub(r"\\([0-9]{3})", replace, value)
    # A literal backslash in a kernel field is represented as \134.
    require(not re.search(r"\\(?![0-9]{3})", value))
    return result


def mount_snapshot(text=None):
    if text is None:
        text = Path("/proc/self/mountinfo").read_text()
    require(isinstance(text, str) and len(text) <= 4 * 1024**2)
    entries = {}
    for line in text.splitlines():
        fields = line.split()
        try:
            separator = fields.index("-")
            require(separator >= 6 and len(fields) == separator + 4)
            mount_id = int(fields[0])
            require(mount_id > 0 and mount_id not in entries)
            require(re.fullmatch(r"[0-9]+:[0-9]+", fields[2]) is not None)
            target, source = _unescape(fields[4]), _unescape(fields[separator + 2])
            require(target.startswith("/"))
            entries[mount_id] = {"target": target, "source": source, "fstype": fields[separator + 1],
                "maj:min": fields[2], "options": fields[5],
                "super_options": fields[separator + 3],
                "root": _unescape(fields[3])}
        except (ValueError, IndexError):
            raise KernelProbeError("Invalid kernel mount identity") from None
    require(len(entries) <= 16384)
    return entries


def require_writable_root(entry):
    # A subdirectory bind and a read-only VFS mount over a writable
    # superblock must not impersonate the original complete arena.
    require(entry['root'] == '/')
    options = set(entry['options'].split(','))
    require({'rw', 'nodev', 'nosuid'} <= options and 'ro' not in options)


def mount_at(path, entries, *, strict_absence=False):
    """Bind mountinfo to the actual opened mount ID, including stacked mounts."""
    path = Path(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        if strict_absence:
            raise KernelProbeError('Strict mount absence requires the existing bare path') from None
        return None
    try:
        opened = os.fstat(fd)
        info = Path(f"/proc/self/fdinfo/{fd}").read_text()
        require(len(info) <= 65536)
        matches = re.findall(r"^mnt_id:\s*([0-9]+)\s*$", info, flags=re.MULTILINE)
        require(len(matches) == 1)
        entry = entries.get(int(matches[0]))
        if strict_absence:
            # A missing snapshot row is uncertainty, never mount absence.
            # Bare directories may live below a Docker volume bind root;
            # require the actual FD's containing mount, not root == '/'.
            require(entry is not None)
            exact = [row for row in entries.values() if row['target'] == str(path)]
            require(entry['maj:min'] == f'{os.major(opened.st_dev)}:{os.minor(opened.st_dev)}')
            if entry['target'] != str(path):
                require(not exact and path.is_absolute() and Path(entry['target']) in path.parents)
                dimensions = None
            else:
                require(len(exact) == 1)
                dimensions = os.fstatvfs(fd)
            current, final = path.lstat(), os.fstat(fd)
            require(stat.S_ISDIR(current.st_mode) and stat.S_ISDIR(final.st_mode)
                    and (current.st_dev,current.st_ino) == (opened.st_dev,opened.st_ino)
                    == (final.st_dev,final.st_ino))
            # A bind of the same bare inode can keep dev/ino unchanged while
            # its path moves onto a new mount. Reopen the current path and
            # bind its mount ID too; do not accept that race as absence.
            current_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                current_info = Path(f'/proc/self/fdinfo/{current_fd}').read_text()
                current_ids = re.findall(r'^mnt_id:\s*([0-9]+)\s*$', current_info, flags=re.MULTILINE)
                current_opened = os.fstat(current_fd)
                require(len(current_info) <= 65536 and current_ids == matches
                        and stat.S_ISDIR(current_opened.st_mode)
                        and (current_opened.st_dev,current_opened.st_ino) == (opened.st_dev,opened.st_ino))
            finally:
                os.close(current_fd)
            if dimensions is None:
                return None
            return {**entry, 'device':opened.st_dev, 'dimensions':dimensions}
        # An unmounted directory now belongs to its parent filesystem.
        if entry is None or entry["target"] != str(path):
            return None
        require(entry["maj:min"] == f"{os.major(opened.st_dev)}:{os.minor(opened.st_dev)}")
        current = path.lstat()
        require(stat.S_ISDIR(current.st_mode) and (current.st_dev, current.st_ino) == (opened.st_dev, opened.st_ino))
        return {**entry, "device": opened.st_dev, "dimensions": os.fstatvfs(fd)}
    finally:
        os.close(fd)


def ext4_uuid(device, expected_rdev):
    """Read the superblock of the exact already-associated block device."""
    descriptor = os.open(device, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        opened = os.fstat(descriptor)
        require(stat.S_ISBLK(opened.st_mode) and opened.st_rdev == expected_rdev and os.major(opened.st_rdev) == 7)
        data = os.pread(descriptor, 1024, 1024)
        require(len(data) == 1024 and data[56:58] == b"\x53\xef")
        value = str(UUID(bytes=data[104:120]))
        current = Path(device).lstat()
        require(stat.S_ISBLK(current.st_mode) and current.st_rdev == opened.st_rdev
                and (current.st_dev, current.st_ino) == (opened.st_dev, opened.st_ino))
        return value
    finally:
        os.close(descriptor)


def verify_live(arena):
    from .taskfs import (require, verify_mapping, TaskFSIdentityError,
                         TaskFSUUIDMismatch)
    try:
        # Retain global association discovery and all backing dev/inode/path,
        # stored loop number, UUID and mount checks with either transport.
        info = arena._image()
        from .settings import settings
        if (getattr(settings, 'native_taskfs_kernel_probes', False)
                and getattr(settings, 'native_loop_query', False)):
            from .taskfs_flush import loop_associations
            rows = loop_associations(info.st_dev, info.st_ino)
        else:
            rows = arena._associated()
        require(len(rows) == 1, 'TaskFS loop association is absent or ambiguous')
        device = rows[0].get('name')
        verify_mapping(rows[0], arena.image, info.st_dev, info.st_ino, device)
        block = Path(device).lstat()
        require(stat.S_ISBLK(block.st_mode) and os.major(block.st_rdev) == 7,
                'Associated device is not a loop')
        require(arena.device == device and arena._state['loop_rdev'] == block.st_rdev,
                'Active taskFS loop identity changed')
        actual_uuid = ext4_uuid(device, block.st_rdev)
        if actual_uuid != arena.filesystem_uuid:
            raise TaskFSUUIDMismatch('Active taskFS filesystem UUID changed')
        entries = mount_snapshot()
        row = mount_at(arena.mount_root, entries)
        require(row is not None and row['source'] == device and row['fstype'] == 'ext4'
                and row['maj:min'] == f'{os.major(block.st_rdev)}:{os.minor(block.st_rdev)}'
                and row['device'] == block.st_rdev, 'TaskFS mount identity changed')
        require_writable_root(row)
        dimensions = row['dimensions']
        require(dimensions.f_blocks * dimensions.f_frsize <= arena._state['size_bytes']
                and 0 < dimensions.f_files <= arena._state['inode_limit'], 'TaskFS dimensions exceed policy')
        value = arena._state['shm']
        if value is not None:
            shm = mount_at(arena.shm, entries)
            require(shm is not None and shm['source'] == value['source'] and shm['fstype'] == 'tmpfs',
                    'Native shared-memory mount identity changed')
            require_writable_root(shm)
            require(value['device'] is None or shm['device'] == value['device'], 'Shared-memory device changed')
            dimensions = shm['dimensions']
            require(dimensions.f_blocks * dimensions.f_frsize <= value['size_bytes']
                    and 0 < dimensions.f_files <= value['inode_limit'], 'Shared-memory dimensions exceed policy')
        return arena.status(verified=True)
    except (KernelProbeError, OSError, ValueError, KeyError) as error:
        raise TaskFSIdentityError('Live taskFS kernel identity is unconfirmed') from error


class KernelVerifiedTaskFilesystem:
    """Use live kernel reads only after canonical allocation has completed.

    All allocation, shm setup and destructive cleanup methods delegate to the
    unchanged canonical engine shared with Editor helper images.
    """
    def __init__(self, arena):
        self._arena = arena

    def __getattr__(self, name):
        return getattr(self._arena, name)

    def verify(self):
        return verify_live(self._arena)
