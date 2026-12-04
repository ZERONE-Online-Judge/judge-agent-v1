"""Online catalog capability must never advertise a weaker executor mode."""
from types import SimpleNamespace
import pytest
from app import main


@pytest.mark.parametrize(("mode","checker"),[("local","isolate"),("isolate","local"),("unknown","isolate")])
def test_online_catalog_rejects_non_isolate_before_cleanup_or_registration(monkeypatch,mode,checker):
    monkeypatch.setattr(main,"settings",SimpleNamespace(sandbox_mode=mode,checker_sandbox_mode=checker))
    monkeypatch.setattr(main,"cleanup_isolate_boxes",lambda:pytest.fail("unsafe agent reached cleanup/registration"))
    with pytest.raises(RuntimeError,match="isolate"):
        main.main()


def test_duplicate_online_instance_stops_before_cleanup_or_registration(tmp_path,monkeypatch):
    from app.workspace_registry import WorkspaceRegistry,WorkspaceBusy
    monkeypatch.setattr(main,'settings',SimpleNamespace(sandbox_mode='isolate',checker_sandbox_mode='isolate',work_root=tmp_path))
    monkeypatch.setattr(main,'_run_main',lambda:pytest.fail('duplicate reached online cleanup'))
    with WorkspaceRegistry(tmp_path).instance():
        with pytest.raises(WorkspaceBusy):main.main()


def test_online_instance_fence_is_held_for_the_entire_loop(tmp_path,monkeypatch):
    from app.workspace_registry import WorkspaceRegistry,WorkspaceBusy
    monkeypatch.setattr(main,'settings',SimpleNamespace(sandbox_mode='isolate',checker_sandbox_mode='isolate',work_root=tmp_path))
    def run():
        with pytest.raises(WorkspaceBusy):
            with WorkspaceRegistry(tmp_path).instance():pass
        return 42
    monkeypatch.setattr(main,'_run_main',run)
    assert main.main()==42
    with WorkspaceRegistry(tmp_path).instance():pass
