import json
import multiprocessing
import os
from pathlib import Path
import shutil
import signal
from uuid import uuid4

import pytest

from app.workspace_registry import WorkspaceBusy, WorkspaceRegistry


def test_normal_cleanup_removes_marker_and_per_job_lock(tmp_path):
    registry = WorkspaceRegistry(tmp_path)
    with registry.lease(tmp_path / uuid4().hex, "native") as work:
        work.mkdir()
        (work / "compiled").write_bytes(b"synthetic")
        assert registry.sweep()["active"] == 1
        shutil.rmtree(work)
    assert sorted(path.name for path in registry.directory.iterdir()) == ["registry.lock"]


def test_active_same_path_cannot_be_claimed_twice(tmp_path):
    registry = WorkspaceRegistry(tmp_path)
    with registry.lease(tmp_path / "editor-task-owned", "editor"):
        with pytest.raises(WorkspaceBusy):
            with registry.lease(tmp_path / "editor-task-owned", "native"):
                pytest.fail("Active workspace reused")


def test_sigkill_releases_lease_and_startup_recovers_only_owned_folder(tmp_path):
    unknown = tmp_path / "unregistered-old-job"
    unknown.mkdir()
    (unknown / "keep").write_text("do not delete")
    ready = multiprocessing.get_context("fork").Event()
    workspace = tmp_path / uuid4().hex
    def child():
        registry = WorkspaceRegistry(tmp_path)
        with registry.lease(workspace, "native"):
            workspace.mkdir()
            (workspace / "compiled").write_bytes(b"x" * 4096)
            ready.set()
            signal.pause()
    process = multiprocessing.get_context("fork").Process(target=child)
    process.start()
    try:
        assert ready.wait(5)
        assert WorkspaceRegistry(tmp_path).sweep()["active"] == 1
        os.kill(process.pid, signal.SIGKILL)
        process.join(timeout=5)
        assert process.exitcode == -signal.SIGKILL
        assert WorkspaceRegistry(tmp_path).sweep()["removed"] == 1
        assert not workspace.exists() and (unknown / "keep").read_text() == "do not delete"
    finally:
        if process.is_alive():
            process.kill()
            process.join(timeout=5)


@pytest.mark.parametrize("name", ["checker-cache", "objects", "memory-leases", "cpu-leases", ".workspace-registry", "..", "."])
def test_reserved_or_parent_paths_are_never_registered(tmp_path, name):
    registry = WorkspaceRegistry(tmp_path)
    with pytest.raises(ValueError):
        with registry.lease(tmp_path / name, "native"):
            pytest.fail("Unsafe path registered")


def test_external_and_symlink_paths_are_not_followed(tmp_path):
    root = tmp_path / "work"
    registry = WorkspaceRegistry(root)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    (root / "linked").symlink_to(outside, target_is_directory=True)
    for path in (outside, root / "linked"):
        with pytest.raises(ValueError):
            with registry.lease(path, "native"):
                pytest.fail("Outside directory registered")
    assert (outside / "keep").read_text() == "keep"


def test_forged_marker_cannot_target_reserved_cache_or_other_directory(tmp_path):
    registry = WorkspaceRegistry(tmp_path)
    for name in ("checker-cache", "../outside"):
        nonce = uuid4().hex
        (registry.directory / (nonce + ".json")).write_text(json.dumps(
            {"version": 1, "nonce": nonce, "name": name, "kind": "native"}))
    cache = tmp_path / "checker-cache"
    cache.mkdir()
    assert registry.sweep()["invalid"] == 2
    assert cache.exists()


def test_failed_directory_cleanup_retains_marker_for_retry(tmp_path, monkeypatch):
    registry = WorkspaceRegistry(tmp_path)
    with registry.lease(tmp_path / "owned", "native") as work:
        work.mkdir()
    assert len(list(registry.directory.glob("*.json"))) == 1
    original = shutil.rmtree
    def failure(_):
        raise OSError("Synthetic cleanup failure")
    monkeypatch.setattr(shutil, "rmtree", failure)
    assert registry.sweep()["failed"] == 1
    assert work.exists() and len(list(registry.directory.glob("*.json"))) == 1
    monkeypatch.setattr(shutil, "rmtree", original)
    assert registry.sweep()["removed"] == 1
    assert not work.exists()


def test_registry_symlink_is_rejected(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "work"
    root.mkdir()
    (root / ".workspace-registry").symlink_to(outside, target_is_directory=True)
    with pytest.raises(RuntimeError):
        WorkspaceRegistry(root)


def test_repeated_completed_work_does_not_accumulate_files_or_fds(tmp_path):
    registry = WorkspaceRegistry(tmp_path)
    before = len(list(Path("/proc/self/fd").iterdir()))
    for _ in range(100):
        with registry.lease(tmp_path / uuid4().hex, "native") as work:
            work.mkdir()
            shutil.rmtree(work)
    assert len(list(Path("/proc/self/fd").iterdir())) == before
    assert sorted(path.name for path in registry.directory.iterdir()) == ["registry.lock"]


def test_instance_fence_is_nonblocking_and_does_not_block_metadata_gate(tmp_path):
    registry = WorkspaceRegistry(tmp_path)
    with registry.instance():
        with pytest.raises(WorkspaceBusy):
            with WorkspaceRegistry(tmp_path).instance():
                pytest.fail("Duplicate agent instance admitted")
        with registry.lease(tmp_path / "owned", "native"):
            assert registry.sweep()["active"] == 1
    with WorkspaceRegistry(tmp_path).instance():
        pass


def test_instance_fence_is_released_by_sigkill(tmp_path):
    ready = multiprocessing.get_context("fork").Event()
    def child():
        with WorkspaceRegistry(tmp_path).instance():
            ready.set()
            signal.pause()
    process = multiprocessing.get_context("fork").Process(target=child)
    process.start()
    try:
        assert ready.wait(5)
        with pytest.raises(WorkspaceBusy):
            with WorkspaceRegistry(tmp_path).instance():
                pytest.fail("Running agent fence ignored")
        process.kill()
        process.join(timeout=5)
        with WorkspaceRegistry(tmp_path).instance():
            pass
    finally:
        if process.is_alive():
            process.kill()
            process.join(timeout=5)


def test_external_cleanup_runs_only_under_inactive_workspace_lease(tmp_path):
    registry = WorkspaceRegistry(tmp_path)
    with registry.lease(tmp_path / "owned", "editor") as work:
        work.mkdir()
        assert registry.sweep(lambda _: pytest.fail("Active external resources touched"))["active"] == 1
    observed = []
    assert registry.sweep(lambda path: observed.append(path) or False)["failed"] == 1
    assert observed == [work] and work.exists()
    assert registry.sweep(lambda path: path == work)["removed"] == 1
    assert not work.exists()


def test_external_cleanup_exception_preserves_folder_and_marker(tmp_path):
    registry = WorkspaceRegistry(tmp_path)
    with registry.lease(tmp_path / "owned", "editor") as work:
        work.mkdir()
    def unavailable(_):
        raise RuntimeError("Synthetic Docker daemon failure")
    assert registry.sweep(unavailable)["failed"] == 1
    assert work.is_dir() and len(list(registry.directory.glob("*.json"))) == 1
