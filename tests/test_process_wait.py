from concurrent.futures import CancelledError
from dataclasses import replace
import errno
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Event, Timer
import time

import pytest

from app import executor as executor_module
from app import process_wait
from app.executor import JudgeExecutor
from app.process_wait import ProcessExitWaiter, run_redirected


@pytest.fixture
def pidfd_available():
    if not hasattr(os, "pidfd_open"):
        pytest.skip("Host kernel Python does not expose pidfd_open")
    child = subprocess.Popen(["/bin/true"])
    try:
        try:
            descriptor = os.pidfd_open(child.pid, 0)
        except OSError as error:
            pytest.skip("Host policy does not allow pidfd: " + str(error.errno))
        os.close(descriptor)
    finally:
        child.wait()


def fd_count():
    return len(list(Path("/proc/self/fd").iterdir()))


def track_children(monkeypatch):
    children, original = [], subprocess.Popen
    def launch(*args, **kwargs):
        child = original(*args, **kwargs)
        children.append(child)
        return child
    monkeypatch.setattr(subprocess, "Popen", launch)
    return children


def assert_reaped(child):
    assert child.returncode is not None
    with pytest.raises(ChildProcessError):
        os.waitpid(child.pid, os.WNOHANG)


def test_pidfd_short_child_uses_event_notification_not_timed_wait(pidfd_available, monkeypatch):
    with subprocess.Popen(["/bin/sleep", ".02"]) as child:
        original = child.wait
        def wait(timeout=None):
            assert timeout is None, "Optimized exit detection used subprocess busy polling"
            return original(timeout)
        monkeypatch.setattr(child, "wait", wait)
        with ProcessExitWaiter(child, enabled=True) as waiter:
            assert waiter.descriptor is not None
            assert waiter.wait(2) == 0
        assert_reaped(child)


def test_redirected_files_preserve_data_return_value_and_parent_ownership(tmp_path, pidfd_available):
    source = tmp_path / "input"
    source.write_text("sample\n")
    with source.open("rb") as stdin, (tmp_path / "output").open("w+b") as stdout, (tmp_path / "error").open("w+b") as stderr:
        result = run_redirected([sys.executable, "-c", "import sys;print(sys.stdin.read().strip());print('diagnostic',file=sys.stderr)"],
                                stdin=stdin, stdout=stdout, stderr=stderr, timeout=2, enabled=True)
        assert result.returncode == 0 and result.stdout is result.stderr is None
        assert not any(stream.closed for stream in (stdin, stdout, stderr))
        stdout.seek(0)
        stderr.seek(0)
        assert stdout.read() == b"sample\n" and stderr.read() == b"diagnostic\n"


def test_timeout_kills_and_reaps_only_owned_child(pidfd_available, monkeypatch):
    children = track_children(monkeypatch)
    before = fd_count()
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        run_redirected(["/bin/sleep", "10"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=.025, enabled=True)
    assert raised.value.timeout == .025
    assert len(children) == 1 and children[0].returncode == -signal.SIGKILL
    assert_reaped(children[0])
    assert fd_count() == before


def test_nonzero_exit_retains_check_semantics_and_closes_pidfd(pidfd_available, monkeypatch):
    before = fd_count()
    with pytest.raises(subprocess.CalledProcessError) as raised:
        run_redirected(["/bin/sh", "-c", "exit 17"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=2, check=True, enabled=True)
    assert raised.value.returncode == 17
    assert raised.value.stdout is raised.value.stderr is None
    assert fd_count() == before


@pytest.mark.parametrize("code", [errno.ENOSYS, errno.EPERM, errno.EACCES, errno.EINVAL, errno.EMFILE])
def test_pidfd_unavailable_preserves_timed_wait_fallback(code, monkeypatch):
    def unavailable(*_):
        raise OSError(code, "Unavailable optimization")
    monkeypatch.setattr(process_wait.os, "pidfd_open", unavailable, raising=False)
    with subprocess.Popen(["/bin/sleep", ".005"]) as child:
        original, calls = child.wait, []
        def wait(timeout=None):
            calls.append(timeout)
            return original(timeout)
        monkeypatch.setattr(child, "wait", wait)
        with ProcessExitWaiter(child, enabled=True) as waiter:
            assert waiter.descriptor is None
            assert waiter.wait(2) == 0
        assert calls == [2]


def test_missing_pidfd_api_uses_existing_portable_behavior(monkeypatch):
    monkeypatch.delattr(process_wait.os, "pidfd_open", raising=False)
    result = run_redirected(["/bin/true"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=2, enabled=True)
    assert result.returncode == 0


def test_captured_pipe_init_stays_on_communicate_path(monkeypatch):
    monkeypatch.setattr(process_wait.os, "pidfd_open", lambda *_: pytest.fail("Captured init entered pidfd path"), raising=False)
    result = run_redirected([sys.executable, "-c", "import sys;print('42');print('init-info',file=sys.stderr)"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=2, enabled=True)
    assert result.stdout == "42\n" and result.stderr == "init-info\n"


def test_default_disabled_does_not_open_pidfd(monkeypatch):
    monkeypatch.setattr(process_wait.os, "pidfd_open", lambda *_: pytest.fail("Disabled optimization opened pidfd"), raising=False)
    assert run_redirected(["/bin/true"], stdout=subprocess.DEVNULL, timeout=2).returncode == 0


def test_input_and_capture_keywords_keep_standard_communication(monkeypatch):
    monkeypatch.setattr(process_wait.os, "pidfd_open", lambda *_: pytest.fail("Input/capture entered pidfd path"), raising=False)
    result = run_redirected(["/bin/cat"], input=b"input payload", capture_output=True, timeout=2, enabled=True)
    assert result.stdout == b"input payload"


def test_pidfd_poll_failure_falls_back_and_closes_descriptor(pidfd_available, monkeypatch):
    original, descriptors = os.pidfd_open, []
    def opened(*args):
        descriptor = original(*args)
        descriptors.append(descriptor)
        return descriptor
    class DeniedPoll:
        def register(self, *_):
            pass
        def poll(self, *_):
            raise OSError(errno.EPERM, "Polling denied")
    monkeypatch.setattr(process_wait.os, "pidfd_open", opened)
    monkeypatch.setattr(process_wait.select, "poll", DeniedPoll)
    before = fd_count()
    assert run_redirected(["/bin/sleep", ".02"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          timeout=2, enabled=True).returncode == 0
    assert len(descriptors) == 1
    with pytest.raises(OSError) as raised:
        os.fstat(descriptors[0])
    assert raised.value.errno == errno.EBADF
    assert fd_count() == before


def test_setup_interruption_kills_and_reaps_standard_run_child(monkeypatch):
    children = track_children(monkeypatch)
    def interrupted(*_args, **_kwargs):
        raise KeyboardInterrupt()
    monkeypatch.setattr(process_wait, "ProcessExitWaiter", interrupted)
    with pytest.raises(KeyboardInterrupt):
        run_redirected(["/bin/sleep", "10"], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=2, enabled=True)
    assert len(children) == 1 and children[0].returncode == -signal.SIGKILL
    assert_reaped(children[0])


def test_setup_interruption_keeps_native_group_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(executor_module, "settings", replace(executor_module.settings, native_pidfd_wait=True))
    children = track_children(monkeypatch)
    def interrupted(*_args, **_kwargs):
        raise KeyboardInterrupt()
    monkeypatch.setattr(executor_module, "ProcessExitWaiter", interrupted)
    executor = JudgeExecutor(tmp_path, sandbox_mode="local")
    executor._cancelled = lambda: False
    with pytest.raises(KeyboardInterrupt):
        executor._run_interruptible_isolate(["/bin/sleep", "10"], stdout=subprocess.DEVNULL,
                                            stderr=subprocess.DEVNULL, timeout=2)
    assert len(children) == 1 and children[0].returncode == -signal.SIGTERM
    assert_reaped(children[0])


def test_interruptible_no_pipe_cancellation_remains_prompt_and_reaped(tmp_path, pidfd_available, monkeypatch):
    monkeypatch.setattr(executor_module, "settings", replace(executor_module.settings, native_pidfd_wait=True))
    children = track_children(monkeypatch)
    executor = JudgeExecutor(tmp_path, sandbox_mode="local")
    cancelled = Event()
    executor._cancelled = cancelled.is_set
    timer = Timer(.05, cancelled.set)
    before = fd_count()
    started = time.monotonic()
    timer.start()
    try:
        with pytest.raises(CancelledError):
            executor._run_interruptible_isolate(["/bin/sleep", "10"], stdout=subprocess.DEVNULL,
                                                stderr=subprocess.DEVNULL, timeout=10)
    finally:
        timer.cancel()
        timer.join()
    assert time.monotonic() - started < .5
    assert len(children) == 1 and children[0].returncode == -signal.SIGTERM
    assert_reaped(children[0])
    assert fd_count() == before


def test_interruptible_pipe_init_preserves_capture(tmp_path, pidfd_available, monkeypatch):
    monkeypatch.setattr(executor_module, "settings", replace(executor_module.settings, native_pidfd_wait=True))
    monkeypatch.setattr(process_wait.os, "pidfd_open", lambda *_: pytest.fail("PIPE init opened pidfd"))
    executor = JudgeExecutor(tmp_path, sandbox_mode="local")
    executor._cancelled = lambda: False
    result = executor._run_interruptible_isolate([sys.executable, "-c", "print('initialized')"],
                                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                                text=True, timeout=2)
    assert result.stdout == "initialized\n"


def test_interruptible_timeout_preserves_term_then_kill_policy(tmp_path, pidfd_available, monkeypatch):
    monkeypatch.setattr(executor_module, "settings", replace(executor_module.settings, native_pidfd_wait=True))
    children = track_children(monkeypatch)
    executor = JudgeExecutor(tmp_path, sandbox_mode="local")
    executor._cancelled = lambda: False
    original, signals = os.killpg, []
    def send(pid, value):
        signals.append((pid, value))
        original(pid, value)
    monkeypatch.setattr(executor_module.os, "killpg", send)
    before = fd_count()
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        executor._run_interruptible_isolate(
            [sys.executable, "-c", "import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(10)"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=.15)
    assert raised.value.timeout == .15
    assert signals == [(children[0].pid, signal.SIGTERM), (children[0].pid, signal.SIGKILL)]
    assert_reaped(children[0])
    assert fd_count() == before


def test_repeated_children_and_timeouts_do_not_accumulate_fds(pidfd_available):
    before = fd_count()
    for _ in range(40):
        assert run_redirected(["/bin/true"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=2, enabled=True).returncode == 0
    for _ in range(5):
        with pytest.raises(subprocess.TimeoutExpired):
            run_redirected(["/bin/sleep", "10"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=.002, enabled=True)
    assert fd_count() == before
