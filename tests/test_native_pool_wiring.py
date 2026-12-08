"""Exercise the opt-in boundary and the real actor/FD cleanup ordering."""
from contextlib import contextmanager
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from app import executor as module
from app import runtime_policy
from app import settings as settings_module
from app.taskfs import TaskFSCapacityError


def executor(tmp_path):
    value = object.__new__(module.JudgeExecutor)
    value.work_root = tmp_path
    value.sandbox_mode = "isolate"
    value.testcase_parallelism = 2
    value._check_cancelled = lambda: None
    value.output_limit_bytes = 128 * 1024**2
    return value


@pytest.mark.parametrize("flag,mode", [(False, "isolate"), (True, "subprocess")])
def test_existing_path_never_opens_a_pool(tmp_path, monkeypatch, flag, mode):
    value = executor(tmp_path)
    value.sandbox_mode = mode
    monkeypatch.setattr(module, "settings", SimpleNamespace(native_taskfs_reuse=flag,native_taskfs_shm_journal=True))
    monkeypatch.setattr(module, "NativeTaskFSPool", lambda *a, **k: pytest.fail("Unexpected pool"))
    marker = object()
    def run(self, *args):
        assert self is value and not hasattr(self, "_native_taskfs_pool")
        return marker
    monkeypatch.setattr(module.JudgeExecutor, "_run_testcases_impl", run)
    assert value._run_testcases([], tmp_path, {}, [{}], "source") is marker


@pytest.mark.parametrize('journal',[False,True])
@pytest.mark.parametrize("parallelism,cases,wanted", [(1, 8, 1), (2, 8, 2), (9, 8, 2), (2, 1, 1)])
def test_pool_is_bounded_and_belongs_to_only_one_job(tmp_path, monkeypatch, parallelism, cases, wanted,journal):
    value = executor(tmp_path)
    value.testcase_parallelism = parallelism
    cancelled = lambda: False
    value._cancelled = cancelled
    monkeypatch.setattr(module, "settings", SimpleNamespace(native_taskfs_reuse=True,native_taskfs_shm_journal=journal,native_file_io=False))
    pools = []
    class Pool:
        def __init__(self, root, max_arenas, cancelled, kernel_probes=False,shm_journal=False):
            assert root == tmp_path / ".taskfs" and max_arenas == wanted
            assert cancelled is value._cancelled
            assert kernel_probes is False
            assert shm_journal is journal and not module.settings.native_file_io
            self.closed = False
            pools.append(self)
        def __enter__(self):
            return self
        def __exit__(self, *failure):
            self.closed = True
    monkeypatch.setattr(module, "NativeTaskFSPool", Pool)
    def run(self, *args):
        assert self is not value
        assert self._native_taskfs_pool is pools[-1]
        return len(pools)
    monkeypatch.setattr(module.JudgeExecutor, "_run_testcases_impl", run)
    assert value._run_testcases([], tmp_path, {}, [{}] * cases, "source") == 1
    assert value._run_testcases([], tmp_path, {}, [{}] * cases, "source") == 2
    assert pools[0] is not pools[1] and all(p.closed for p in pools)
    assert not hasattr(value, "_native_taskfs_pool")


def test_job_exception_still_closes_the_pool(tmp_path, monkeypatch):
    value = executor(tmp_path)
    monkeypatch.setattr(module, "settings", SimpleNamespace(native_taskfs_reuse=True))
    exits = []
    @contextmanager
    def pool(*args, **kwargs):
        try:
            yield object()
        finally:
            exits.append(True)
    monkeypatch.setattr(module, "NativeTaskFSPool", pool)
    def fail(*args):
        raise module.CancelledError("revoked")
    monkeypatch.setattr(module.JudgeExecutor, "_run_testcases_impl", fail)
    with pytest.raises(module.CancelledError, match="revoked"):
        value._run_testcases([], tmp_path, {}, [{}], "source")
    assert exits == [True] and not hasattr(value, "_native_taskfs_pool")


def arena(tmp_path):
    value = SimpleNamespace(work=tmp_path / "staged", tmp=tmp_path / "tmp",
                            box=tmp_path / "box", streams=tmp_path / "streams",
                            actor_cleanup_confirmed=True, closed=False)
    for name in ("work", "tmp", "box", "streams"):
        getattr(value, name).mkdir(exist_ok=True)
    value.mount_shm = lambda size: None
    def close():
        value.closed = True
    value.close = close
    return value


def test_compiler_always_uses_original_fresh_disk(tmp_path, monkeypatch):
    value = executor(tmp_path)
    value._compiler_plan = object()
    value._native_taskfs_pool = SimpleNamespace(lease=lambda: pytest.fail("Compiler borrowed a runtime disk"))
    staged = arena(tmp_path)
    calls = []
    def create(root, *, extra_reserved_bytes):
        calls.append((root, extra_reserved_bytes))
        return staged
    monkeypatch.setattr(module, "TaskFilesystem", SimpleNamespace(create=create))
    monkeypatch.setattr(module, "stage_tree", lambda *a, **k: None)
    value._run_isolate_box_in_arena = lambda *a, **k: subprocess.CompletedProcess([], 1, "", "CE")
    result = value._run_isolate_box([], tmp_path, 1, "", tmp_path, 512, 100)
    assert result.returncode == 1 and staged.closed
    assert calls == [(tmp_path / ".taskfs", 4 * 1024**3)]


def test_runtime_uses_pool_lease_without_canonical_close(tmp_path, monkeypatch):
    value = executor(tmp_path)
    staged = arena(tmp_path)
    events = []
    @contextmanager
    def lease():
        events.append("acquire")
        try:
            yield staged
        finally:
            assert staged.actor_cleanup_confirmed
            events.append("reset")
    value._native_taskfs_pool = SimpleNamespace(lease=lease)
    monkeypatch.setattr(module, "TaskFilesystem", SimpleNamespace(create=lambda *a, **k: pytest.fail("Fresh disk")))
    monkeypatch.setattr(module, "stage_tree", lambda *a, **k: None)
    value._run_isolate_box_in_arena = lambda *a, **k: subprocess.CompletedProcess([], 0, "42\n", "")
    result = value._run_isolate_box([], tmp_path, 1, "", tmp_path, 512, 100)
    assert result.stdout == "42\n" and events == ["acquire", "reset"]
    assert not staged.closed


def test_failed_lease_enter_is_not_exited_twice(tmp_path, monkeypatch):
    value = executor(tmp_path)
    class Lease:
        def __enter__(self):
            raise TaskFSCapacityError("admission")
        def __exit__(self, *args):
            pytest.fail("An unentered lease was exited")
    value._native_taskfs_pool = SimpleNamespace(lease=Lease)
    with pytest.raises(TaskFSCapacityError, match="admission"):
        value._run_isolate_box([], tmp_path, 1, "", tmp_path, 512, 100)


@pytest.mark.parametrize("failed_cleanup", [False, True])
def test_actor_flag_requires_isolate_and_all_fds_clean(tmp_path, monkeypatch, failed_cleanup):
    value = executor(tmp_path)
    staged = arena(tmp_path)
    files = []
    original_file = module.tempfile.TemporaryFile
    def tracked(*args, **kwargs):
        result = original_file(*args, **kwargs)
        files.append(result)
        return result
    monkeypatch.setattr(module.tempfile, "TemporaryFile", tracked)
    def init(*args, **kwargs):
        assert not staged.actor_cleanup_confirmed
        return subprocess.CompletedProcess([], 1, "", "init failed")
    value._run_interruptible_isolate = init
    def cleanup(box_id):
        assert box_id == 100 and not staged.actor_cleanup_confirmed
        assert len(files) == 3 and all(not f.closed for f in files)
        if failed_cleanup:
            raise module.UnreapedNativeSandbox("cleanup unconfirmed")
    monkeypatch.setattr(module, "cleanup_isolate_box", cleanup)
    call = lambda: value._run_isolate_box_in_arena([], tmp_path, 1, "", tmp_path, 512, 100, arena=staged)
    if failed_cleanup:
        with pytest.raises(module.UnreapedNativeSandbox):
            call()
        assert not staged.actor_cleanup_confirmed
    else:
        assert call().execution_stage == "isolate:init"
        assert staged.actor_cleanup_confirmed
    assert all(f.closed for f in files)


def test_fingerprint_binds_pool_source_and_effective_flag(tmp_path, monkeypatch):
    from app import taskfs_flush
    monkeypatch.setattr(taskfs_flush, 'verify_flush_helper', lambda: {'binary_sha256': 'frozen'})
    monkeypatch.setattr(runtime_policy, "verify_go_cache_helper", lambda: None)
    monkeypatch.setattr(runtime_policy, "verify_go_telemetry_config", lambda: None)
    monkeypatch.setattr(runtime_policy, "TOOLS", {})
    monkeypatch.setattr(runtime_policy, "__file__", str(tmp_path / "runtime_policy.py"))
    (tmp_path / "runtime_policy.py").write_text("frozen")
    (tmp_path / "native_taskfs_pool.py").write_text("pool-a")
    monkeypatch.setattr(settings_module, "settings", SimpleNamespace(native_taskfs_reuse=False))
    disabled = runtime_policy.runtime_fingerprint()
    monkeypatch.setattr(settings_module, "settings", SimpleNamespace(native_taskfs_reuse=True))
    enabled = runtime_policy.runtime_fingerprint()
    (tmp_path / "native_taskfs_pool.py").write_text("pool-b")
    edited = runtime_policy.runtime_fingerprint()
    assert len({disabled, enabled, edited}) == 3


def test_partial_stdio_setup_closes_every_created_file(tmp_path, monkeypatch):
    value = executor(tmp_path)
    staged = arena(tmp_path)
    original_file = module.tempfile.TemporaryFile
    files = []
    def tracked(*args, **kwargs):
        if len(files) == 2:
            raise OSError("synthetic setup failure")
        result = original_file(*args, **kwargs)
        files.append(result)
        return result
    monkeypatch.setattr(module.tempfile, "TemporaryFile", tracked)
    monkeypatch.setattr(module, "cleanup_isolate_box", lambda *a: pytest.fail("No Isolate was started"))
    value._run_interruptible_isolate = lambda *a, **k: pytest.fail("Unexpected actor")
    with pytest.raises(OSError, match="setup failure"):
        value._run_isolate_box_in_arena([], tmp_path, 1, "", tmp_path, 512, 100, arena=staged)
    assert len(files) == 2 and all(f.closed for f in files)
    assert staged.actor_cleanup_confirmed


def test_one_failed_close_still_closes_other_files_and_metadata(tmp_path, monkeypatch):
    value = executor(tmp_path)
    staged = arena(tmp_path)
    original_file = module.tempfile.TemporaryFile
    original_directory = module.tempfile.TemporaryDirectory
    files, directories = [], []
    class BrokenClose:
        def __init__(self, file):
            self.file = file
        def __getattr__(self, name):
            return getattr(self.file, name)
        def close(self):
            self.file.close()
            raise OSError("synthetic close failure")
    def tracked(*args, **kwargs):
        result = original_file(*args, **kwargs)
        files.append(result)
        return BrokenClose(result) if len(files) == 2 else result
    def directory(*args, **kwargs):
        result = original_directory(*args, **kwargs)
        directories.append(Path(result.name))
        return result
    monkeypatch.setattr(module.tempfile, "TemporaryFile", tracked)
    monkeypatch.setattr(module.tempfile, "TemporaryDirectory", directory)
    value._run_interruptible_isolate = lambda *a, **k: subprocess.CompletedProcess([], 1, "", "init failed")
    monkeypatch.setattr(module, "cleanup_isolate_box", lambda *a: None)
    with pytest.raises(OSError, match="close failure"):
        value._run_isolate_box_in_arena([], tmp_path, 1, "", tmp_path, 512, 100, arena=staged)
    assert len(files) == 3 and all(f.closed for f in files)
    assert all(not path.exists() for path in directories)
    assert not staged.actor_cleanup_confirmed


def test_reuse_requires_explicit_environment_opt_in():
    code = "from app.settings import settings;print(int(settings.native_taskfs_reuse))"
    import os
    environment = {key: value for key, value in os.environ.items() if key != "JUDGE_NATIVE_TASKFS_REUSE"}
    assert subprocess.check_output([sys.executable, "-c", code], env=environment).strip() == b"0"
    environment["JUDGE_NATIVE_TASKFS_REUSE"] = "true"
    assert subprocess.check_output([sys.executable, "-c", code], env=environment).strip() == b"1"
