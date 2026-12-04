# ZOJ catalog runtime policy

Agent 0.4.0 executes the immutable `boj-2026-12-v1` language catalog.
`app/judge_catalog.py` is generated from the Core canonical catalog. Its full
SHA-256 digest covers the 22 language profiles, compiler/run arguments,
resource corrections and verified toolchain lock. Do not edit generated files.

Each new native job pins `catalog_id`, `catalog_digest` and its language's
`runtime_profile_id`. Editor opaque tasks pin the same catalog and an internal
runtime/renderer bundle profile; each compiled Program also records its
language profile and full catalog digest. The Core queue atomically matches
these fields to a registered node's verified profiles before assigning work.
A legacy or partial catalog identity cannot silently select a new runtime.
Historical Contest/Problems records retain their source, IDs and verdicts.
They must not be replayed on these replacement toolchains.

Compiler/runtime versions and commands follow the canonical BOJ profiles.
Additional version options and the approved Kotlin OpenJDK8 substitution are
explicit profile metadata. C/C++ use the selected GNU standard and pinned GCC;
Java8 uses JDK16 `--release 8`, while Java17/21/25 use their corresponding JDK.
PyPy implements Python3.10 rather than pretending to be CPython3.11.
JavaScript has no compilation phase. CPython/PyPy preserve the official
`py_compile.compile` command but additionally require its actual bytecode;
its zero exit status alone cannot turn a syntax error into successful prepare.
TypeScript resolves the pinned offline Node type packages during compilation.
C# publishes a self-contained .NET6.0.1 directory, using an offline NuGet feed,
C#10, console implicit imports and nullable defaults. Network restore is off.
Its shared compiler server and diagnostic IPC are disabled in the sandbox;
the same SDK/compiler arguments, code generation and globalization remain.
Go uses the official GOCACHEPROG protocol with a job-private cache helper,
whose bytes and sandbox-readable installation are verified before registration.
This avoids inode locks without relaxing Isolate's syscall restrictions.
Rust/Go compilers can read the public system-linker alternatives directory;
ordinary submitted binaries do not receive that extra mount.

The approved JVM exception is dynamic heap sizing for the sandbox's complete
memory budget. UTF-8, SerialGC, `ActiveProcessorCount=1` and `Xss512m` apply.
Xmx is the budget minus `min(ceil(budget/2),max(64,ceil(budget/4)))`; Xms is
`min(32,Xmx)`, in MiB. Compiler JVM flags use the separate 2GiB compile budget.
Heap is not an additional allowance: JVM code, metadata and stacks count too.

Canonical TIME/MEMORY formulas apply to all active languages. Explicit case
limits and language overrides preserve their precedence. Displayed CPU time
is never divided by a correction. Each testcase uses a fresh process; startup,
JIT and GC count, while compilation, checker work and queue waiting do not.
Native Isolate still has its separately documented 16MiB effective floor.

Compilation, checkers, solutions and Editor calls use the existing CPU lease
pool. Isolate per-box cgroup cpusets and Docker cpusets restrict each call to
one CPU. Lease acquisition occurs before measured execution. CPU leases do
not themselves isolate the VM from other VMs on its physical host.

User upload/output limits are unchanged. Trusted compiler artifacts remain
32MiB per file; only the self-contained C# artifact directory permits 128MiB
in total. Profile, source, resources, entrypoint and catalog identity invalidate
program caches. Actual tool versions and executor sources also contribute to
the node execution revision. Images use `catalog-<digest-prefix>` tags and
resolve to immutable image IDs; the renderer's trusted image role is separate.

Before cutover, pass unit/API checks and synthetic actual-runtime verdict,
artifact transfer and sandbox-isolation checks. Drain nodes before replacing
images, preserve credentials/resource limits, verify registration, then restore
routing. Keep prior images and private Compose snapshots for rollback.
