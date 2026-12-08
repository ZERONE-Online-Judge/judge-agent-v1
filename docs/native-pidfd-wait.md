# Optional native supervisor exit notification

`JUDGE_NATIVE_PIDFD_WAIT=true` opts native Isolate supervisors into Linux pidfd
exit notification. It defaults to false. No CPU, time, memory, filesystem,
process-count, affinity or isolation policy changes with this option.

Python's POSIX `Popen.wait(timeout)` polls `waitpid(WNOHANG)` and sleeps with an
exponentially increasing delay, up to 50 ms. Redirected-file `communicate`
without PIPE streams uses that same wait path. A short execution can therefore
finish before the Python supervisor notices its exit.

The optional helper opens a pidfd for the exact child that Popen just spawned,
polls its exit event and still lets Popen reap its own child with waitpid. The
native file-redirected runtime and trusted Isolate cleanup command use it.
Captured Isolate initialization retains ordinary `communicate`; other captured
streams and explicit input also retain the standard subprocess path. Missing
APIs, denied pidfd creation or polling fall back to the previous timed wait.

Cancellation is still checked in at most 100 ms wait slices. The Isolate keeper
still receives SIGTERM, then a two-second wait, then SIGKILL and another
two-second wait if needed. Standalone cleanup retains subprocess.run's immediate
kill-and-reap timeout behavior. A failed cleanup still quarantines the worker
before resource leases release. The pidfd is closed on success, timeout,
cancellation and cleanup failure. The new helper, settings and opt-in policy
participate in the execution fingerprint.

Real short-child, timeout, cancellation, ignored-SIGTERM, portability fallback,
PIPE capture and repeated descriptor-cleanup tests cover these properties.
The option is an exit-detection optimization; no live speedup or verdict
equivalence claim follows until a separately authorized, unchanged-resource
comparison measures the candidate on the judging VM.
