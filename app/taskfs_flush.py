"""Identify the trusted child for backing-FD flush and native live-shm unmount."""
import hashlib
import json
import os
from pathlib import Path
import platform
import stat
import re
import subprocess
import tempfile
import time

FLUSH_HELPER = Path('/usr/local/libexec/zoj-taskfs-flush')
SCHEMA = 'zoj-taskfs-flush/v1'
LOOP_QUERY_SCHEMA = 'zoj-taskfs-loop-query/v1'
LOOP_QUERY_MAX_BYTES = 16 * 1024**2
LOOP_QUERY_MAX_DEVICES = 1024


class LoopQueryError(ValueError):
    """An incomplete global observation is never an empty association table."""


def _loop_need(value, reason):
    if not value:
        raise LoopQueryError(reason)


def _loop_reply(code, body, image_dev, image_ino):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            _loop_need(key not in result, 'Loop query has duplicate JSON keys')
            result[key] = value
        return result
    try:
        value = json.loads(body, object_pairs_hook=unique)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise LoopQueryError('Loop query response is invalid') from error
    keys = {'schema', 'state', 'error', 'errno', 'sweeps', 'inventory_count',
            'handles_opened', 'handles_closed', 'backend_refs', 'inventory_consistent', 'matches'}
    _loop_need(type(value) is dict and set(value) == keys, 'Loop query response shape changed')
    _loop_need(type(code) is int and code == 0 and value['schema'] == LOOP_QUERY_SCHEMA
               and value['state'] == 'OBSERVED' and value['error'] == 'none',
               'Global loop query was rejected')
    for key in ('errno', 'sweeps', 'inventory_count', 'handles_opened', 'handles_closed', 'backend_refs'):
        _loop_need(type(value[key]) is int and value[key] >= 0, 'Loop query counters changed')
    _loop_need(value['errno'] == value['backend_refs'] == 0 and value['sweeps'] == 2
               and value['inventory_consistent'] is True
               and value['inventory_count'] <= LOOP_QUERY_MAX_DEVICES
               and value['handles_opened'] == value['handles_closed'] == 2*value['inventory_count'],
               'Global loop observation is incomplete')
    rows = value['matches']
    _loop_need(type(rows) is list and len(rows) <= min(1, value['inventory_count']),
               'Loop query associations are ambiguous')
    fields = {'name', 'loop_major', 'loop_minor', 'lo_number', 'back_major', 'back_minor',
              'back_inode', 'offset', 'sizelimit', 'flags', 'node_fs', 'node_inode',
              'sys_fs', 'sys_inode', 'backing_file_hex'}
    result = []
    for row in rows:
        _loop_need(type(row) is dict and set(row) == fields, 'Loop query row shape changed')
        for key in fields - {'name', 'backing_file_hex'}:
            _loop_need(type(row[key]) is int and 0 <= row[key] < 2**64, 'Loop query numeric identity changed')
        _loop_need(type(row['name']) is str and len(row['name']) <= 19
                   and re.fullmatch(r'/dev/loop[0-9]+', row['name'])
                   and row['lo_number'] == int(row['name'][9:]) <= 2**32-1
                   and row['loop_major'] == 7 and row['loop_minor'] <= 1048575
                   and row['node_inode'] > 0 and row['sys_inode'] > 0,
                   'Loop query device identity changed')
        _loop_need(row['back_major'] == os.major(image_dev) and row['back_minor'] == os.minor(image_dev)
                   and row['back_inode'] == image_ino, 'Loop query backing identity changed')
        text = row['backing_file_hex']
        _loop_need(type(text) is str and 0 < len(text) <= 8190 and len(text) % 2 == 0
                   and re.fullmatch('[0-9a-f]+', text), 'Loop query path encoding changed')
        path = bytes.fromhex(text)
        _loop_need(b'\0' not in path, 'Loop query path contains NUL')
        result.append({'name': row['name'], 'back-ino': row['back_inode'],
                       'back-maj:min': f"{row['back_major']}:{row['back_minor']}",
                       'maj:min': f"{row['loop_major']}:{row['loop_minor']}",
                       'back-file': os.fsdecode(path)})
    return result


def loop_associations(image_dev, image_ino, *, timeout=15):
    """Unqualified opt-in global read; canonical allocation/cleanup never call it.

    Strict global inventory can reject unrelated churn or inaccessible devices.
    There is no cache, retry, or losetup fallback that could hide a contradiction.
    Reaping a kernel-uninterruptible child is not a hard real-time guarantee.
    """
    _loop_need(type(image_dev) is int and 0 <= image_dev < 2**64
               and type(image_ino) is int and 0 < image_ino < 2**64
               and os.major(image_dev) <= 4095 and os.minor(image_dev) <= 1048575,
               'Loop query backing input is invalid')
    _loop_need(type(timeout) in (int, float) and 0 < timeout <= 15, 'Loop query deadline is invalid')
    deadline = time.monotonic()+timeout
    try:
        verify_flush_helper()
    except Exception as error:
        raise LoopQueryError('Loop query helper identity is unconfirmed') from error
    command = [str(FLUSH_HELPER), '--loop-associations', str(os.major(image_dev)),
               str(os.minor(image_dev)), str(image_ino)]
    try:
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            remaining = deadline-time.monotonic()
            _loop_need(remaining > 0, 'Loop query deadline expired before child admission')
            process = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                     timeout=remaining, close_fds=True, check=False)
            out.flush(); err.flush()
            size, error_size = os.fstat(out.fileno()).st_size, os.fstat(err.fileno()).st_size
            _loop_need(size <= LOOP_QUERY_MAX_BYTES and error_size <= 65536,
                       'Loop query output exceeded its bound')
            _loop_need(error_size == 0, 'Loop query emitted unexpected diagnostics')
            out.seek(0); body = out.read(LOOP_QUERY_MAX_BYTES+1)
            _loop_need(len(body) == size, 'Loop query output changed while read')
            return _loop_reply(process.returncode, body, image_dev, image_ino)
    except subprocess.TimeoutExpired as error:
        # subprocess.run kills and reaps its exact child before raising.
        raise LoopQueryError('Loop query child timed out after cleanup') from error
    except OSError as error:
        raise LoopQueryError('Loop query child or output is unconfirmed') from error


def _trusted_bytes(path, *, executable=False):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or info.st_mode & 0o6022 or info.st_nlink != 1
                or (executable and not info.st_mode & 0o111)
                or not 0 < info.st_size <= 1024**2):
            raise ValueError('Unsafe installed flush helper metadata')
        with os.fdopen(descriptor, 'rb', closefd=False) as stream:
            content = stream.read(1024**2 + 1)
        if len(content) != info.st_size:
            raise ValueError('Installed flush helper changed while read')
        return content
    finally:
        os.close(descriptor)


def verify_flush_helper(installed=None, manifest=None):
    """Fail closed on absent/mismatched source, binary, manifest or ELF ABI.

    The immutable image binds compiler output to its source in a root-owned
    build receipt. Both source and installed binary enter runtime_fingerprint.
    The original flush mode receives only a backing descriptor and never
    opens a path. The explicit --umount-shm mode validates one absolute
    canonical task-<nonce>/shm path after the parent's strict identity guard,
    then calls umount2(flags=0) once and returns only the numeric errno.
    """
    target = Path(installed or FLUSH_HELPER)
    receipt = Path(manifest) if manifest is not None else target.with_suffix('.json')
    try:
        binary = _trusted_bytes(target, executable=True)
        identity = json.loads(_trusted_bytes(receipt))
        source = Path(__file__).with_name('taskfs_flush.c').read_bytes()
        expected = dict(schema=SCHEMA,
                        source_sha256=hashlib.sha256(source).hexdigest(),
                        binary_sha256=hashlib.sha256(binary).hexdigest())
        machine = {'x86_64': 62, 'aarch64': 183}.get(platform.machine())
        if (identity != expected or machine is None or len(binary) < 20
                or binary[:6] != b'\x7fELF\x02\x01'
                or int.from_bytes(binary[18:20], 'little') != machine):
            raise ValueError('Installed flush helper source, binary or ABI differs')
        return expected
    except (OSError, ValueError, TypeError) as error:
        raise RuntimeError('Installed taskFS flush helper does not match this executor') from error
