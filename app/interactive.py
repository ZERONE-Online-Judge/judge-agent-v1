"""Byte-for-byte interactor transport. The two commands are Isolate keepers.

The host never executes a package program directly. Only the interactor has
the private input/answer and the testlib transcript, never the contestant.
"""
import copy
import os
import selectors
import signal
import subprocess
import tempfile
import time
from contextlib import ExitStack

from app.runtime_policy import execution_environment
from app.settings import settings

PROTOCOL = "zoj-judge-interactive-v1"


def supported(executor):
    return (executor.sandbox_mode == executor.checker_sandbox_mode == "isolate"
            and executor.cpu_pool is not None and len(executor.cpu_pool.cpus) >= 2)


def _stop(process):
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=2)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
    process.wait(timeout=2)


def relay(commands, errors, limit, timeout, check, capture=None):
    """Pump both directions with backpressure, count bytes even without newlines."""
    deadline = time.monotonic() + timeout
    with ExitStack() as stack:
        processes = []
        for cmd, err in zip(commands, errors):
            check()
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=err, bufsize=0, start_new_session=True)
            stack.callback(p.stdin.close)
            stack.callback(p.stdout.close)
            stack.callback(_stop, p)
            processes.append(p)
        mux = stack.enter_context(selectors.DefaultSelector())
        sizes = [0, 0]
        for i, p in enumerate(processes):
            os.set_blocking(p.stdout.fileno(), False)
            os.set_blocking(p.stdin.fileno(), False)
            mux.register(p.stdout, selectors.EVENT_READ, (i, b""))
        exceeded = None
        first = None
        while True:
            check()
            ended = [i for i, p in enumerate(processes) if p.poll() is not None]
            if ended and first is None:
                first = ended[0]
            if not mux.get_map() and len(ended) == 2:
                return exceeded, first
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(commands[0], timeout)
            for event, mode in mux.select(.02):
                i, data = event.data
                src, dst = processes[i].stdout, processes[1-i].stdin
                mux.unregister(event.fileobj)
                if mode == selectors.EVENT_READ:
                    data = os.read(src.fileno(), 65536)
                    if capture and i == 0:
                        capture[0].write(data)
                    sizes[i] += len(data)
                    if sizes[i] > limit:
                        exceeded = i if exceeded is None else exceeded
                    if not data or sizes[i] > limit:
                        src.close()
                        dst.close()
                        continue
                try:
                    count = os.write(dst.fileno(), data)
                    if capture and i == 1:
                        capture[1].write(data[:count])
                    data = data[count:]
                except BlockingIOError:
                    pass
                except BrokenPipeError:
                    dst.close()
                    src.close()
                    continue
                if data:
                    mux.register(dst, selectors.EVENT_WRITE, (i, data))
                else:
                    mux.register(src, selectors.EVENT_READ, (i, b""))


class Dialogue:
    """Enter the two normal arena/box lifecycles before starting either process."""

    def __init__(self, runner, actor, input_text, answer, limit):
        self.runner = runner
        self.actor = actor
        self.input = input_text
        self.answer = answer
        self.limit = limit
        self.exceeded = self.first = self.peer = None

    def run(self, command, cwd, memory, environment):
        runner = copy.copy(self.runner)
        runner._launch_dialogue = self.start_actor
        with runner.cpu_pool.pair(cancelled=getattr(runner, "_cancelled", None)) as (candidate, actor):
            self.actor_box = actor[0]
            result = runner._run_isolate_box(command, cwd, self.limit, "", cwd, memory,
                                              candidate[0], environment=environment)
            result.guest_cpu, result.isolate_box_id = candidate[1], candidate[0]
        if self.exceeded == 0:
            result.output_limit_exceeded = True
            result.returncode = 125
        elif not getattr(result, "execution_error", None):
            self.classify(result)
        return result

    def start_actor(self, command, stderr, stdout, work, wall):
        self.command, self.stderr, self.transcript = command, stderr, stdout
        self.wall = wall
        actor = self.actor
        runner = copy.copy(self.runner)
        runner._launch_dialogue = self.connect
        runner._dialogue_wall = wall + 2
        runner.text_capture_limit_bytes = 16384
        self.peer = runner._run_isolate_box(
            actor.command, actor.cwd, 10, "", actor.cwd, settings.sandbox_memory_mb,
            self.actor_box, environment=execution_environment(actor.language, actor.cwd))
        if getattr(self.peer, "execution_error", None):
            raise RuntimeError("interactor sandbox unavailable")

    def connect(self, command, stderr, stdout, work, wall):
        with ExitStack() as stack:
            def resource(data=None):
                # Retain the original descriptor. Never reopen a guest-written path.
                file = stack.enter_context(tempfile.NamedTemporaryFile(dir=work, delete=False))
                if data is not None:
                    file.write(data.encode("utf-8", errors="surrogateescape"))
                    file.flush()
                os.fchmod(file.fileno(), 0o444 if data is not None else 0o666)
                return file

            private, transcript, answer = resource(self.input), resource(), resource(self.answer)
            args = [os.path.basename(f.name) for f in (private, transcript, answer)]
            self.exceeded, self.first = relay(
                (self.command, [*command, *args]), (self.stderr, stderr),
                self.runner.output_limit_bytes, wall + 5, self.runner._check_cancelled,
                **({"capture": self.capture} if hasattr(self, "capture") else {}))
            info = os.fstat(transcript.fileno())
            if info.st_nlink != 1 or info.st_size > self.runner.output_limit_bytes:
                raise RuntimeError("invalid interactor transcript")
            transcript.seek(0)
            while block := transcript.read(65536):
                self.transcript.write(block)
            self.transcript.flush()

    def classify(self, result):
        peer = self.peer
        if peer is None or self.exceeded == 1 or getattr(peer, "output_limit_exceeded", False):
            result.execution_error = "interactor output or execution failure"
            return
        # A candidate crash or timeout usually causes a subsequent EOF on
        # the judge side. Do not turn that into a checker failure.
        if result.returncode and self.first != 1:
            return
        if peer.returncode in (1, 2, 4, 8):
            result.interactor_rejected = True
        elif peer.returncode:
            result.execution_error = "interactor failed (exit %d)" % peer.returncode
