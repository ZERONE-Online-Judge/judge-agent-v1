"""Identify the image-built trusted child used for owned backing FD flushes."""
import hashlib
import json
import os
from pathlib import Path
import platform
import stat

FLUSH_HELPER = Path('/usr/local/libexec/zoj-taskfs-flush')
SCHEMA = 'zoj-taskfs-flush/v1'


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
    This helper receives only a backing descriptor; it never opens a path.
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
