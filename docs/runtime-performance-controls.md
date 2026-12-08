# Independently qualified runtime controls

This source is an unreleased `0.4.2-dev.1` integration based on the canonical
`0.4.1` release. It does not activate a new runtime policy on any agent. The
canonical task filesystem engine/provenance, toolchain catalog, SDK images,
native flush helper, CPU pool, memory admission, measured limits and per-actor
isolation remain unchanged.

| Environment setting | Default | Isolated change |
| --- | --- | --- |
| `JUDGE_NATIVE_ROLLING_TESTCASES` | `false` | Replace the fixed-pair admission barrier with bounded rolling workers |
| `JUDGE_NATIVE_TASKFS_KERNEL_PROBES` | `false` | Read repeated live native-arena identity through kernel metadata |
| `JUDGE_NATIVE_PIDFD_WAIT` | `false` | Use event-driven exit detection for trusted file-redirected supervisors |
| `JUDGE_OBJECT_HTTP_REUSE` | `false` | Reuse bounded HTTP connections within one job only |

Every setting is independently represented in the execution fingerprint, along
with its implementation source. All sixteen combinations have distinct policy
identities. Settings and registration/heartbeats still read the single public
version source in `app/version.py`; they do not retain an old literal version.

Ordinary progress counters now coalesce to sixteen cases or half a second.
Phase transitions, first/final counts, cancellation checks and failed-upload
retries remain immediate. Per-case evidence/result reporting retains its
existing ownership and validation. This counter UX improvement does not enable
any of the four runtime controls.

## Scheduler and verifier matrix

The default scheduler retains the original fixed-pair body. The rolling opt-in
uses exactly the same worker limit. It bounds retained ordered results to twice
the worker count, preserves display-order verdicts/output budgets, stops new
admission after a known failure, and drains every in-flight actor before a
serial timeout confirmation. Reference output retains its smaller bound.

The kernel verifier is a native-only adapter installed after canonical arena
creation. Canonical setup, shared-memory setup and destructive cleanup still
delegate to the unchanged shared engine. Consequently a verifier experiment
does not require rebuilding or relabeling Editor SDK helper images.

With HTTP reuse and pidfd disabled, a future controlled experiment can compare:

| Scheduler | Live verification | Rolling flag | Kernel flag |
| --- | --- | --- | --- |
| Fixed pair | Existing utilities | `false` | `false` |
| Fixed pair | Kernel metadata | `false` | `true` |
| Rolling | Existing utilities | `true` | `false` |
| Rolling | Kernel metadata | `true` | `true` |

Keep resource masks, clocks, runtime images, fixtures and limits identical and
record CPU time independently from wall time. This separates two effects that
were combined in the earlier experimental candidate. Source/unit tests are
not VM qualification, and no sub-twenty-second latency or CPU-time equivalence
claim follows from this integration.

For HTTP origin/TLS/cancellation/byte-limit policies, see
`deploy/object-http.md`. For subprocess timeout/signal/descriptor ownership,
see `docs/native-pidfd-wait.md`. All controls require separate review and
controlled measurements before any production activation.
