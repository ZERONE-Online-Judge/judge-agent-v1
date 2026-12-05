#!/usr/bin/env python3
"""Pin only the ZOJ AMD judge CPU policies, including both SMT threads.

No writes are made to the global boost switch or legacy cpb interface. Bounds
and boost state of every unrelated policy are compared before/after each apply.
Use --root only for an offline sysfs fixture, never a running host mount.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import signal
import socket
import time


FIRST_CORES = {111: 5, 112: 10, 113: 15, 114: 25, 115: 30, 116: 35,
               132: 39, 133: 41, 134: 43, 135: 27, 136: 32, 137: 37}
DEFAULT_CONFIG = {"hostname": "pve01", "cpu_model_contains": "AMD EPYC 7452",
                  "online_cpus": "0-127", "frequency_khz": 2000000,
                  "vm_first_cores": {str(k): v for k, v in FIRST_CORES.items()}}
MUTABLE = ("scaling_min_freq", "scaling_max_freq", "scaling_governor", "boost")
FIELDS = MUTABLE + ("scaling_driver", "related_cpus", "freqdomain_cpus",
                    "cpuinfo_min_freq", "cpuinfo_max_freq",
                    "scaling_available_frequencies")


def expand(value: str) -> set[int]:
    result = set()
    for part in value.replace(" ", ",").split(","):
        if part:
            ends = list(map(int, part.split("-")))
            result.update(range(ends[0], ends[-1] + 1))
    return result


def atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + ".new")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as output:
        json.dump(value, output, indent=2, sort_keys=True)
        output.write("\n")
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(path)
    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


class Controller:
    def __init__(self, root: Path, config: dict, state: Path, vmids: list[int] | None = None):
        self.root, self.config, self.state = root, config, state
        self.base = root / "sys/devices/system/cpu"
        self.targets: set[int] = set()
        self.policies: list[Path] = []
        self.target_policies: list[Path] = []
        self.identity: dict = {}
        self.vmids = sorted(set(vmids if vmids is not None else FIRST_CORES))

    def read(self, policy: Path, key: str) -> str:
        return (policy / key).read_text().strip()

    def write(self, policy: Path, key: str, value: str | int) -> None:
        (policy / key).write_text(str(value))

    def snapshot(self) -> dict:
        return {"global_boost": (self.base / "cpufreq/boost").read_text().strip(),
                "policies": {p.name: {k: self.read(p, k) for k in FIELDS}
                             for p in self.policies}}

    def validate(self, frequency: int) -> None:
        conf = self.config
        hostname = (socket.gethostname().split(".")[0] if self.root == Path("/")
                    else (self.root / "etc/hostname").read_text().strip())
        if hostname != conf["hostname"] or conf["hostname"] != "pve01":
            raise ValueError("Unexpected host; refusing a topology-specific change")
        info = (self.root / "proc/cpuinfo").read_text()
        models = {x.split(":", 1)[1].strip() for x in info.splitlines()
                  if x.startswith("model name")}
        if not models or any(conf["cpu_model_contains"] not in m for m in models):
            raise ValueError("Unexpected CPU model")
        if conf["cpu_model_contains"] != "AMD EPYC 7452":
            raise ValueError("Only the reviewed EPYC 7452 topology is supported")
        online = (self.base / "online").read_text().strip()
        if expand(online) != set(range(128)) or conf["online_cpus"] != "0-127":
            raise ValueError("Unexpected online CPU set")
        starts = {int(k): int(v) for k, v in conf["vm_first_cores"].items()}
        if starts != FIRST_CORES:
            raise ValueError("Unreviewed VM/core assignment")
        if not self.vmids or any(v not in starts for v in self.vmids):
            raise ValueError("Only reviewed judge VM IDs may be selected")
        targets, groups = set(), {}
        for vm, first in sorted(starts.items()):
            group, physical = set(), set()
            for cpu in (first, first + 1):
                topology = self.base / f"cpu{cpu}/topology"
                pair = expand((topology / "thread_siblings_list").read_text())
                if pair != {cpu, cpu + 64}:
                    raise ValueError(f"Unexpected SMT topology on CPU {cpu}")
                physical.add(((topology / "physical_package_id").read_text().strip(),
                              (topology / "core_id").read_text().strip()))
                group.update(pair)
            if len(physical) != 2 or targets & group:
                raise ValueError("Judge VMs must use disjoint physical cores")
            targets.update(group)
            groups[str(vm)] = sorted(group)
        if len(targets) != 48:
            raise ValueError("Expected exactly 48 judge hardware threads")
        self.targets = set().union(*(set(groups[str(v)]) for v in self.vmids))
        targets = self.targets
        self.policies = sorted((self.base / "cpufreq").glob("policy[0-9]*"))
        covered, selected = set(), []
        for policy in self.policies:
            related = expand(self.read(policy, "related_cpus"))
            domain = expand(self.read(policy, "freqdomain_cpus"))
            if (related | domain) & targets and not (related | domain) <= targets:
                raise ValueError(f"Policy {policy.name} overlaps non-judge CPUs")
            if not related & targets:
                continue
            if self.read(policy, "scaling_driver") != "acpi-cpufreq":
                raise ValueError("Expected acpi-cpufreq with per-policy boost support")
            for cpu in related:
                pair = expand((self.base / f"cpu{cpu}/topology/thread_siblings_list").read_text())
                if domain != pair or cpu not in pair or len(pair) != 2:
                    raise ValueError(f"Unsafe frequency domain on {policy.name}")
                if (self.base / f"cpu{cpu}/cpufreq").resolve() != policy.resolve():
                    raise ValueError(f"CPU {cpu} policy link does not match related_cpus")
            if covered & related:
                raise ValueError("Overlapping cpufreq policy ownership")
            covered.update(related)
            available = {int(x) for x in self.read(policy, "scaling_available_frequencies").split()}
            if frequency not in available:
                raise ValueError(f"Unsupported frequency {frequency} on {policy.name}")
            if self.read(policy, "boost") not in {"0", "1"}:
                raise ValueError("Per-policy boost control is unavailable")
            selected.append(policy)
        if covered != targets:
            raise ValueError("Not all judge CPU policies were found")
        self.target_policies = selected
        self.identity = {"hostname": hostname, "models": sorted(models),
                         "online": sorted(expand(online)), "vm_groups": groups,
                         "policy_domains": {p.name: [self.read(p, "related_cpus"),
                                                       self.read(p, "freqdomain_cpus")]
                                            for p in self.policies}}

    def record(self, snapshot: dict) -> dict:
        return {"schema": 1, "created_utc": datetime.now(timezone.utc).isoformat(),
                "identity": self.identity, "snapshot": snapshot}

    @contextmanager
    def lock(self):
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.state / "controller.lock", os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def bounds(self, policy: Path, low: str | int, high: str | int) -> None:
        if (self.read(policy, "scaling_min_freq") == str(low) and
                self.read(policy, "scaling_max_freq") == str(high)):
            return
        self.write(policy, "scaling_min_freq", self.read(policy, "cpuinfo_min_freq"))
        self.write(policy, "scaling_max_freq", high)
        self.write(policy, "scaling_min_freq", low)

    def restore_targets(self, snapshot: dict) -> None:
        for policy in self.target_policies:
            self.write(policy, "boost", snapshot["policies"][policy.name]["boost"])
        for policy in self.target_policies:
            previous = snapshot["policies"][policy.name]
            self.bounds(policy, previous["scaling_min_freq"], previous["scaling_max_freq"])

    def verify(self, frequency: int, before: dict | None = None) -> dict:
        current = self.snapshot()
        for p in self.target_policies:
            row = current["policies"][p.name]
            if any(row[k] != str(frequency) for k in ("scaling_min_freq", "scaling_max_freq")) or row["boost"] != "0":
                raise RuntimeError(f"Frequency/boost verification failed on {p.name}")
        if before is not None:
            selected = {p.name for p in self.target_policies}
            if current["global_boost"] != before["global_boost"]:
                raise RuntimeError("The global boost switch changed during the operation")
            for name, previous in before["policies"].items():
                if name not in selected and current["policies"][name] != previous:
                    raise RuntimeError(f"Unrelated policy {name} changed during the operation")
                if name in selected and current["policies"][name]["scaling_governor"] != previous["scaling_governor"]:
                    raise RuntimeError(f"Governor changed concurrently on {name}")
        return {"frequency_khz": frequency, "judge_threads": len(self.targets),
                "judge_policies": len(self.target_policies), "per_policy_boost": 0,
                "global_boost": current["global_boost"], "vm_ids": self.vmids,
                "verified": True}

    def apply(self, frequency: int) -> dict:
        with self.lock():
            before = self.snapshot()
            original = self.state / "original.json"
            if original.exists():
                if json.loads(original.read_text())["identity"] != self.identity:
                    raise RuntimeError("Saved backup belongs to a different host/topology")
            else:
                atomic_json(original, self.record(before))
            operation = self.state / f"apply-{time.time_ns()}.json"
            atomic_json(operation, self.record(before))
            if self.snapshot() != before:
                raise RuntimeError("CPU policy changed concurrently before the first write")
            try:
                for p in self.target_policies:
                    if self.read(p, "boost") != "0":
                        self.write(p, "boost", "0")
                for p in self.target_policies:
                    self.bounds(p, frequency, frequency)
                return {**self.verify(frequency, before), "operation_backup": str(operation),
                        "original_backup": str(original)}
            except BaseException as failure:
                try:
                    self.restore_targets(before)
                    current = self.snapshot()
                    if any(current["policies"][p.name] != before["policies"][p.name]
                           for p in self.target_policies):
                        raise RuntimeError("Rollback did not restore judge policies")
                except BaseException as rollback:
                    raise RuntimeError(f"Apply failed and rollback failed; use {operation}: {rollback}") from failure
                raise

    def restore(self) -> dict:
        with self.lock():
            saved = json.loads((self.state / "original.json").read_text())
            if saved["identity"] != self.identity:
                raise RuntimeError("Saved backup belongs to a different host/topology")
            before = self.snapshot()
            operation = self.state / f"restore-{time.time_ns()}.json"
            atomic_json(operation, self.record(before))
            if self.snapshot() != before:
                raise RuntimeError("CPU policy changed concurrently before restoration")
            try:
                self.restore_targets(saved["snapshot"])
                current = self.snapshot()
                selected = {p.name for p in self.target_policies}
                if any(current["policies"][p.name] != saved["snapshot"]["policies"][p.name]
                       for p in self.target_policies):
                    raise RuntimeError("Original judge policy verification failed")
                if current["global_boost"] != before["global_boost"] or any(
                        row != before["policies"][name] for name, row in current["policies"].items()
                        if name not in selected):
                    raise RuntimeError("An unrelated policy changed during restoration")
                return {"restored": True, "judge_threads": len(self.targets),
                        "vm_ids": self.vmids, "operation_backup": str(operation)}
            except BaseException:
                self.restore_targets(before)
                raise


def main() -> None:
    def interrupted(_signum, _frame):
        raise InterruptedError("Controller interrupted; restoring this operation's judge policies")

    signal.signal(signal.SIGTERM, interrupted)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("status", "apply", "verify", "restore"))
    parser.add_argument("--root", type=Path, default=Path("/"))
    parser.add_argument("--config", type=Path)
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--frequency-khz", type=int)
    parser.add_argument("--vmid", type=int, action="append",
                        help="Limit this operation to one reviewed VM; repeat for a subset")
    args = parser.parse_args()
    root = args.root.resolve()
    conf_path = args.config or root / "etc/zoj-judge-frequency.json"
    if args.mode in {"apply", "restore"} and root == Path("/") and os.geteuid() != 0:
        parser.error("Root privileges are required for host policy changes")
    if conf_path.exists():
        conf = json.loads(conf_path.read_text())
    elif args.mode == "status":
        conf = DEFAULT_CONFIG
    else:
        parser.error(f"Missing reviewed configuration: {conf_path}")
    frequency = args.frequency_khz or int(conf["frequency_khz"])
    controller = Controller(root, conf, args.state_dir or root / "var/lib/zoj-judge-frequency-amd", args.vmid)
    controller.validate(frequency)
    if args.mode == "apply":
        result = controller.apply(frequency)
    elif args.mode == "verify":
        result = controller.verify(frequency)
    elif args.mode == "restore":
        result = controller.restore()
    else:
        values = controller.snapshot()
        selected = {p.name: values["policies"][p.name] for p in controller.target_policies}
        result = {"hostname": controller.identity["hostname"], "judge_threads": len(controller.targets),
                  "global_boost": values["global_boost"], "requested_khz": frequency,
                  "vm_ids": controller.vmids, "target_policies": selected}
    print(json.dumps({"mode": args.mode, **result}, sort_keys=True))


if __name__ == "__main__":
    main()
