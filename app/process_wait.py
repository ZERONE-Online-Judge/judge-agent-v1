"""Optional event-driven exit detection for trusted, redirected subprocesses.

This changes only supervisor exit notification. Popen still owns waitpid and
reaping, and callers retain their original deadlines and signal policies.
Captured PIPE communication must continue using subprocess.communicate.
"""
import math
import os
import select
import subprocess
import time


def redirected_streams(options):
    return ("input" not in options and not options.get("capture_output")
            and all(options.get(name) != subprocess.PIPE for name in ("stdin", "stdout", "stderr")))


class ProcessExitWaiter:
    def __init__(self, process, *, enabled=False):
        self.process = process
        self.descriptor = None
        self.poller = None
        if enabled and hasattr(os, "pidfd_open") and hasattr(select, "poll"):
            try:
                descriptor = os.pidfd_open(process.pid, 0)
                try:
                    poller = select.poll()
                    poller.register(descriptor, select.POLLIN | select.POLLERR | select.POLLHUP)
                except BaseException:
                    os.close(descriptor)
                    raise
            except (OSError, AttributeError, NotImplementedError):
                # An unavailable kernel API, seccomp denial or descriptor
                # pressure must preserve the already supported wait behavior.
                return
            self.descriptor, self.poller = descriptor, poller

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        descriptor, self.descriptor = self.descriptor, None
        self.poller = None
        if descriptor is not None:
            os.close(descriptor)

    def wait(self, timeout):
        if self.descriptor is None:
            return self.process.wait(timeout=timeout)
        deadline = time.monotonic() + timeout
        while True:
            returncode = self.process.poll()
            if returncode is not None:
                return returncode
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(self.process.args, timeout)
            try:
                events = self.poller.poll(max(1, math.ceil(remaining * 1000)))
            except InterruptedError:
                continue
            except OSError:
                # Optimization failure cannot change subprocess semantics.
                self.close()
                return self.process.wait(timeout=max(0, deadline - time.monotonic()))
            for descriptor, event in events:
                if descriptor != self.descriptor:
                    continue
                if event & select.POLLNVAL:
                    self.close()
                    return self.process.wait(timeout=max(0, deadline - time.monotonic()))
                if event & (select.POLLIN | select.POLLERR | select.POLLHUP):
                    returncode = self.process.poll()
                    if returncode is not None:
                        return returncode


def run_redirected(command, *, timeout, check=False, enabled=False, **options):
    """Match subprocess.run for no-input, redirected-stream trusted commands."""
    if not enabled or not redirected_streams(options):
        return subprocess.run(command, timeout=timeout, check=check, **options)
    with subprocess.Popen(command, **options) as process:
        deadline = time.monotonic() + timeout
        waiter = None
        try:
            waiter = ProcessExitWaiter(process, enabled=True)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command, timeout)
            returncode = waiter.wait(remaining)
        except subprocess.TimeoutExpired:
            process.kill()
            # POSIX subprocess.run kills and blocks until its own child is
            # reaped on timeout; preserve that exact cleanup policy.
            process.wait()
            raise subprocess.TimeoutExpired(command, timeout) from None
        except BaseException:
            process.kill()
            raise
        finally:
            if waiter is not None:
                waiter.close()
        completed = subprocess.CompletedProcess(command, returncode, None, None)
        if check:
            completed.check_returncode()
        return completed
