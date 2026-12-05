"""Trusted supervisor. Uploaded code runs as UID 1000, never as supervisor UID 0."""
import base64
import errno
import json
import shutil
import stat
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from app.judge_catalog import assert_assignment_profile, bundle_profile, profile_for_language, TOOLS
from app.runtime_policy import python_bytecode_ready, python_compilation_source, assert_supervisor_profile
from app.execution_protocol import config as validate_config, compiler_artifact_allowed, compiler_artifact_budget


class ArtifactBudgetError(ValueError):
    pass


def execution_directory(root, config):
    # Interactive exports belong to the solution, never the private actor.
    return root / ("solution" if config.get("interactive") else "run")


def artifact_directory(root_fd, parts):
    directory = os.dup(root_fd)
    try:
        for part in parts:
            if part in {'', '.', '..'} or '/' in part:
                raise ArtifactBudgetError('Unsafe artifact directory')
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                            dir_fd=directory)
            os.close(directory)
            directory = child
        return directory
    except BaseException:
        os.close(directory)
        raise


def artifact_root(run_dir):
    path = Path(run_dir)
    directory = os.open('/' if path.is_absolute() else '.',
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        return artifact_directory(directory, path.parts[1:] if path.is_absolute() else path.parts)
    finally:
        os.close(directory)


def artifact_parts(relative):
    if (not isinstance(relative, str) or not relative or len(relative) > 1024
            or relative.startswith('/') or '\\' in relative
            or any(ord(char) < 32 for char in relative)):
        raise ArtifactBudgetError('Unsafe artifact path')
    parts = relative.split('/')
    if (any(part in {'', '.', '..'} for part in parts)
            or (relative != '.input' and any(part.startswith('.') for part in parts))):
        raise ArtifactBudgetError('Unsafe artifact path')
    return parts


def artifact_bytes(root_fd, relative, limit, remaining, optional=False):
    parts = artifact_parts(relative)
    directory = None
    descriptor = None
    try:
        directory = artifact_directory(root_fd, parts[:-1])
        descriptor = os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
                             dir_fd=directory)
        info = os.fstat(descriptor)
        bound = min(limit, remaining)
        if not stat.S_ISREG(info.st_mode) or info.st_size > bound:
            raise ArtifactBudgetError('Execution artifact size or type limit exceeded')
        content = bytearray()
        while len(content) <= bound:
            chunk = os.read(descriptor, min(65536, bound + 1 - len(content)))
            if not chunk:
                break
            content.extend(chunk)
        # The extra byte and final stat also catch growth after the initial
        # stat. Account the bytes actually captured, never the stale size.
        if len(content) > bound or os.fstat(descriptor).st_size > bound:
            raise ArtifactBudgetError('Execution artifact grew beyond its size limit')
        return bytes(content)
    except OSError as error:
        if optional and error.errno == errno.ENOENT:
            return None
        if error.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EACCES,
                          errno.EPERM, errno.ENXIO}:
            raise ArtifactBudgetError('Unsafe or unavailable execution artifact') from error
        raise
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if directory is not None:
            os.close(directory)


def artifact_subdirectory(language, relative):
    kind = profile_for_language(language)['artifact']
    if kind not in {'classes', 'javascript', 'directory'}:
        return False
    if kind == 'directory' and relative != 'published' and not relative.startswith('published/'):
        return False
    # Hidden SDK/cache trees cannot produce representable wire artifacts.
    # In particular Kotlin/Jansi and Go metadata are not compiler outputs.
    if any(part.startswith('.') for part in relative.split('/')):
        return False
    artifact_parts(relative)
    return True


def artifact_candidates(root_fd, language):
    pending = [()]
    while pending:
        parts = pending.pop()
        directory = artifact_directory(root_fd, parts)
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    relative = '/'.join((*parts, entry.name))
                    if entry.is_dir(follow_symlinks=False):
                        # Prune paths impossible under the unchanged compiler
                        # allowlist before validating/queueing directories.
                        if artifact_subdirectory(language, relative):
                            pending.append(tuple(artifact_parts(relative)))
                    elif (relative == 'published' and entry.is_symlink()
                          and profile_for_language(language)['artifact'] == 'directory'):
                        raise ArtifactBudgetError('Unsupported compiler artifact directory')
                    elif compiler_artifact_allowed(language, relative):
                        yield relative
        finally:
            os.close(directory)


def set_execution_ownership(directory, uid):
    for file in directory.rglob('*'):
        # TypeScript's trusted node_modules link points into the immutable
        # toolchain. Own the link, never chown its read-only target.
        os.chown(file, uid, uid, follow_symlinks=False)
    directory.chmod(0o700)
    os.chown(directory, uid, uid, follow_symlinks=False)


def prepare_standard_stream(descriptor, uid=None):
    info = os.fstat(descriptor)
    if stat.S_ISFIFO(info.st_mode):
        # Anonymous inherited pipes have no shared filesystem pathname. Both
        # roles must be able to reopen their own /dev/stdin and /dev/stdout.
        os.fchmod(descriptor, 0o666)
    elif stat.S_ISREG(info.st_mode) and uid is not None:
        # Named logs must stay private to their role, not world-readable.
        # Restrict permissions before transferring ownership away from root.
        os.fchmod(descriptor, 0o600)
        os.fchown(descriptor, uid, uid)
    else:
        raise RuntimeError('Unsupported standard stream descriptor or owner')


def prepare_interactive_streams(interactor_log, candidate_log):
    prepare_standard_stream(interactor_log.fileno(), 1001)
    prepare_standard_stream(candidate_log.fileno(), 1000)
    descriptors = []
    try:
        descriptors.extend(os.pipe())
        descriptors.extend(os.pipe())
        for descriptor in descriptors:
            prepare_standard_stream(descriptor)
        return tuple(descriptors)
    except BaseException:
        for descriptor in descriptors:
            os.close(descriptor)
        raise


def collect_artifacts(run_dir, language, export_files):
    artifacts, sizes = {}, {}
    total = 0
    budget = compiler_artifact_budget(language) if language else 32 * 1024**2

    def include(relative, limit, optional=False):
        nonlocal total
        if relative not in artifacts and len(artifacts) >= 2000:
            if optional and artifact_bytes(root_fd, relative, 0, 0, optional=True) is None:
                return
            raise ArtifactBudgetError('Execution artifact size or count limit exceeded')
        previous = sizes.get(relative, 0)
        content = artifact_bytes(root_fd, relative, limit, budget - total + previous, optional)
        if content is None:
            return
        artifacts[relative] = base64.b64encode(content).decode('ascii')
        sizes[relative], total = len(content), total - previous + len(content)

    root_fd = None
    try:
        root_fd = artifact_root(run_dir)
        if language:
            candidates = artifact_candidates(root_fd, language)
            try:
                for relative in candidates:
                    include(relative, 32 * 1024**2)
            finally:
                candidates.close()
        for relative in export_files:
            include(relative, 16 * 1024**2, optional=True)
    except OSError as error:
        if error.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EACCES, errno.EPERM}:
            raise ArtifactBudgetError('Unsafe artifact root or directory') from error
        raise
    finally:
        if root_fd is not None:
            os.close(root_fd)
    return artifacts


def retain_artifacts(result, run_dir, config):
    language = config.get('compile_language') if result['status'] == 'ok' and result['exit_code'] == 0 else None
    try:
        result['artifacts'] = collect_artifacts(run_dir, language, config.get('export_files', []))
    except ArtifactBudgetError as error:
        # A program's generated files exceeding the wire contract are a
        # resource outcome, not a crashed trusted supervisor or partial ZIP.
        result.update(status='output-limit', exit_code=1, artifacts={}, stderr=str(error))
    return result


def taskfs_paths(environ):
    """Verify daemon mounts before any uploaded process is materialized/run."""
    try:
        device = int(environ["ZOJ_TASKFS_RDEV"])
        size = int(environ["ZOJ_TASKFS_BYTES"])
        inodes = int(environ["ZOJ_TASKFS_INODES"])
    except (KeyError, TypeError, ValueError) as error:
        raise RuntimeError("Finite task filesystem identity is missing") from error
    if os.major(device) != 7 or size != 4 * 1024**3 or inodes != 65536:
        raise RuntimeError("Finite task filesystem policy changed")
    root, streams, control = Path("/work"), Path("/streams"), Path("/control")
    for directory in (root, streams):
        info = directory.lstat()
        dimensions = os.statvfs(directory)
        if (not stat.S_ISDIR(info.st_mode) or info.st_dev != device
                or dimensions.f_blocks * dimensions.f_frsize > size
                or not 0 < dimensions.f_files <= inodes):
            raise RuntimeError("Finite task filesystem mount identity changed")
    # Only trusted supervisor writes configuration/evidence/stdin here. The
    # anonymous control volume is separate from untrusted ENOSPC/inode pressure.
    info = control.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_dev == device:
        raise RuntimeError("Unsafe supervisor control directory")
    control.chmod(0o700)
    streams.chmod(0o700)
    return root, streams, control


payload = json.load(sys.stdin)
assert_supervisor_profile(payload, os.environ.get("ZOJ_EDITOR_RUNTIME_ROLE", "runtime"))
config = validate_config(payload["config"])
root, streams, control = taskfs_paths(os.environ)
root.chmod(0o755)
run_dir = execution_directory(root, config)
for relative, entry in payload["files"].items():
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts:
        raise RuntimeError("Unsafe input path")
    target = (control / ".input") if relative == ".input" else root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(base64.b64decode(entry["base64"], validate=True))
    target.chmod(0o444 if relative == ".input" else 0o755 if entry["executable"] else 0o644)
config_path = control / ".editor-job.json"
config_path.write_text(json.dumps(config))
config_path.chmod(0o600)
if not config.get("interactive"):
    run_dir.mkdir(exist_ok=True)
    for file in list(root.iterdir()):
        if not file.name.startswith(".") and file.name != "run":
            file.rename(run_dir / file.name)
    run_dir.chmod(0o700)
    os.chown(run_dir, 1000, 1000)


def command(uid, cpu_ms, output_bytes, evidence, args, open_files=128):
    # Keep one overflow byte as evidence, including for languages that catch EFBIG.
    return ["/opt/editor/launch", str(uid), str(cpu_ms), str(output_bytes + 1), str(evidence),
            *(["1024"] if open_files == 1024 else []), "--", *args]


def read_log(path):
    with path.open("rb") as stream:
        return stream.read(32768).decode("utf-8", "replace")


def oversized(path, limit):
    return not path.is_symlink() and path.is_file() and path.stat().st_size > limit


def process_usage(pid):
    """Read all descendants in this process session, including detached forks."""
    total_cpu = 0
    total_rss = 0
    hz = os.sysconf("SC_CLK_TCK")
    page = os.sysconf("SC_PAGE_SIZE")
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text().rsplit(")", 1)[1].split()
            status = (entry / "status").read_text()
            uid_line = next(line for line in status.splitlines() if line.startswith("Uid:"))
            if int(uid_line.split()[1]) != 1000:
                continue
            total_cpu += (int(stat[11]) + int(stat[12])) * 1000 / hz
            total_rss += int(stat[21]) * page / 1024
        except (OSError, ValueError, StopIteration):
            pass
    return total_cpu, total_rss


def stop(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def supervise(proc, cpu_ms, memory_mb, wall_seconds, evidence, other=None):
    begin = time.monotonic()
    verdict = "ok"
    stopped_by_interactor = False
    peak_rss = 0
    measured_cpu = 0
    status = None
    usage = None
    while True:
        pid, status_now, usage_now = os.wait4(proc.pid, os.WNOHANG)
        if pid:
            status, usage = status_now, usage_now
            break
        cpu, rss = process_usage(proc.pid)
        peak_rss = max(peak_rss, rss)
        measured_cpu = max(measured_cpu, cpu)
        if cpu > cpu_ms:
            verdict = "time-limit"
        elif rss > memory_mb * 1024:
            verdict = "memory-limit"
        elif time.monotonic() - begin > wall_seconds:
            verdict = "wall-limit"
        if verdict != "ok":
            stop(proc)
            _, status, usage = os.wait4(proc.pid, 0)
            break
        if other is not None and other.poll() is not None and other.returncode != 0:
            stopped_by_interactor = True
            stop(proc)
            _, status, usage = os.wait4(proc.pid, 0)
            break
        time.sleep(0.01)
    proc.returncode = os.waitstatus_to_exitcode(status)
    if evidence.exists() and evidence.stat().st_size:
        recorded = json.loads(evidence.read_text())
        measured_cpu = max(measured_cpu, recorded["cpu_ms"])
        peak_rss = max(peak_rss, recorded["memory_kb"])
        proc.returncode = recorded["exit_code"]
    elif verdict == "ok" and not stopped_by_interactor:
        raise RuntimeError("Native resource evidence was not produced")
    if verdict == "ok" and (measured_cpu > cpu_ms or proc.returncode == -signal.SIGXCPU):
        verdict = "time-limit"
    if verdict == "ok" and peak_rss > memory_mb * 1024:
        verdict = "memory-limit"
    if verdict == "ok" and proc.returncode == -signal.SIGXFSZ:
        verdict = "output-limit"
    return {"status": verdict, "exit_code": proc.returncode, "cpu_ms": round(measured_cpu, 2), "wall_ms": round((time.monotonic() - begin) * 1000, 2), "memory_kb": int(peak_rss), "stopped_by_interactor": stopped_by_interactor}


memory_mb = config.get("memory_mb", 256)
cpu_ms = config.get("cpu_ms", 1000)
output_bytes = config.get("output_bytes", 1048576)
wall_seconds = config.get("wall_seconds", cpu_ms / 1000 * 5 + 3)
# Publishing the pinned .NET runtime needs more descriptors than user code.
# Keep this allowance inside the trusted compile phase only.
open_files = 1024 if config.get("compile_language") == "csharp" else 128
env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": "/tmp", "TMPDIR": "/tmp"}
env.update(config.get("environment", {}))
if config.get("compile_language") == "typescript":
    # Approved offline TypeScript and @types/node packages live in this image.
    modules = Path(TOOLS["node"]).parent.parent / "lib/node_modules"
    target = run_dir / "node_modules"
    if not modules.is_dir() or target.exists():
        raise RuntimeError("TypeScript offline library directory is unavailable")
    target.symlink_to(modules, target_is_directory=True)

if config.get("interactive"):
    solution_dir, interactor_dir = root / "solution", root / "interactor"
    for directory, uid in [(solution_dir, 1000), (interactor_dir, 1001)]:
        set_execution_ownership(directory, uid)
    interactor_log_path = streams / ".interactor-log"
    error_path = streams / ".stderr"
    interactor_log = interactor_log_path.open("wb")
    candidate_log = error_path.open("wb")
    read_a, write_a, read_b, write_b = prepare_interactive_streams(interactor_log, candidate_log)
    actor_evidence, evidence = control / ".actor-metrics", control / ".solution-metrics"
    actor = subprocess.Popen(command(1001, max(10000, cpu_ms * 5), output_bytes, actor_evidence, config["interactor_command"]), stdin=read_a, stdout=write_b, stderr=interactor_log,
        cwd=interactor_dir, env=env, start_new_session=True)
    proc = subprocess.Popen(command(1000, cpu_ms, output_bytes, evidence, config["command"], open_files), stdin=read_b, stdout=write_a, stderr=candidate_log,
        cwd=solution_dir, env=env, start_new_session=True)
    for fd in [read_a, write_a, read_b, write_b]:
        os.close(fd)
    result = supervise(proc, cpu_ms, memory_mb, wall_seconds, evidence, actor)
    try:
        actor.wait(timeout=2)
    except subprocess.TimeoutExpired:
        stop(actor)
        actor.wait()
    result["interactor_exit_code"] = json.loads(actor_evidence.read_text())["exit_code"] if actor_evidence.exists() and actor_evidence.stat().st_size else actor.returncode
    output_path = interactor_dir / "transcript"
    output_paths = (output_path, error_path, interactor_log_path)
    result["interactor_log"] = read_log(interactor_log_path)
else:
    input_path = control / ".input"
    stdout_path, error_path = streams / ".output", streams / ".stderr"
    with input_path.open("rb") as input_stream, stdout_path.open("wb") as output_stream, error_path.open("wb") as error_stream:
        prepare_standard_stream(output_stream.fileno(), 1000)
        prepare_standard_stream(error_stream.fileno(), 1000)
        evidence = control / ".solution-metrics"
        proc = subprocess.Popen(command(1000, cpu_ms, output_bytes, evidence, config["command"], open_files), stdin=input_stream, stdout=output_stream, stderr=error_stream,
            env=env, cwd=run_dir, start_new_session=True)
        result = supervise(proc, cpu_ms, memory_mb, wall_seconds, evidence)
    output_file = config.get("output_file", "stdout")
    output_path = stdout_path if output_file == "stdout" else run_dir / output_file
    output_paths = (stdout_path, error_path, output_path)
if any(oversized(path, output_bytes) for path in output_paths):
    result["status"] = "output-limit"
result["stderr"] = read_log(error_path)
if result["status"] == "ok" and result["exit_code"] != 0 and any(token in result["stderr"] for token in ["MemoryError", "OutOfMemoryError", "std::bad_alloc", "Fatal RPython error: out of memory", "FATAL ERROR: Reached heap limit", "FATAL ERROR: Ineffective mark-compacts", "System.OutOfMemoryException"]):
    result["status"] = "memory-limit"
def encoded(path, limit):
    if not path.is_file() or path.is_symlink():
        return ""
    with path.open("rb") as stream:
        return base64.b64encode(stream.read(limit)).decode("ascii")

result["output_base64"] = encoded(output_path, output_bytes)
retain_artifacts(result, run_dir, config)
if config.get("compile_language") and result["status"] == "ok" and result["exit_code"] == 0 and not python_bytecode_ready(config["compile_language"], run_dir, python_compilation_source(config["command"])):
    result["exit_code"] = 1
    result["stderr"] = result["stderr"] or "Python bytecode was not produced"
print(json.dumps(result))
