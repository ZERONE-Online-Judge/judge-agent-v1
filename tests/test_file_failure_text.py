from concurrent.futures import CancelledError
from contextlib import contextmanager
import os
import random
import signal
import subprocess
import tracemalloc

import pytest

from app.executor import JudgeExecutor
import app.file_failure_text as failures
from app.output_files import FILE_LIMIT_BYTES, FileSnapshot, SnapshotBusy, SnapshotError


@contextmanager
def snapshots(stdout=b'', stderr=b'', *, stderr_size=None):
    descriptors = []
    try:
        for label, body in [('stdout', stdout), ('stderr', stderr)]:
            fd = os.memfd_create('synthetic-failure-'+label, os.MFD_CLOEXEC)
            descriptors.append(fd)
            if label == 'stderr' and stderr_size is not None:os.ftruncate(fd, stderr_size)
            position = 0
            while position < len(body):
                count = os.pwrite(fd, body[position:position+65536], position)
                assert count > 0
                position += count
        with FileSnapshot(descriptors[0]) as out, FileSnapshot(descriptors[1]) as err:
            yield out, err, descriptors
    finally:
        for fd in descriptors:os.close(fd)


def oracle(stdout, stderr, command, returncode, oom, fallback):
    out = stdout.decode('utf-8', errors='surrogateescape')
    err = stderr.decode('utf-8', errors='surrogateescape') or fallback
    completed = subprocess.CompletedProcess(command, returncode, out, err)
    completed.isolate_oom_killed = oom
    return (JudgeExecutor._is_memory_limit_result(None, completed), (err or out)[-4000:])


@pytest.mark.parametrize('command', [['python3.11'], ['pypy3'], ['node'], ['Main'], ['java'], ['main'], ('java',), []])
@pytest.mark.parametrize('stderr,stdout', [
    (b'', b''), (b'', b'\xef\xbb\xbf\xff\r\n'),
    (b'MemoryError', b''), (b'MemoryError\nother', b''), (b'MemoryError\r\n', b''),
    (b'MemoryError:\r\n', b''), (b'prefixMemoryError', b''),
    ('trace\u2028MemoryError'.encode(), b''), (b'Fatal RPython error: out of memory', b''),
    (b'MemoryErrorSomething', b''), (b'\nMemoryError: anything\xff\n', b''),
    (b'FATAL ERROR: Reached heap limit', b''), (b'Out of ', b'memory.'),
    (b'System.OutOfMemoryEx', b'ception'), (b'Java heap', b' space'),
    (b'java.lang.OutOfMemoryError', b''), (b'', b'Could not reserve enough space'),
    (b'\x00\xff', b'\xef\xbf\xbd'),
    (b'x' * 80 + b'MemoryError', b''), (b'x' * 80 + b'\nMemoryError', b''),
])
def test_classifier_and_error_tail_match_actual_legacy_oracle(command, stderr, stdout):
    with snapshots(stdout, stderr) as (out, err, _):
        value = failures.scan_failure_files(out, err, command=command, returncode=1, isolate_oom_killed=False)
        assert (value.memory_limit_result, value.runtime_error_tail) == oracle(stdout, stderr, command, 1, False, '')


@pytest.mark.parametrize('chunk', [1, 2, 7, 65536])
def test_marker_line_and_utf8_boundaries_against_legacy_oracle(monkeypatch, chunk):
    monkeypatch.setattr(failures, 'CHUNK_BYTES', chunk)
    rng = random.Random(20261207)
    markers = [b'MemoryError', b'MemoryError:', b'\n', b'\r', b'Out of memory.',
               b'java.lang.OutOfMemoryError', b'Fatal RPython error: out of memory',
               b'FATAL ERROR: Ineffective mark-compacts', b'\xff', '😀'.encode()]
    for _ in range(60):
        body = b''.join(rng.choice(markers) for _ in range(rng.randrange(1, 50)))
        split = rng.randrange(len(body)+1)
        err_bytes, out_bytes = body[:split], body[split:]
        command = rng.choice([['python3.14'], ['pypy3'], ['node'], ['java']])
        with snapshots(out_bytes, err_bytes) as (out, err, _):
            value = failures.scan_failure_files(out, err, command=command, returncode=1)
            assert (value.memory_limit_result, value.runtime_error_tail) == oracle(out_bytes, err_bytes, command, 1, None, '')


@pytest.mark.parametrize('returncode', [137, -signal.SIGKILL, 1, 124])
@pytest.mark.parametrize('oom', [True, False, None])
def test_kill_evidence_and_empty_stderr_fallback_preserve_precedence(returncode, oom):
    for command in [['main'], ['python3.13'], ['java'], ['node']]:
        for fallback in ['', 'memory limit exceeded', 'MemoryError', 'Java heap space']:
            with snapshots(b'stdout fallback', b'') as (out, err, _):
                value = failures.scan_failure_files(out, err, command=command, returncode=returncode,
                    isolate_oom_killed=oom, fallback_stderr=fallback)
                assert (value.memory_limit_result, value.runtime_error_tail) == oracle(b'stdout fallback', b'', command, returncode, oom, fallback)


def test_long_error_tail_preserves_raw_unicode_crlf_and_surrogates():
    err_bytes = ('a' * 5000 + '😀\r\n').encode() + b'\xff' * 3998
    with snapshots(b'ignored stdout', err_bytes) as (out, err, fds):
        before = [os.lseek(fd, 0, os.SEEK_CUR) for fd in fds]
        value = failures.scan_failure_files(out, err, command=['main'], returncode=1)
        assert (value.memory_limit_result, value.runtime_error_tail) == oracle(b'ignored stdout', err_bytes, ['main'], 1, None, '')
        assert [os.lseek(fd, 0, os.SEEK_CUR) for fd in fds] == before


def test_full_file_limit_has_bounded_python_heap():
    with snapshots(stderr_size=FILE_LIMIT_BYTES) as (out, err, fds):
        os.pwrite(fds[1], b'\nMemoryError', FILE_LIMIT_BYTES-12)
        # Reopen the immutable snapshot after the final synthetic write.
        err.close()
        with FileSnapshot(fds[1]) as err:
            tracemalloc.start()
            try:
                value = failures.scan_failure_files(out, err, command=['python3.11'], returncode=1)
                _, peak = tracemalloc.get_traced_memory()
            finally:tracemalloc.stop()
            assert value.memory_limit_result
            assert len(value.runtime_error_tail) == 4000
            assert peak < 8 * 1024**2


def test_full_limit_newline_heavy_failure_keeps_the_same_tail_and_bounded_heap():
    with snapshots(stderr_size=FILE_LIMIT_BYTES) as (out, old_err, fds):
        old_err.close()
        block = b'\n' * 65536
        for position in range(0, FILE_LIMIT_BYTES, len(block)):
            assert os.pwrite(fds[1], block, position) == len(block)
        with FileSnapshot(fds[1]) as err:
            tracemalloc.start()
            try:
                value = failures.scan_failure_files(out, err, command=['python3.11'], returncode=1)
                _, peak = tracemalloc.get_traced_memory()
            finally:tracemalloc.stop()
            assert not value.memory_limit_result
            assert value.runtime_error_tail == '\n' * 4000
            assert peak < 8 * 1024**2


def test_cancel_and_mutation_do_not_return_a_partial_classification(monkeypatch):
    with snapshots(b'x' * 200000, b'err') as (out, err, _):
        with pytest.raises(CancelledError):
            failures.scan_failure_files(out, err, command=['java'], returncode=1, cancelled=lambda: True)
    with snapshots(b'output', b'stderr') as (out, err, fds):
        original = err.read_at
        def read(*args, **kwargs):
            with pytest.raises(SnapshotBusy):out.close()
            with pytest.raises(SnapshotBusy):err.close()
            data = original(*args, **kwargs)
            os.pwrite(fds[1], b'X', 0)
            return data
        monkeypatch.setattr(err, 'read_at', read)
        with pytest.raises(SnapshotError):
            failures.scan_failure_files(out, err, command=['java'], returncode=1)


def test_console_keeps_prefix_and_still_scans_entire_stream_for_memory_errors():
    with snapshots(b'output', b'first line\n' + b'x'*40000 + b'java.lang.OutOfMemoryError') as (out, err, _):
        result = failures.scan_failure_files(out, err, command=['java'], returncode=1, console_limit=20000)
        assert result.memory_limit_result
        assert result.runtime_error_tail == 'first line\n' + 'x'*19989
