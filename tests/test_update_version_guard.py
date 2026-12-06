"""Run the normal updater against local Git only and an inert Docker double."""
import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
BINDING = "from app.version import AGENT_VERSION\nclass Settings:\n    agent_version: str = AGENT_VERSION\n"


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def local_update(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git(checkout, "init", "-q")
    git(checkout, "config", "user.name", "Update Fixture")
    git(checkout, "config", "user.email", "update@example.invalid")
    for folder in ("app", "deploy", "scripts"):
        (checkout / folder).mkdir()
    (checkout / "app/version.py").write_text('AGENT_VERSION = "0.4.1"\n')
    (checkout / "app/settings.py").write_text(BINDING)
    (checkout / "app/executor.py").write_text("# Original runtime\n")
    (checkout / "README.md").write_text("Original docs\n")
    (checkout / "deploy/compose.yaml").write_text("services: {}\n")
    for path in ("deploy/update.sh", "scripts/check_agent_version.py"):
        shutil.copyfile(ROOT / path, checkout / path)
    git(checkout, "add", ".")
    git(checkout, "commit", "-qm", "Fixture release")
    before = git(checkout, "rev-parse", "HEAD")
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "clone", "--bare", str(checkout), str(origin)], check=True, capture_output=True)
    git(checkout, "remote", "add", "origin", str(origin))
    tools = tmp_path / "tools"
    tools.mkdir()
    calls = tmp_path / "docker-calls"
    docker = tools / "docker"
    docker.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$DOCKER_CALLS"\nexit 0\n')
    docker.chmod(0o755)
    env = {**os.environ, "PATH": str(tools) + os.pathsep + os.environ["PATH"], "DOCKER_CALLS": str(calls),
           "GIT_TERMINAL_PROMPT": "0"}

    def update():
        value = subprocess.run(["bash", "deploy/update.sh", "--stash"], cwd=checkout, env=env,
                               capture_output=True, text=True, timeout=20)
        return value, calls.read_text().splitlines()

    return checkout, before, origin, update


@pytest.mark.parametrize("untracked", [False, True])
def test_stash_restored_runtime_change_cannot_rebuild_without_version_increase(local_update, untracked):
    checkout, before, origin, update = local_update
    changed = checkout / "app" / ("new_worker.py" if untracked else "executor.py")
    changed.write_text("# Restored runtime change\n")
    value, calls = update()
    assert value.returncode != 0 and "newer than 0.4.1" in value.stderr
    assert changed.read_text() == "# Restored runtime change\n"
    assert git(checkout, "rev-parse", "HEAD") == before
    assert all(" up " not in " " + line + " " for line in calls)


def test_docs_only_stash_can_rebuild_without_a_version_increase(local_update):
    checkout, before, origin, update = local_update
    (checkout / "README.md").write_text("Updated docs\n")
    value, calls = update()
    assert value.returncode == 0, value.stderr
    assert any(line.endswith("up -d --build") for line in calls)
    assert (checkout / "README.md").read_text() == "Updated docs\n"


def test_pulled_release_compares_the_old_head_before_rebuilding(local_update, tmp_path):
    checkout, before, origin, update = local_update
    upstream = tmp_path / "upstream"
    subprocess.run(["git", "clone", str(origin), str(upstream)], check=True, capture_output=True)
    git(upstream, "config", "user.name", "Release Fixture")
    git(upstream, "config", "user.email", "release@example.invalid")
    (upstream / "app/version.py").write_text('AGENT_VERSION = "0.4.2"\n')
    (upstream / "app/executor.py").write_text("# Updated released runtime\n")
    git(upstream, "add", ".")
    git(upstream, "commit", "-qm", "Next release")
    git(upstream, "push", "origin", "HEAD")
    value, calls = update()
    assert value.returncode == 0, value.stderr
    assert '"base_version": "0.4.1"' in value.stdout and '"agent_version": "0.4.2"' in value.stdout
    assert git(checkout, "rev-parse", "HEAD") != before
    assert any(line.endswith("up -d --build") for line in calls)


def test_install_and_update_validate_before_compose_build():
    install = (ROOT / "deploy/install.sh").read_text()
    update = (ROOT / "deploy/update.sh").read_text()
    assert "git python3" in install
    assert install.index("--validate-only") < install.index('docker compose -f "$COMPOSE_FILE" up -d --build')
    assert update.index('PREVIOUS_HEAD="$(git rev-parse HEAD)"') < update.index('git stash push')
    assert update.index('git stash pop') < update.index('--base-ref "$PREVIOUS_HEAD"') < update.index('up -d --build')
