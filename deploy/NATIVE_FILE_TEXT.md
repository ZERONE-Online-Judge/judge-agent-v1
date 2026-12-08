# Bounded case diagnostics

`app/case_file_text.py` is a prerequisite for the native file I/O experiment.
It is not connected to the executor or enabled in production.

`snapshot_snippet` produces the existing wrong-answer diagnostic from an
immutable `FileSnapshot`. It retains a bounded prefix and counts the entire
decoded value without constructing the full string. It preserves the existing
CRLF replacement, Unicode character counts, invalid-byte replacement, and
truncation suffix. File-backed source data removes one initial UTF-8 BOM;
already decoded inline data and actual participant output preserve it.

The source origin is mandatory. The whole scan holds a snapshot operation,
checks cancellation, and verifies source identity again before returning.
Snapshot ownership, tracked duplicate closure, and the workspace lifetime
remain the caller's responsibilities.

The 79 focused checks compare against the current executor's actual diagnostic
method, including one-byte chunk boundaries, invalid UTF-8, repeated BOMs,
CRLF at the prefix boundary, cancellation, mutation, and a 128MiB file with
bounded Python heap. This does not measure cgroup memory, filesystem cache,
judge latency, or AC/TLE consistency. No memory reservation, arena count,
language limit, or sandbox setting changes are authorized by these checks.
