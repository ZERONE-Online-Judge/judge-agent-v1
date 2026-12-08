"""Keep independently qualified runtime policies identifiable and default-off."""
from dataclasses import replace
import itertools
import json
import os
import subprocess
import sys

from app import runtime_policy, settings as settings_module, taskfs_flush


def test_unconfigured_runtime_optimizations_are_all_disabled():
    environment = {key: value for key, value in os.environ.items() if key not in {
        "JUDGE_NATIVE_TASKFS_KERNEL_PROBES", "JUDGE_NATIVE_PIDFD_WAIT",
        "JUDGE_NATIVE_ROLLING_TESTCASES", "JUDGE_NATIVE_FILE_IO", "JUDGE_OBJECT_HTTP_REUSE"}}
    code = """import json,os
from app.settings import settings
from app.version import AGENT_VERSION
print(json.dumps([settings.native_taskfs_kernel_probes,settings.native_pidfd_wait,
settings.native_rolling_testcases,settings.native_file_io,os.getenv('JUDGE_OBJECT_HTTP_REUSE','false').lower()=='true',
settings.agent_version==AGENT_VERSION]))"""
    result = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True,
                            text=True, check=True, timeout=5, env=environment)
    assert json.loads(result.stdout) == [False, False, False, False, False, True]


def test_each_independent_runtime_policy_has_a_distinct_fingerprint(monkeypatch):
    # No installed compiler versions are being qualified by this unit test.
    monkeypatch.setattr(runtime_policy, "verify_go_cache_helper", lambda: None)
    monkeypatch.setattr(runtime_policy, "verify_go_telemetry_config", lambda: None)
    monkeypatch.setattr(taskfs_flush, "verify_flush_helper", lambda: {"binary_sha256": "fixed"})
    monkeypatch.setattr(runtime_policy, "TOOLS", {})
    original = settings_module.settings
    fingerprints = {}
    for kernel, pidfd, rolling, http, file_io in itertools.product([False, True], repeat=5):
        monkeypatch.setattr(settings_module, "settings", replace(original,
            native_taskfs_kernel_probes=kernel, native_pidfd_wait=pidfd,
            native_rolling_testcases=rolling,native_file_io=file_io))
        monkeypatch.setenv("JUDGE_OBJECT_HTTP_REUSE", str(http).lower())
        fingerprints[kernel, pidfd, rolling, http, file_io] = runtime_policy.runtime_fingerprint()
    assert len(set(fingerprints.values())) == 32
