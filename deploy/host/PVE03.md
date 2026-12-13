# Current dedicated judge host: pve03

The December 14, 2026 layout has eight judge VMs on the dual E5-2698 v4
host. Each VM owns four physical cores and both SMT siblings: eight vCPUs,
14 GiB fixed RAM, and CPU/memory binding to one NUMA node. Four VMs use
each socket. Host services use the eight remaining physical cores.

`profiles/pve03-e52698v4.json` records the reviewed allocation. The host hook
checks all eight VM configurations before startup, sets both sibling policies
to 2.2 GHz, disables Intel turbo, and uses QMP thread IDs to pin each vCPU.
Guest adjacent CPU IDs are real host SMT siblings. Guest CPU0/1 share the
control core; guest CPU2/4/6 use three different physical cores for testcases.

The agent container permits CPU0/2/4/6 with a four-CPU quota, 12 GiB memory,
one submission slot and three testcase workers. A separate workload slice
keeps Docker, containerd and sandboxes outside the guest OS service slice;
Docker must see all eight vCPUs when validating container quotas. Ordinary guest
services use CPU0/1. This does not promise elimination of kernel/IRQ or shared
cache interference. Extra SMT threads do not double testcase concurrency.

Agent 0.4.5 removes the Editor tool pool's CPU-number-3 ceiling so its existing
four leases can use CPU0/2/4/6. The same source version is used in the runtime
image, labels, registration and execution revision. Language profiles, limits
and historical verdicts are unchanged.

VMs 134–137 are retired. VM190 is a stopped linked-clone template, not an
execution node. pve01 hosts the application services with unrestricted VM
CPU affinity and normal host frequency/boost policies. The old AMD profile
and its calibration results remain historical records, not pve03 settings.
