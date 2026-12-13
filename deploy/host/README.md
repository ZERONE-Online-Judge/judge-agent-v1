# Calibrated judge host profile

The current eight-VM deployment is documented in [PVE03.md](PVE03.md).
The AMD configuration and measurements below describe the previous host.

This profile is specific to `pve01`, dual AMD EPYC 7452, 128 logical CPUs and
12 judge VMs. It replaces the Intel-specific frequency service after the
December 2026 host replacement. Other hosts/layouts are rejected before writes.

The selected frequency is **2.0 GHz**, minimum and maximum equal, with boost
disabled only for the 48 judge hardware threads. The other 80 policies and the
global boost switch retain their previous settings. Both SMT policies of every
selected physical core are configured and verified; `related_cpus` alone does
not describe the complete frequency domain on this machine.

Each VM owns two physical cores and both of their SMT threads, four vCPUs total.
QMP vCPU 1 and 2 map to different physical cores. The existing agent settings
remain `cpuset=0-2`, quota 3 CPUs, 6 GiB, one job slot and two testcase workers.
Other VMs' vCPU, emulator and I/O thread masks do not overlap judge cores.
Guest CPUID currently reports four virtual cores without SMT; enforcement and
verification use the actual QMP-to-host thread mapping. No CPU model was changed.

## Measured selection

The same six C++ kernels, original inputs and expected outputs from the October
22 solo benchmark were compiled with GCC 14.2.0 and executed in Isolate. Each
candidate had one warmup and three timed runs per case. CPU milliseconds exclude
compilation and queue time. Python and Java kernels from November 30 provide
separate auxiliary checks; their dates and sample values remain explicit.

| Fixed frequency | Mean absolute percent error, six C++ kernels |
| --- | --- |
| 2.35 GHz | 13.12% |
| **2.0 GHz** | **7.62%** |
| 1.5 GHz | 32.74% |

Selection minimizes the equally weighted mean absolute logarithmic runtime
ratio, treating speedups and slowdowns symmetrically. The ratio of geometric
mean runtime at 2.0 GHz is 1.0134. Individual workload differences remain:
dependent arithmetic is about 13.9% slower and the branch kernel about 13.3%
faster. A single supported frequency cannot reproduce every old CPU behavior.

`calibration-20261204.json` records all candidate samples and scores.
`benchmark-cases.json` preserves source/input/output hashes. Historical data
comes from `/guides/judge-solo-benchmark-2026-10-22.json`; its CPU model text is
not independent proof of a fixed old clock. These are measured performance
comparisons, not a GHz conversion formula.

## Deployment and persistence

Install on the reviewed host:

```sh
install -m 0755 frequency_controller.py /usr/local/sbin/zoj-judge-frequency-amd.py
install -m 0644 profiles/pve01-epyc7452.json /etc/zoj-judge-frequency.json
install -m 0644 systemd/zoj-judge-frequency.service /etc/systemd/system/zoj-judge-frequency.service
```

Back up existing files first. Preserve the current VM configurations and hook
until preflight succeeds. The deployed hook path remains
`/var/lib/vz/snippets/zoj-agent-2core-20261130.py`, referenced by the existing
VM configuration. Replace its contents with `pve_hook.py` only after reviewing
the profile and verifying it against one already calibrated, running VM.

For each VM, disable new assignments in the Core admin console and wait until
active leases are zero and all slots are free. Apply and verify only that VM:

```sh
python3 /usr/local/sbin/zoj-judge-frequency-amd.py apply --vmid 116
python3 /usr/local/sbin/zoj-judge-frequency-amd.py verify --vmid 116
python3 /var/lib/vz/snippets/zoj-agent-2core-20261130.py 116 verify
```

Run a bounded offline judge check, then restore that node's previous allocation
state. Repeat for the other VMs. The profile lists all reviewed VM IDs; VM131 is
a stopped template and cannot execute with its VM132 alias.

After every node is calibrated, reload the unit and start/enable it:

```sh
systemctl daemon-reload
systemctl enable --now zoj-judge-frequency.service
python3 /usr/local/sbin/zoj-judge-frequency-amd.py verify
```

Reapplying an already correct profile performs no sysfs writes. The service is
ordered before `pve-guests.service`. The hook independently refuses guest startup
if frequency/boost or CPU exclusivity checks fail. Stop phases always pass.
VM114, VM115 and VM135 also had their memory binding aligned with CPU NUMA node
0 during this rollout; their 8 GiB capacity and other VM settings were preserved.

## Checks and recovery

```sh
python3 -m unittest discover -s deploy/host -p 'test_*.py'
```

The 27 offline tests exercise SMT/domain escapes, unsupported frequencies,
non-target policy preservation, idempotency, interrupted writes, restoration,
VM collisions and partial affinity rollback. They use temporary fixtures and
never access a real host. Production verification additionally uses QMP thread
affinity, all 128 policy snapshots, NUMA configuration, queue heartbeats and
actual offline Isolate executions on every agent.

The controller keeps private snapshots under
`/var/lib/zoj-judge-frequency-amd/`; the original snapshot is retained across
partial VM rollouts and trial frequencies. `restore --vmid 116` restores only
that drained VM's original policies. Stop/disable the persistence unit before
an intentional rollback and restore matching hook/config files together.
Host file and VM configuration backups from this migration are under
`/var/backups/zoj-judge-clock/`.

The optional `benchmark_guest.py` is frozen to the reviewed pilot image. Execute
it only on a drained guest with Docker, its matching `benchmark-cases.json`, and
an explicit frequency label. Its temporary container has no network, credentials
or production data volumes and is removed on exit. It changes no host policies.

Kernel references: [CPUFreq administration](https://docs.kernel.org/admin-guide/pm/cpufreq.html),
[6.17.13 acpi-cpufreq](https://raw.githubusercontent.com/gregkh/linux/v6.17.13/drivers/cpufreq/acpi-cpufreq.c).
