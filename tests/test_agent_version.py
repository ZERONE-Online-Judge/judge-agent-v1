"""Release identity and Git-based version guards, without Docker or network."""
from pathlib import Path
import subprocess
from unittest.mock import Mock

import pytest

from app import runtime_policy, taskfs_flush, version
from app.backend_client import BackendClient
from app.settings import Settings, settings
from scripts.check_agent_version import (
    VersionCheckError, canonical_version, check_release, is_runtime_path,
    validate_settings_binding, version_precedence,
)


BINDING = "from app.version import AGENT_VERSION\nclass Settings:\n    agent_version: str = AGENT_VERSION\n"


def command(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def write(root, path, source):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source)


@pytest.fixture
def repository(tmp_path):
    def create(base_version="0.4.0", legacy=False):
        command(tmp_path, "init", "-q")
        command(tmp_path, "config", "user.name", "Release Fixture")
        command(tmp_path, "config", "user.email", "release@example.invalid")
        write(tmp_path, "app/settings.py", (f'class Settings:\n    agent_version: str = "{base_version}"\n'
                                           'raise RuntimeError("Base code must not execute")\n') if legacy else BINDING)
        if not legacy:
            write(tmp_path, "app/version.py", f'AGENT_VERSION = "{base_version}"\n')
        write(tmp_path, "app/executor.py", "# baseline executor\n")
        write(tmp_path, "README.md", "Baseline documentation\n")
        command(tmp_path, "add", ".")
        command(tmp_path, "commit", "-qm", "Fixture baseline")
        base = command(tmp_path, "rev-parse", "HEAD")
        write(tmp_path, "app/settings.py", BINDING)
        write(tmp_path, "app/version.py", f'AGENT_VERSION = "{base_version}"\n')
        return tmp_path, base
    return create


def test_one_canonical_version_is_used_by_settings_registration_and_heartbeat(monkeypatch):
    version_precedence(version.AGENT_VERSION)
    assert canonical_version(Path(version.__file__).read_bytes()) == version.AGENT_VERSION
    assert Settings().agent_version == settings.agent_version == version.AGENT_VERSION
    client = BackendClient()
    request = Mock(return_value={"data": {"judge_node_id": "fixture-node"}})
    monkeypatch.setattr(client, "_request", request)
    assert client.register_node() == "fixture-node"
    client.heartbeat("fixture-node", 0)
    assert [call.args[2]["agent_version"] for call in request.call_args_list] == [version.AGENT_VERSION] * 2


def test_version_source_and_value_change_the_execution_fingerprint(tmp_path, monkeypatch):
    monkeypatch.setattr(version, "AGENT_VERSION", "0.4.1")
    monkeypatch.setattr(runtime_policy, "verify_go_cache_helper", lambda: None)
    monkeypatch.setattr(runtime_policy, "verify_go_telemetry_config", lambda: None)
    monkeypatch.setattr(taskfs_flush, "verify_flush_helper", lambda: {"binary_sha256": "frozen"})
    monkeypatch.setattr(runtime_policy, "TOOLS", {})
    monkeypatch.setattr(runtime_policy, "__file__", str(tmp_path / "runtime_policy.py"))
    write(tmp_path, "settings.py", BINDING)
    write(tmp_path, "version.py", 'AGENT_VERSION = "0.4.1"\n')
    first = runtime_policy.runtime_fingerprint()
    write(tmp_path, "version.py", 'AGENT_VERSION = "0.4.2"\n')
    source_changed = runtime_policy.runtime_fingerprint()
    monkeypatch.setattr(version, "AGENT_VERSION", "0.4.2")
    value_changed = runtime_policy.runtime_fingerprint()
    assert len({first, source_changed, value_changed}) == 3
    assert (tmp_path / "settings.py").read_text() == BINDING


def test_first_canonical_release_reads_the_legacy_base_without_executing_it(repository):
    root, base = repository(legacy=True)
    write(root, "app/version.py", 'AGENT_VERSION = "0.4.1"\n')
    # Parsing, rather than importing base Settings, must not execute this.
    write(root, "app/settings.py", BINDING)
    result = check_release(root, base)
    assert result["base_version"] == "0.4.0" and result["agent_version"] == "0.4.1"
    assert result["runtime_changed"]


@pytest.mark.parametrize("current", ["0.4.0", "0.3.99", "0.4.0+image.2", "0.4.0-rc.1"])
def test_runtime_changes_reject_unchanged_or_lower_precedence(repository, current):
    root, base = repository()
    write(root, "app/executor.py", "# modified runtime behavior\n")
    write(root, "app/version.py", f'AGENT_VERSION = "{current}"\n')
    with pytest.raises(VersionCheckError, match="newer than 0.4.0"):
        check_release(root, base)


def test_next_runtime_release_requires_and_accepts_another_increment(repository):
    root, base = repository(base_version="0.4.1")
    write(root, "runtime-build/toolchains.lock.json", '{"changed": true}\n')
    with pytest.raises(VersionCheckError, match="newer than 0.4.1"):
        check_release(root, base)
    write(root, "app/version.py", 'AGENT_VERSION = "0.4.2"\n')
    assert check_release(root, base)["agent_version"] == "0.4.2"


def test_docs_tests_and_workflow_only_changes_do_not_require_a_bump(repository):
    root, base = repository()
    for path in ["README.md", "deploy/README.md", "editor-runtime/README.md", "docs/release.rst",
                 "tests/test_new.py", "deploy/host/test_release.py", "editor-runtime/tests/test_release.py",
                 ".github/workflows/agent-ci.yml"]:
        write(root, path, "Documentation or verification only\n")
    result = check_release(root, base)
    assert not result["runtime_changed"] and result["runtime_paths"] == []


@pytest.mark.parametrize("path", ["app/new_executor.py", "Dockerfile", "runtime-build/toolchains.lock.json",
                                 "editor-runtime/Renderer.Dockerfile", "editor-runtime/app/worker.py",
                                 "deploy/compose.yaml", "deploy/host/frequency_controller.py",
                                 "deploy/env/judge-agent.env.example", "requirements.txt", "pyproject.toml",
                                 "uv.lock", ".dockerignore"])
def test_new_untracked_runtime_or_deployment_files_also_require_a_bump(repository, path):
    root, base = repository()
    write(root, path, "Runtime change\n")
    with pytest.raises(VersionCheckError, match="require an agent version newer"):
        check_release(root, base)
    assert is_runtime_path(path)


def test_deleted_or_renamed_runtime_is_not_missed(repository):
    root, base = repository()
    (root / "docs").mkdir()
    (root / "app/executor.py").rename(root / "docs/renamed-executor.py")
    with pytest.raises(VersionCheckError, match="require an agent version newer"):
        check_release(root, base)


@pytest.mark.parametrize("value", ["v0.4.1", "0.4", "00.4.1", "0.04.1", "0.4.01", "0.4.1-01",
                                  "0.4.1-alpha..1", "0.4.1+", "0.4.1\n", 401, None])
def test_invalid_semantic_versions_are_rejected(value):
    with pytest.raises(VersionCheckError):
        version_precedence(value)


def test_semver_prereleases_and_build_metadata_follow_precedence():
    ordered = ["1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0.0-beta", "1.0.0-beta.2",
               "1.0.0-beta.11", "1.0.0-rc.1", "1.0.0", "1.0.1", "1.1.0", "2.0.0"]
    assert all(version_precedence(a) < version_precedence(b) for a, b in zip(ordered, ordered[1:]))
    assert version_precedence("1.0.0+build.1") == version_precedence("1.0.0+build.2")


@pytest.mark.parametrize("source", ['AGENT_VERSION = "0.4.1"\nAGENT_VERSION = "0.4.2"\n',
                                    'AGENT_VERSION = str("0.4.1")\n', 'OTHER = "0.4.1"\n', 'invalid python !'])
def test_ambiguous_or_executable_version_sources_are_rejected(source):
    with pytest.raises(VersionCheckError):
        canonical_version(source)


@pytest.mark.parametrize("source", ['class Settings:\n    agent_version = "0.4.1"\n',
                                    'from other import AGENT_VERSION\nclass Settings:\n    agent_version = AGENT_VERSION\n',
                                    'from app.version import AGENT_VERSION\nAGENT_VERSION = "0.4.0"\nclass Settings:\n    agent_version = AGENT_VERSION\n'])
def test_settings_cannot_diverge_from_the_canonical_version(source):
    with pytest.raises(VersionCheckError, match="must use app.version"):
        validate_settings_binding(source)


def test_missing_base_commit_fails_closed(repository):
    root, _ = repository()
    with pytest.raises(VersionCheckError, match="Cannot resolve"):
        check_release(root, "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef")


def test_cli_checks_real_git_base_and_reports_a_failure(repository):
    root, base = repository()
    script = Path(__file__).resolve().parents[1] / "scripts/check_agent_version.py"
    write(root, "app/executor.py", "# runtime changed without a version bump\n")
    result = subprocess.run(["python3", str(script), "--root", str(root), "--base-ref", base], capture_output=True, text=True)
    assert result.returncode == 1 and "newer than 0.4.0" in result.stderr


def test_initial_install_validation_needs_no_git_history(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts/check_agent_version.py"
    write(tmp_path, "app/settings.py", BINDING)
    write(tmp_path, "app/version.py", 'AGENT_VERSION = "0.4.1"\n')
    result = subprocess.run(["python3", str(script), "--root", str(tmp_path), "--validate-only"], capture_output=True, text=True)
    assert result.returncode == 0 and '"format_validated": true' in result.stdout
    write(tmp_path, "app/version.py", 'AGENT_VERSION = "broken"\n')
    result = subprocess.run(["python3", str(script), "--root", str(tmp_path), "--validate-only"], capture_output=True, text=True)
    assert result.returncode == 1 and "semantic version" in result.stderr


def test_ci_compares_event_base_and_checks_the_built_image_version():
    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/agent-ci.yml").read_text()
    assert "fetch-depth: 0" in workflow
    assert "github.event.pull_request.base.sha || github.event.before" in workflow
    assert 'python scripts/check_agent_version.py --base-ref "$base_ref"' in workflow
    assert "assert settings.agent_version == AGENT_VERSION" in workflow
