# Worker resource admission

Native Isolate boxes and Editor Docker containers can be outside the agent's
6 GiB cgroup. CPU slots alone therefore do not bound total guest memory.

The shared `memory-leases` pool reserves memory before a CPU lease. Its ceiling
is guest `MemTotal - 2048 MiB`, rounded down to 64 MiB units. Optional
`JUDGE_MEMORY_BUDGET_MB` may lower that ceiling. Requests larger than the entire
pool fail immediately with `resource_capacity_unavailable`; they never wait
forever, reduce the user's memory limit, or manufacture a compile-error/MLE.

The pool uses all-or-nothing flock reservations. A waiting stage releases any
partial acquisition, checks cancellation, and retries. Kernel locks disappear
when a worker process exits, without PID namespace assumptions. Nested stages
reuse an existing reservation only when it already covers the requested size.

Compilation reserves its 2048 MiB sandbox plus supervisor headroom. Each native
case accounts for its effective language memory limit, checker memory, and
conservative input/expected/stdout/stderr/Unicode-comparison buffers. Inline
strings use their actual Python storage size. URL-backed files first stream to
private disk spools outside the participant mount; incremental decoding measures
their actual character count and Unicode storage width before memory admission.
The 128 MiB per-file bound and cancellation checks apply during spooling. Large combinations may
run serially or require a larger worker. Hard execution limits stay unchanged.

Editor wire archives download in chunks to a private unlinked temporary file.
A bounded ZIP manifest permits estimating the whole decode/child/result stage
before unpacking. The reservation includes the actual child Docker hard limit
and parent parsing buffers. Input JSON is streamed to a private spool, and
parent base64 inputs are released before child execution and result decoding.

For an isolated staging container, `/proc/meminfo` can describe the larger VM
while its private cgroup contains both supervisor and Isolate boxes. Set
`JUDGE_MEMORY_BUDGET_MB` explicitly below that container's hard memory limit;
for an 8 GiB staging root, use 6144. Production sibling cgroups and the private
staging topology must not be treated as the same budget boundary.

The content-addressed native checker cache is separately bounded: default
2 GiB, 256 entries and seven idle days. Configure
`JUDGE_CHECKER_CACHE_MAX_BYTES`, `JUDGE_CHECKER_CACHE_MAX_ENTRIES` and
`JUDGE_CHECKER_CACHE_IDLE_SECONDS`. A shared build/copy lease prevents GC races;
locked builds are skipped. Active compiler workspaces can temporarily consume
additional space beyond the published-cache budget.

The agent Compose definition rotates Docker stdout/stderr logs at 10 MiB and
keeps three files. This bounds verbose testcase logs independently of job and
checker-cache cleanup. Existing containers acquire this policy on recreation;
old logs are not manually truncated or removed by application startup.
Docker's init process also reaps orphaned descendants, so a compiler helper
that outlives its direct parent cannot accumulate zombies in the long-lived
agent PID namespace. This complements sandbox termination and workspace GC.

Per-file output limits and prompt case cleanup do not enforce aggregate disk
bytes or inode quotas. The current ext4 work bind and Docker overlay do not
have active user quotas. A hard aggregate policy requires a quota-enabled
workspace filesystem; changing scratch storage to tmpfs would also change
memory accounting and is not an equivalent silent replacement.

Raw testcase input, expected output and participant output round-trip invalid
UTF-8 through surrogateescape internally. Custom checkers receive original
bytes. Only bounded display diagnostics replace undecodable characters. The
existing BOM/NBSP input normalization policy is retained.

If removal of an owned Editor container cannot be confirmed, the worker is
quarantined before releasing its stage reservation. New memory/CPU work is
blocked, the agent stops claiming, and the existing Core lease-expiry/retry
policy owns reassignment. No participant verdict is inferred from Docker
health. Local CLI and workspace cleanup still run when Docker removal fails.
A restarted agent must confirm its owned-container inventory and cleanup
before registration; it cannot clear quarantine by continuing the same loop.

Go commands use the root-owned `/opt/zoj/toolchains/go-config` XDG config home.
The image creates its telemetry mode with the official `go telemetry off`
command. Runtime attestation requires a readable regular off-mode file before
version probing. This prevents the ordinary tool probes from starting Go's
telemetry sidecar without changing compiler versions or invocation flags.
