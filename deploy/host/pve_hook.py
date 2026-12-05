#!/usr/bin/env python3
"""Guard the reviewed ZOJ judge cores and pin each vCPU to its SMT thread.

Only post-start changes scheduler affinity, and only for the four QEMU vCPU
threads. Frequency settings belong to zoj-judge-frequency.service. A pre-start
guard also checks their actual state: Before=pve-guests.service orders units,
but does not by itself stop guest startup when the frequency service fails.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import sys


HOST = "pve01"
FIRST_CORE = {111: 5, 112: 10, 113: 15, 114: 25, 115: 30, 116: 35,
              132: 39, 133: 41, 134: 43, 135: 27, 136: 32, 137: 37}
TEMPLATE = 131
TEMPLATE_ALIAS = 132
FREQUENCIES = {1500000, 2000000, 2350000}
PHASES = {"preflight", "pre-start", "post-start", "verify",
          "pre-stop", "post-stop"}


def expand(value: str) -> set[int]:
    cpus = set()
    for part in value.replace(" ", ",").split(","):
        if not part:
            continue
        bounds = [int(v) for v in part.split("-")]
        if len(bounds) > 2 or min(bounds) < 0 or bounds[0] > bounds[-1]:
            raise ValueError(f"Invalid CPU list: {value!r}")
        cpus.update(range(bounds[0], bounds[-1] + 1))
    return cpus


class Guard:
    def __init__(self, root: Path = Path("/"), *, get_affinity=None,
                 set_affinity=None):
        # A non-/ root is solely an import-time offline test fixture. The
        # installed command-line hook never exposes a root override.
        self.root = root
        self.cpu = root / "sys/devices/system/cpu"
        self.config_path = root / "etc/zoj-judge-frequency.json"
        self.config_bytes = self.config_path.read_bytes()
        self.config = json.loads(self.config_bytes)
        self.get_affinity = get_affinity or os.sched_getaffinity
        self.set_affinity = set_affinity or os.sched_setaffinity
        self.maps: dict[int, dict[int, int]] = {}
        self.groups: dict[int, set[int]] = {}
        self.all_judge_cpus: set[int] = set()
        self.frequency = self.config.get("frequency_khz")

    def config_for(self, vmid: int) -> dict[str, str]:
        path = self.root / f"etc/pve/qemu-server/{vmid}.conf"
        result = {}
        for line in path.read_text().splitlines():
            # Snapshot/PENDING sections do not describe the live VM layout.
            if line.startswith("["):
                break
            if not line or line.lstrip().startswith("#") or ": " not in line:
                continue
            key, value = line.split(": ", 1)
            if key in result:
                raise ValueError(f"Duplicate VM {vmid} configuration key {key}")
            result[key] = value
        return result

    def pid_for(self, vmid: int) -> int | None:
        path = self.root / f"run/qemu-server/{vmid}.pid"
        if not path.exists():
            return None
        pid = int(path.read_text().strip())
        proc = self.root / f"proc/{pid}"
        if pid < 1 or not proc.exists():
            return None
        args = (proc / "cmdline").read_bytes().split(b"\0")
        if b"-id" not in args or args[args.index(b"-id") + 1] != str(vmid).encode():
            raise RuntimeError(f"PID file for VM {vmid} does not identify its QEMU process")
        return pid

    def topology(self, first: int) -> dict[int, int]:
        pairs, physical = {}, set()
        for cpu in (first, first + 1):
            path = self.cpu / f"cpu{cpu}/topology"
            pair = expand((path / "thread_siblings_list").read_text())
            if len(pair) != 2 or cpu not in pair or not pair <= set(range(128)):
                raise ValueError(f"Unexpected SMT siblings on CPU {cpu}: {sorted(pair)}")
            physical.add(((path / "physical_package_id").read_text().strip(),
                          (path / "core_id").read_text().strip()))
            other = next(iter(pair - {cpu}))
            if expand((self.cpu / f"cpu{other}/topology/thread_siblings_list").read_text()) != pair:
                raise ValueError(f"Asymmetric SMT topology for CPU {cpu}")
            pairs[cpu] = other
        if len(physical) != 2 or pairs[first] == first + 1:
            raise ValueError("A judge VM must own two separate physical cores")
        # Guest 1/2 are testcase CPUs; guest 0 is the reserved agent CPU.
        return {0: pairs[first + 1], 1: first + 1,
                2: first, 3: pairs[first]}

    def validate(self, vmid: int) -> None:
        host = (socket.gethostname().split(".")[0] if self.root == Path("/")
                else (self.root / "etc/hostname").read_text().strip())
        if host != HOST or self.config.get("hostname") != HOST:
            raise ValueError("This reviewed CPU layout is specific to pve01")
        models = {line.split(":", 1)[1].strip()
                  for line in (self.root / "proc/cpuinfo").read_text().splitlines()
                  if line.startswith("model name")}
        if (not models or any("AMD EPYC 7452" not in model for model in models)
                or self.config.get("cpu_model_contains") != "AMD EPYC 7452"):
            raise ValueError("Unexpected CPU model; review the judge layout before startup")
        if (expand((self.cpu / "online").read_text()) != set(range(128))
                or self.config.get("online_cpus") != "0-127"):
            raise ValueError("Expected the reviewed 128 online hardware threads")
        if (type(self.frequency) is not int or self.frequency not in FREQUENCIES
                or self.config.get("vm_first_cores") !=
                {str(k): v for k, v in FIRST_CORE.items()}):
            raise ValueError("Unreviewed frequency or VM/core configuration")
        if vmid not in FIRST_CORE and vmid != TEMPLATE:
            raise ValueError(f"Unexpected judge VM {vmid}")

        for number, first in FIRST_CORE.items():
            wanted = self.topology(first)
            group = set(wanted.values())
            if len(group) != 4 or group & self.all_judge_cpus:
                raise ValueError("Judge VM CPU groups must be disjoint SMT pairs")
            conf = self.config_for(number)
            if (conf.get("template") == "1" or conf.get("cores") != "4"
                    or conf.get("sockets", "1") != "1"
                    or conf.get("vcpus", "4") != "4"
                    or expand(conf.get("affinity", "")) != group):
                raise ValueError(f"VM {number} must keep its reviewed four-thread affinity")
            self.maps[number], self.groups[number] = wanted, group
            self.all_judge_cpus.update(group)
        if len(self.all_judge_cpus) != 48:
            raise ValueError("Expected exactly 48 dedicated judge hardware threads")

        for path in sorted((self.root / "etc/pve/qemu-server").glob("[0-9]*.conf")):
            number = int(path.stem)
            if number in FIRST_CORE:
                continue
            conf = self.config_for(number)
            if conf.get("template") == "1":
                if self.pid_for(number) is not None:
                    raise ValueError(f"Template VM {number} must not run on reserved judge cores")
                if number == TEMPLATE and expand(conf.get("affinity", "")) != self.groups[TEMPLATE_ALIAS]:
                    raise ValueError("Template VM 131 no longer matches its reviewed VM 132 alias")
                continue
            affinity = expand(conf.get("affinity", ""))
            if not affinity or not affinity <= set(range(128)):
                raise ValueError(f"Non-judge VM {number} has unrestricted/unreviewed CPU affinity")
            if affinity & self.all_judge_cpus:
                raise ValueError(f"Non-judge VM {number} overlaps reserved judge SMT threads")
        if vmid == TEMPLATE:
            conf = self.config_for(TEMPLATE)
            if conf.get("template") != "1" or self.pid_for(TEMPLATE) is not None:
                raise ValueError("VM 131 is only an inactive template, not an approved execution node")
        self.assert_config_unchanged()

    def assert_config_unchanged(self) -> None:
        if self.config_path.read_bytes() != self.config_bytes:
            raise RuntimeError("Frequency configuration changed during the hook; retry after calibration")

    def verify_frequency(self, vmid: int) -> None:
        for cpu in sorted(self.groups[vmid]):
            path = self.cpu / f"cpu{cpu}/cpufreq"
            pair = expand((self.cpu / f"cpu{cpu}/topology/thread_siblings_list").read_text())
            related = expand((path / "related_cpus").read_text())
            if (cpu not in related or not related <= self.groups[vmid]
                    or expand((path / "freqdomain_cpus").read_text()) != pair
                    or (path / "scaling_driver").read_text().strip() != "acpi-cpufreq"):
                raise ValueError(f"CPU {cpu} has an unsafe frequency policy/domain")
            available = {int(v) for v in (path / "scaling_available_frequencies").read_text().split()}
            actual = {k: (path / k).read_text().strip()
                      for k in ("scaling_min_freq", "scaling_max_freq", "boost")}
            if (self.frequency not in available or actual !=
                    {"scaling_min_freq": str(self.frequency),
                     "scaling_max_freq": str(self.frequency), "boost": "0"}):
                raise RuntimeError(f"CPU {cpu} is not fixed at {self.frequency} kHz with boost off: {actual}. "
                                   "Inspect zoj-judge-frequency.service before starting judge VMs")

    def qmp_cpus(self, vmid: int, pid: int) -> dict[int, int]:
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(8)
            conn.connect(str(self.root / f"run/qemu-server/{vmid}.qmp"))
            with conn.makefile("rwb") as stream:
                json.loads(stream.readline())

                def command(name):
                    stream.write((json.dumps({"execute": name}) + "\n").encode())
                    stream.flush()
                    while line := stream.readline():
                        reply = json.loads(line)
                        if "error" in reply:
                            raise RuntimeError(reply["error"]["desc"])
                        if "return" in reply:
                            return reply["return"]
                    raise RuntimeError("QMP closed before replying")

                command("qmp_capabilities")
                rows = command("query-cpus-fast")
                wanted = {int(row["cpu-index"]): int(row["thread-id"]) for row in rows}
                if len(rows) != 4 or set(wanted) != set(range(4)) or len(set(wanted.values())) != 4:
                    raise RuntimeError("Expected exactly four distinct QEMU vCPU threads")
                if any(not (self.root / f"proc/{pid}/task/{tid}").is_dir()
                       for tid in wanted.values()):
                    raise RuntimeError("QMP returned a vCPU outside this VM's QEMU process")
                return wanted

    def verify_thread_scope(self, vmid: int, pid: int) -> None:
        allowed = self.groups[vmid]
        for path in (self.root / f"proc/{pid}/task").iterdir():
            try:
                actual = set(self.get_affinity(int(path.name)))
            except (FileNotFoundError, ProcessLookupError):
                continue  # A short-lived worker can finish during inspection.
            if not actual or not actual <= allowed:
                raise RuntimeError(f"VM {vmid} QEMU thread {path.name} can leave its four hardware threads")

    def check(self, vmid: int, *, pin: bool) -> dict[int, list[int]]:
        self.verify_frequency(vmid)
        pid = self.pid_for(vmid)
        if pid is None:
            raise RuntimeError(f"Judge VM {vmid} is not running")
        threads = self.qmp_cpus(vmid, pid)
        self.verify_thread_scope(vmid, pid)
        previous = {tid: set(self.get_affinity(tid)) for tid in threads.values()}
        changed = []
        try:
            if pin:
                for index, tid in threads.items():
                    changed.append(tid)
                    self.set_affinity(tid, {self.maps[vmid][index]})
            actual = {index: sorted(self.get_affinity(tid)) for index, tid in threads.items()}
            if actual != {index: [cpu] for index, cpu in self.maps[vmid].items()}:
                raise RuntimeError(f"Unexpected VM {vmid} vCPU affinity: {actual}")
            self.verify_thread_scope(vmid, pid)
            self.verify_frequency(vmid)
            self.assert_config_unchanged()
            return actual
        except BaseException:
            for tid in reversed(changed):
                try:
                    self.set_affinity(tid, previous[tid])
                except ProcessLookupError:
                    pass
            raise

    def run(self, vmid: int, phase: str) -> None:
        self.validate(vmid)
        if vmid == TEMPLATE:
            if phase != "preflight":
                raise ValueError("VM 131 is an inactive template; use an approved clone VM ID")
            print("VM 131: inactive template alias verified; execution is disabled")
        elif phase == "preflight":
            print(f"VM {vmid} reviewed target: {self.maps[vmid]}; frequency target {self.frequency} kHz")
        elif phase == "pre-start":
            self.verify_frequency(vmid)
            self.assert_config_unchanged()
            print(f"VM {vmid}: frequency/SMT guard passed before startup")
        elif phase in {"post-start", "verify"}:
            actual = self.check(vmid, pin=phase == "post-start")
            print(f"VM {vmid} vCPU→host CPU: {actual}; {self.frequency} kHz, per-policy boost off")


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2 or args[1] not in PHASES:
        print("Usage: pve_hook.py VMID preflight|pre-start|post-start|verify|pre-stop|post-stop", file=sys.stderr)
        return 2
    if args[1] in {"pre-stop", "post-stop"}:
        return 0  # A broken guard must never prevent a guest from stopping.
    try:
        vmid = int(args[0])
        Guard().run(vmid, args[1])
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, IndexError) as error:
        print(f"ZOJ judge CPU guard refused VM {args[0]} ({args[1]}): {error}. "
              "Inspect zoj-judge-frequency.service and /etc/zoj-judge-frequency.json.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
