"""Bounded Native staging/export around one finite disk invocation.

Inside Isolate the original cwd/argv paths are retained as bind aliases. No
original host directory is exposed writable and no actor scratch tree is copied
back wholesale. Only declared compiler artifact kinds are exported.
"""
import os
from pathlib import Path
import stat

from .taskfs import DEFAULT_BYTES, DEFAULT_INODES

PER_FILE_BYTES = 128 * 1024**2
MAPPING_VERSION = 'native-taskfs-alias-v1'


def native_shm_bytes(meminfo='/proc/meminfo'):
    total = next(int(line.split()[1])*1024 for line in Path(meminfo).read_text().splitlines()
                 if line.startswith('MemTotal:'))
    return total // 2 // 4096 * 4096


class StageIntegrityError(RuntimeError):
    pass


class CompilerArtifactLimit(ValueError):
    pass


def _copy_regular(source, target, *, limit, remaining, error_type):
    descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit or info.st_size > remaining:
            raise error_type('File/aggregate exceeds the finite invocation transfer limit')
        target.parent.mkdir(parents=True, exist_ok=True)
        total = 0
        with os.fdopen(descriptor, 'rb', closefd=False) as src, target.open('wb') as dst:
            while chunk := src.read(min(1024**2, limit - total + 1)):
                total += len(chunk)
                if total > limit or total > remaining:
                    raise error_type('File grew beyond the finite invocation transfer limit')
                dst.write(chunk)
        if total != info.st_size:
            raise error_type('File changed during finite invocation transfer')
        target.chmod(stat.S_IMODE(info.st_mode) & 0o777)
        return total
    finally:
        os.close(descriptor)


def _walk(root, *, selected_checker_case=None):
    count = 0
    def visit(directory):
        nonlocal count
        with os.scandir(directory) as entries:
            for item in entries:
                path = Path(item.path)
                relative = path.relative_to(root)
                # Other cases may run concurrently. Their private input and
                # answer directories must neither be exposed nor raced/copied.
                if (relative.parts[0] == 'checker-cases' and len(relative.parts) >= 2
                        and selected_checker_case is not None and relative.parts[1] != selected_checker_case):
                    continue
                if relative.parts[0] in {'.taskfs', '.workspace-registry'}:
                    continue
                count += 1
                if count > DEFAULT_INODES:
                    raise StageIntegrityError('Invocation contains too many file entries')
                yield path, relative, item
                if item.is_dir(follow_symlinks=False):
                    yield from visit(path)
    yield from visit(root)


def stage_tree(source, destination, *, command=(), immutable_roots=()):
    source = Path(source).resolve()
    checker_case = None
    for argument in command:
        if isinstance(argument, str) and argument.startswith(str(source / 'checker-cases') + '/'):
            checker_case = Path(argument).relative_to(source).parts[1]
            break
    remaining = DEFAULT_BYTES
    for path, relative, item in _walk(source, selected_checker_case=checker_case):
        target = destination / relative
        if item.is_symlink():
            actual = path.resolve(strict=True)
            if not any(actual == root or root in actual.parents for root in immutable_roots):
                raise StageIntegrityError('Only immutable toolchain links may be staged')
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(actual, target_is_directory=actual.is_dir())
        elif item.is_dir(follow_symlinks=False):
            target.mkdir(exist_ok=True)
            target.chmod(stat.S_IMODE(path.stat().st_mode) & 0o777)
        elif item.is_file(follow_symlinks=False):
            remaining -= _copy_regular(path, target, limit=PER_FILE_BYTES, remaining=remaining,
                                       error_type=StageIntegrityError)
        else:
            raise StageIntegrityError('Unsupported staged filesystem entry')
    destination.chmod(stat.S_IMODE(source.stat().st_mode) & 0o777)


def _artifact_allowed(plan, relative):
    name = relative.as_posix()
    if any(part.startswith('.') for part in relative.parts):
        return False
    if plan.artifact == 'executable':
        return relative == Path(plan.output.name)
    if plan.artifact == 'jar':
        return name == plan.output.name + '.jar'
    if plan.artifact == 'classes':
        return relative.suffix == '.class'
    if plan.artifact == 'javascript':
        return relative.suffix == '.js'
    if plan.artifact == 'script':
        return (len(relative.parts) == 2 and relative.parts[0] == '__pycache__'
                and relative.suffix == '.pyc'
                and relative.name.startswith(plan.source.stem + '.'))
    if plan.artifact == 'directory':
        return relative.parts[0] == 'published'
    return False


def export_compiler_artifacts(source, destination, plan, *, per_file_bytes=PER_FILE_BYTES):
    remaining = DEFAULT_BYTES
    for path, relative, item in _walk(source):
        if not _artifact_allowed(plan, relative):
            continue
        if item.is_symlink():
            raise CompilerArtifactLimit('Compiler artifacts must not contain symbolic links')
        if item.is_file(follow_symlinks=False):
            remaining -= _copy_regular(path, destination / relative, limit=per_file_bytes,
                                       remaining=remaining, error_type=CompilerArtifactLimit)
        elif not item.is_dir(follow_symlinks=False):
            raise CompilerArtifactLimit('Unsupported compiler artifact entry')
    return DEFAULT_BYTES - remaining
