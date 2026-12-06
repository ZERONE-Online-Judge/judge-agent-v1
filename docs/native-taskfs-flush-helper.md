# Trusted backing-file flush child

`app/taskfs_flush.c` replaces the previous isolated Python interpreter startup
inside `native_taskfs_pool._drop_backing_cache`. The child accepts one inherited
regular-file descriptor, calls `fsync(fd)` and then
`posix_fadvise(fd, 0, 0, POSIX_FADV_DONTNEED)`, and exits without output. It never
opens paths, changes credentials, selects a filesystem, or executes a command.
`fsync` retries `EINTR`, matching Python's interrupted-system-call behavior.

The supervisor still opens the verified backing inode with `O_NOFOLLOW`, compares
the opened inode to the arena receipt, retains the descriptor until completion,
and passes it with `pass_fds`. The child deadline remains 15 seconds. Before and
after the flush, the existing full arena verification and inode checks remain.
The preceding verified-inner-filesystem `sync -f`, actor/FD cleanup, fresh
invocation/shm/Isolate lifecycle, free block/inode baseline, and quarantine
behavior remain in place. DONTNEED remains a hint rather than a proof that zero
memory is resident. CPU limits, CPU accounting, pinning and concurrency do not
change.

The pinned judge-agent image compiles the C source using its existing GCC and
installs `/usr/local/libexec/zoj-taskfs-flush` plus an image-build JSON receipt.
The receipt binds source SHA256 and installed binary SHA256. The verifier checks
these hashes, root ownership, regular-file type, link count, write and set-ID
permissions, executable bits and the native 64-bit little-endian ELF machine.
Both source and binary identity enter the runtime fingerprint. Startup and each
flush fail closed if the installation is absent or differs. No Python fallback
silently changes the advertised execution identity. Images must include this
new build output before this source can be activated.

Exit codes are 0 for success, 64 for invalid arguments, 65 for an unavailable or
nonregular descriptor, 70 for fsync failure, and 71 for fadvise failure. The
supervisor treats every nonzero exit as unconfirmed flush and follows the
existing quarantine path. Diagnostics do not include paths, file contents or
credentials.

Local tests compile the actual C source and cover unlinked temporary and
read-only backing descriptors, closed/pipe/directory descriptors, silent bounded
errors, fsync EINTR, both syscall failures, exact parent FD/deadline behavior,
source/binary/ABI/permission mismatches and runtime identity changes. Live
qualification still needs identical-input baseline/candidate trials, production
resource limits, boundary/isolation/FD cleanup checks, language-profile coverage
and a recorded immutable image/source identity before any rollout.
