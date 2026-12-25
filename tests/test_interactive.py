import subprocess
import sys
from concurrent.futures import CancelledError
from types import SimpleNamespace

import pytest
from app.cpu_pool import CpuPool
from app.interactive import Dialogue, relay, supported


def exchange(first, second, limit=1 << 20, timeout=4, check=lambda: None):
    return relay([[sys.executable, "-u", "-c", script] for script in (first, second)],
                 (subprocess.DEVNULL, subprocess.DEVNULL), limit, timeout, check)


def test_relay_binary_backpressure_and_half_close(tmp_path):
    result = tmp_path / "received"
    first = """import sys
sys.stdout.buffer.write(bytes(range(256))*1000)
assert sys.stdin.buffer.read(3)==b'ack'
sys.stdout.buffer.write(b'end')
"""
    other = f"""import sys
data=sys.stdin.buffer.read(256000)
sys.stdout.buffer.write(b'ack')
open({str(result)!r},'wb').write(data+sys.stdin.buffer.read())
"""
    assert exchange(first, other)[0] is None
    assert result.read_bytes() == bytes(range(256))*1000 + b'end'


@pytest.mark.parametrize("producer", [0, 1])
def test_no_newline_does_not_bypass_limit(producer):
    scripts = ["import sys;sys.stdin.buffer.read()"]*2
    scripts[producer] = "import sys;sys.stdout.buffer.write(b'x'*5000)"
    assert exchange(*scripts, limit=4999)[0] == producer
    assert exchange(*scripts, limit=5000)[0] is None


@pytest.mark.parametrize("cancel", [False, True])
def test_deadlock_and_cancellation_stop_both_processes(monkeypatch, cancel):
    launched = []
    popen = subprocess.Popen

    def start(*args, **kwargs):
        launched.append(popen(*args, **kwargs))
        return launched[-1]

    def check():
        if cancel and len(launched) == 2:
            raise CancelledError()

    monkeypatch.setattr(subprocess, "Popen", start)
    with pytest.raises(CancelledError if cancel else subprocess.TimeoutExpired):
        exchange("input()", "input()", timeout=.2, check=check)
    assert len(launched) == 2
    assert all(p.poll() is not None and p.stdin.closed and p.stdout.closed for p in launched)


def test_only_two_isolated_boxes_qualify_and_release_after_failure(tmp_path):
    pool = CpuPool(21, 3, tmp_path, [0, 1, 2, 3])
    runner = SimpleNamespace(sandbox_mode="isolate", checker_sandbox_mode="isolate", cpu_pool=pool)
    assert supported(runner)
    with pool.lease() as first:
        with pytest.raises(CancelledError):
            with pool.pair() as pair:
                assert [first, *pair] == [(21, 1), (22, 2), (23, 3)]
                raise CancelledError()
        with pool.pair() as pair:
            assert len(pair) == 2
    runner.cpu_pool = pool.single_cpu(2)
    assert not supported(runner)
    with pytest.raises(RuntimeError), runner.cpu_pool.pair():
        pass
    runner.cpu_pool = pool
    runner.checker_sandbox_mode = "docker"
    assert not supported(runner)


@pytest.mark.parametrize("candidate,actor,first,expected", [
    (0, 0, 1, "ok"), (0, 1, 0, "reject"), (0, 2, 1, "reject"),
    (0, 3, 0, "error"), (0, 124, 1, "error"), (139, 1, 0, "participant"),
    (124, 2, 0, "participant"), (141, 1, 1, "reject")
])
def test_verdict_attribution(candidate, actor, first, expected):
    dialogue = Dialogue(None, None, "", "", 1)
    dialogue.first = first
    dialogue.peer = SimpleNamespace(returncode=actor)
    result = SimpleNamespace(returncode=candidate)
    dialogue.classify(result)
    outcome = ("error" if getattr(result, "execution_error", None)
               else "reject" if getattr(result, "interactor_rejected", False)
               else "participant" if result.returncode else "ok")
    assert outcome == expected


def test_operator_capture_separates_contestant_input_and_output():
    from app.operator_cases import Stream
    script = [sys.executable, "-u", "-c"]
    out, stdin = Stream(), Stream()
    exceeded, _ = relay(
        [script + ["print(int(input())+1)"], script + ["print(10); assert input()=='11'"]],
        (subprocess.DEVNULL, subprocess.DEVNULL), 5000, 3, lambda: None, capture=(out, stdin),
    )
    assert exceeded is None and stdin.prefix == b"10\n" and out.prefix == b"11\n"
