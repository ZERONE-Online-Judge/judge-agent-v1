"""Bounded disk caching and authenticated ZIP member reads for judge bundles."""
from contextlib import ExitStack, contextmanager
from concurrent.futures import CancelledError
import copy
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tempfile
import time
import zipfile

from .checker_cache import CheckerCache
from .prepared_protocol import (BUNDLE_FORMAT, CHECKER_FORMAT, MAX_BUNDLE_BYTES,
    MAX_CHECKER_BYTES, MAX_ENTRIES, MAX_MANIFEST, MAX_MEMBER, HASH, artifact_hash,
    checker_spec, identity, safe_name, extract_checker)
from .zip_safety import preflight_zip

CHUNK = 1024 * 1024


def archive_manifest(path, format, maximum):
    if not path.is_file() or path.is_symlink() or path.stat().st_size > maximum:
        raise ValueError('invalid prepared archive')
    with path.open('rb') as source:
        preflight_zip(source, max_entries=MAX_ENTRIES+1, max_directory_bytes=(MAX_ENTRIES+1)*1024)
    with zipfile.ZipFile(path) as archive:
        entries = archive.infolist()
        if any(i.flag_bits & 1 or i.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
               or stat.S_IFMT(i.external_attr >> 16) not in {0, stat.S_IFREG} for i in entries):
            raise ValueError('unsafe prepared archive entry')
        if archive.getinfo('manifest.json').file_size > MAX_MANIFEST:
            raise ValueError('prepared manifest exceeds limit')
        manifest = json.loads(archive.read('manifest.json'))
        if not isinstance(manifest, dict) or manifest.get('format') != format:
            raise ValueError('prepared archive format differs')
        return manifest, {i.filename: i.file_size for i in entries}


def _identity(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1 or info.st_mode & 0o077:
        raise ValueError('unsafe prepared cache file')
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


@contextmanager
def cached_archive(executor, descriptor, *, category, maximum, budget):
    checksum = descriptor.get('sha256')
    if not isinstance(checksum, str) or not HASH.fullmatch(checksum):
        raise ValueError('invalid prepared checksum')
    root = executor.work_root/category
    root.mkdir(mode=0o700, exist_ok=True)
    if root.is_symlink() or root.stat().st_mode & 0o022:
        raise ValueError('unsafe prepared cache directory')
    cache = CheckerCache(root, max_bytes=budget, max_entries=128)
    size=descriptor.get('size')
    if type(size)is not int or not 0<size<=min(maximum,budget):raise ValueError('invalid prepared archive size')
    # Only reserve space for a missing archive, so warm hits do not evict
    # their own entry. A busy cache falls back to the original file URLs.
    existing=root/checksum/'archive.zip'
    cache.prune(reserve_bytes=0 if existing.is_file() else size)
    with cache.lease():
        folder = root/checksum
        folder.mkdir(mode=0o700, exist_ok=True)
        if folder.is_symlink():
            raise ValueError('unsafe prepared cache entry')
        with (folder/'.compile.lock').open('a+b') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            path, receipt = folder/'archive.zip', folder/'verified.json'
            trusted = False
            try:
                trusted = json.loads(receipt.read_text()) == _identity(path)
            except (OSError, ValueError, TypeError):
                pass
            if not trusted:
                path.unlink(missing_ok=True)
                size = descriptor.get('size')
                if type(size) is not int or not 0 < size <= maximum:
                    raise ValueError('invalid prepared archive size')
                used=sum(p.stat().st_size for p in root.glob('*/archive.zip') if p.is_file()and not p.is_symlink())
                if used+size>budget:raise OSError('prepared disk cache is busy')
                if shutil.disk_usage(root).free < size + 14*1024**3:
                    raise OSError('insufficient judge disk headroom for prepared archive')
                fd, temporary = tempfile.mkstemp(prefix='.download-', dir=folder)
                try:
                    digest, count = hashlib.sha256(), 0
                    with os.fdopen(fd, 'wb') as output:
                        with executor._open_object_url(descriptor['url'], timeout=240, max_bytes=maximum) as incoming:
                            while block := incoming.read(CHUNK):
                                executor._check_cancelled()
                                count += len(block)
                                if count > size:
                                    raise ValueError('prepared archive size differs')
                                digest.update(block)
                                output.write(block)
                        output.flush()
                        os.fsync(output.fileno())
                    if count != size or digest.hexdigest() != checksum:
                        raise ValueError('prepared archive checksum differs')
                    os.replace(temporary, path)
                    receipt.write_text(json.dumps(_identity(path)))
                    receipt.chmod(0o600)
                finally:
                    Path(temporary).unlink(missing_ok=True)
            cache.touch(folder)
        yield path
    cache.prune()


class BundleReader:
    def __init__(self, path, expected):
        manifest, names = archive_manifest(path, BUNDLE_FORMAT, MAX_BUNDLE_BYTES)
        if manifest.get('files') != expected:
            raise ValueError('prepared bundle members differ')
        sizes = manifest.get('sizes', {})
        if set(sizes) != set(expected) or set(names) != {'manifest.json', *('blobs/'+h for h in expected)}:
            raise ValueError('prepared bundle file list differs')
        if any(type(s) is not int or not 0 <= s <= MAX_CHECKER_BYTES or names['blobs/'+h] != s for h,s in sizes.items()):
            raise ValueError('prepared bundle file size differs')
        self.path, self.sizes = path, sizes

    @contextmanager
    def open(self, checksum, maximum, cancelled):
        if self.sizes[checksum] > maximum:
            raise ValueError('prepared member exceeds its file limit')
        with zipfile.ZipFile(self.path) as archive:
            with archive.open('blobs/'+checksum) as source:
                reader = _CheckedReader(source, checksum, self.sizes[checksum], cancelled)
                yield reader


class _CheckedReader:
    def __init__(self, source, checksum, size, cancelled):
        self.source, self.checksum, self.size, self.cancelled = source, checksum, size, cancelled
        self.digest, self.count = hashlib.sha256(), 0
    def read(self, size=-1):
        self.cancelled()
        if size < 0 or size > CHUNK:
            size = CHUNK
        value = self.source.read(size)
        self.count += len(value)
        self.digest.update(value)
        if self.count > self.size or (not value and (self.count != self.size or self.digest.hexdigest() != self.checksum)):
            raise ValueError('prepared member checksum differs')
        return value


@contextmanager
def bundle_reader(executor, job):
    descriptor = job.get('disk_bundle')
    if not descriptor:
        yield executor
        return
    from .prepared_protocol import file_hashes
    stack = ExitStack()
    try:
        path = stack.enter_context(cached_archive(executor, descriptor, category='disk-bundle-cache',
                                  maximum=MAX_BUNDLE_BYTES, budget=8*1024**3))
        reader = BundleReader(path, file_hashes(job))
        runner = copy.copy(executor)
        runner._prepared_bundle_reader = reader
    except CancelledError:
        stack.close()
        raise
    except Exception as error:
        stack.close()
        print('[judge-agent] disk bundle unavailable: '+type(error).__name__, flush=True)
        yield executor
        return
    with stack:
        yield runner


def prepared_checker(executor, job_dir, job):
    descriptor = job.get('compiled_checker')
    if not descriptor:
        return None
    spec = checker_spec(job)
    if not spec or descriptor.get('key') != identity(spec):
        raise ValueError('compiled checker inputs differ')
    with cached_archive(executor, descriptor, category='checker-package-cache', maximum=MAX_CHECKER_BYTES,
                        budget=2*1024**3) as path:
        destination = Path(job_dir)/'checker'
        manifest=extract_checker(path,destination,spec,executor._check_cancelled)
        from .executor import PreparedChecker
        from .runtime_policy import compilation_plan
        plan = compilation_plan(spec['language'], destination, source_name=manifest['source_name'],
                                output_name='checker', entrypoint=manifest['entrypoint'])
        from .standard_tokens import prepared_build
        sole = sum(f.get("role") == "checker" for f in job["package_files"]) == 1
        return PreparedChecker(plan.run, destination, language=spec['language'],
                               standard_tokens=sole and prepared_build(spec, manifest))
