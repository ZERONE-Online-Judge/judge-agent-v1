import shutil
import sys
from pathlib import Path

import pytest


@pytest.fixture
def host_runtime_for_verdict_semantics(monkeypatch):
    """Use explicit local test doubles, not claims about installed pinned tools.

    Native Isolate mocks retain catalog command paths. Only preexisting local
    verdict mechanics tests translate unavailable tools to their host peers.
    New catalog/admission tests and actual staging executors do not use this.
    """
    from app.executor import JudgeExecutor
    from app.judge_catalog import TOOLS
    original = JudgeExecutor._run_command
    replacements = {}
    for name, tool in TOOLS.items():
        if name.startswith("python") or name == "pypy3": replacement = sys.executable
        elif name.startswith("gpp"): replacement = shutil.which("g++")
        elif name.startswith("gcc"): replacement = shutil.which("gcc")
        else: continue
        replacements[tool] = replacement
    def run(self, command, *args, **kwargs):
        if self.sandbox_mode == "local" and command[0] in replacements and not Path(command[0]).exists():
            command = [replacements[command[0]], *command[1:]]
        return original(self, command, *args, **kwargs)
    monkeypatch.setattr(JudgeExecutor, "_run_command", run)
