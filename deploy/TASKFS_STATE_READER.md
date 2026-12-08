# Canonical taskFS state reader (dev.27)

Native and Editor use the same canonical `TaskFilesystem.from_state` reader.
The v1 writer publishes each private `state.json` with `os.replace`. Concurrent
readers can therefore see an unlinked old inode between path metadata and the
subsequent open. A local regular-file reproduction confirmed that the old
inode can have `st_nlink == 0` while its replacement remains private and valid.
The Source24 guest failure's individual metadata fields were not recorded;
this reproduction does not prove which field failed in that particular run.

The reader now pins the private control directory and opens `state.json`
relative to it with `O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC`. It reads at most
4097 bytes and compares the file descriptor before and after the read with
the current non-followed directory entry and the same private directory.
Only one stable, owned, regular, mode-0600, linked inode of at most 4096 bytes
can reach UTF-8 JSON parsing and the unchanged v1 or v2 schema validation.
In-place content or metadata mutation is rejected.

An inode with zero links is never adopted. Any zero-link observation with
otherwise private, regular and bounded attributes discards that round. A new
attempt must reopen and reread; it may succeed only with all snapshots linked
and stable. A new device/inode is not required merely to discard a zero-link
snapshot. Missing paths, unsafe attributes, directory replacement, descriptor
identity drift, I/O failures and ambiguous close still fail immediately. No
missing reservation is silently skipped or reduced.

There are at most eight attempts. Only after a zero-link round, the next attempt
yields with `time.sleep(0)` after the state FD has closed, at most seven times.
The directory FD stays pinned for the bounded reader lifetime. Retry admission
is checked against 100ms from the first zero-link observation, before and after
each yield. This is not a hard deadline for filesystem syscalls or scheduler
delays; natural scheduling can exhaust that budget and cause a typed failure.
Nonzero inode-replacement rounds retain their existing bounded retry behavior.

The final directory-entry stat can itself return unlinked metadata. Source26
required another lookup to prove a different inode before retrying, and its
guest trial failed that proof guard. Source27 removes that discard-only proof
requirement while preserving every acceptance condition. Even a later linked
sample of the same inode cannot revive old bytes within the discarded attempt.
The guest's individual stat fields were not recorded, so its precise kernel
publication sequence remains unproven.

The writer, v1/v2 shapes, journal protocol, allocation gate, image dimensions,
extra reservations, memory admission, mount/cleanup/recovery and actor-ready
rules are unchanged. Policy snapshot tests explicitly retain every canonical
AST node except `from_state` and its new reader. Native loop queries remain
disabled; this change does not qualify or enable that candidate.

The updated canonical source and its provenance require Native and Editor
helper requalification before release. Local regression tests use ordinary
private files only; they do not inspect or operate loop devices, mounts,
containers or remote agents. Actual concurrent qualification remains required.
