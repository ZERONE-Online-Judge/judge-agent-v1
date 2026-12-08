# Bounded native failure diagnostics

`app/file_failure_text.py` is a standalone prerequisite and is not connected
to execution, admission, or a production flag.

It scans immutable output snapshots with bounded UTF-8/surrogateescape chunks
and returns the existing memory-failure classification plus the existing raw
4000-character runtime-error tail. Unlike wrong-answer snippets, this tail
preserves CRLF, initial BOMs, and invalid-byte surrogates.

The implementation preserves Python's line-anchored MemoryError rule and the
RPython marker. Node/Main markers can cross the stderr/stdout concatenation
boundary. Java inserts the existing newline between those streams. Explicit
Isolate OOM evidence and self-exit 137/SIGKILL keep their current precedence.
Empty stderr uses the same fallback diagnostic provided by the executor.

The 180 focused checks compare directly with the actual executor classifier
and tail expression. They cover stream boundaries, one-byte UTF-8 chunks,
empty stderr, OOM evidence, Unicode and invalid bytes, cancellation, mutation,
and 128MiB files including newline-heavy output with bounded Python heap.
The line classifier scans bounded chunks without a Python loop per line.
This does not establish cgroup or
filesystem-cache peaks, change any reservation, prove AC/TLE consistency, or
qualify more parallel testcases. Those require execution integration and
separate measured qualification.
