"""Build portable checker packages inside the existing compiler sandbox."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import tempfile
import zipfile

from .prepared_protocol import (CHECKER_FORMAT, MAX_CHECKER_BYTES, MAX_MEMBER,
    MAX_ENTRIES, checker_spec, identity, canonical, safe_name)
from .runtime_policy import compilation_plan, prepare_compiler_files, compiler_workspace, python_bytecode_ready
from .workspace_registry import WorkspaceRegistry

CHUNK = 1024 * 1024


class CheckerBuildError(ValueError):
    pass


def launcher(language, folder, source_name, content):
    entrypoint = Path(source_name).stem
    from .judge_catalog import profile_for_language
    profile = profile_for_language(language)
    if profile['artifact'] == 'classes':
        text = content.decode('utf-8-sig')
        match = re.search(r'public\s+(?:final\s+)?class\s+([A-Za-z_][A-Za-z0-9_]*)', text)
        name = match.group(1) if match else entrypoint
        package = re.search(r'^\s*package\s+([A-Za-z_][A-Za-z0-9_.]*)\s*;', text, re.M)
        source_name = name + '.java'
        entrypoint = (package.group(1) + '.' if package else '') + name
    return compilation_plan(language, folder, source_name=source_name, output_name='checker', entrypoint=entrypoint), entrypoint


@contextmanager
def build(executor, job):
    spec = checker_spec(job)
    if not spec or job.get('checker_build_key') != identity(spec):
        raise CheckerBuildError('checker build identity differs')
    if platform.system() != 'Linux' or platform.machine() not in {'x86_64', 'amd64'}:
        raise CheckerBuildError('unsupported checker build platform')
    root = executor.work_root / job['judge_job_id']
    with WorkspaceRegistry(executor.work_root).lease(root, 'native'):
        root.mkdir(mode=0o700)
        good = False
        try:
            folder = root/'checker'
            folder.mkdir(mode=0o700)
            files = job.get('package_files') or []
            selected = [f for f in files if f.get('role') == 'package-resource']
            selected += [next(f for f in reversed(files) if f.get('role') == 'checker')]
            source = b''
            input_total=0
            for item, expected in zip(selected, spec['inputs'], strict=True):
                destination = folder/expected['name']
                count = 0
                digest = hashlib.sha256()
                with executor._open_object_url(item['url'], timeout=120, max_bytes=MAX_MEMBER) as incoming:
                    with destination.open('wb') as output:
                        while chunk := incoming.read(CHUNK):
                            executor._check_cancelled()
                            count += len(chunk)
                            if count > MAX_MEMBER:
                                raise CheckerBuildError('checker build input exceeds file limit')
                            input_total+=len(chunk)
                            if input_total>MAX_CHECKER_BYTES:raise CheckerBuildError('checker inputs exceed capacity')
                            output.write(chunk)
                            digest.update(chunk)
                if digest.hexdigest() != expected['sha256']:
                    raise CheckerBuildError('checker build input checksum differs')
                if item['role'] == 'checker':
                    if count > 1024**2:
                        raise CheckerBuildError('checker source exceeds source limit')
                    source = destination.read_bytes()
            plan, entrypoint = launcher(spec['language'], folder, spec['source_name'], source)
            plan.source.write_bytes(source)
            prepare_compiler_files(plan)
            if plan.compile:
                command = [*plan.compile, '-d', str(folder)] if plan.artifact == 'classes' else plan.compile
                with compiler_workspace(plan):
                    compiled = executor._run_compiler(command, folder, environment=plan.environment,
                        timeout_seconds=plan.timeout_seconds, artifact_plan=plan)
                if compiled.returncode or getattr(compiled, 'execution_error', None) or not python_bytecode_ready(plan.language, folder, plan.source.name):
                    raise CheckerBuildError('checker compile failed: ' + executor._compiler_message(compiled)[-2048:])
            entries = []
            total = 0
            for path in sorted(folder.rglob('*')):
                executor._check_cancelled()
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode):
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise CheckerBuildError('unsafe compiler artifact')
                name = path.relative_to(folder).as_posix()
                total += info.st_size
                if info.st_size > MAX_MEMBER or total > MAX_CHECKER_BYTES or len(entries) >= MAX_ENTRIES:
                    raise CheckerBuildError('compiled checker package exceeds capacity')
                digest = hashlib.sha256()
                with path.open('rb') as incoming:
                    while chunk := incoming.read(CHUNK):
                        executor._check_cancelled()
                        digest.update(chunk)
                entries.append({'path': name, 'sha256': digest.hexdigest(), 'size': info.st_size,
                                'executable': bool(info.st_mode & 0o111)})
            manifest = {'format': CHECKER_FORMAT, 'key': identity(spec), 'spec': spec,
                        'source_name': plan.source.name, 'entrypoint': entrypoint, 'files': entries}
            archive = root/'compiled-checker.zip'
            with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=1, allowZip64=True) as output:
                output.writestr('manifest.json', canonical(manifest))
                for item in entries:
                    executor._check_cancelled()
                    output.write(folder/item['path'], 'files/'+item['path'])
            if archive.stat().st_size > MAX_CHECKER_BYTES:
                raise CheckerBuildError('compiled checker archive exceeds capacity')
            yield archive
            good = True
        finally:
            # Compiler/TaskFS failures preserve their own evidence. Never erase
            # an unconfirmed sandbox through a generic TemporaryDirectory exit.
            if good:
                shutil.rmtree(root)
            else:
                from .memory_pool import check_healthy
                try:
                    check_healthy()
                except RuntimeError:
                    pass
                else:
                    shutil.rmtree(root, ignore_errors=True)
