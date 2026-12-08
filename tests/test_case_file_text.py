from concurrent.futures import CancelledError
from contextlib import contextmanager
import os
import random
import tracemalloc

import pytest

from app.executor import JudgeExecutor
import app.case_file_text as text_files
from app.output_files import ExpectedOrigin, FILE_LIMIT_BYTES, FileSnapshot, SnapshotBusy, SnapshotError


@contextmanager
def snapshot(body=b'', *, size=None):
    fd = os.memfd_create('synthetic-case-diagnostic', os.MFD_CLOEXEC)
    try:
        if size is not None:
            os.ftruncate(fd, size)
        offset = 0
        while offset < len(body):
            wrote = os.pwrite(fd, body[offset:offset+65536], offset)
            assert wrote > 0
            offset += wrote
        os.lseek(fd, min(5, os.fstat(fd).st_size), os.SEEK_SET)
        with FileSnapshot(fd) as value:
            yield value, fd
    finally:
        os.close(fd)


def oracle(body, origin, limit):
    source = body.decode('utf-8-sig' if origin is ExpectedOrigin.FILE_BACKED else 'utf-8',
                         errors='surrogateescape')
    return JudgeExecutor._snippet(None, source, limit)


@pytest.mark.parametrize('body', [
    b'', b'\r', b'\r\n', b'\r\r\n\n\r', b'\x00\xff\xfe',
    b'\xef\xbb\xbfvalue', b'\xef\xbb\xbf\xef\xbb\xbfvalue',
    b'\xf0\x9f\x98\x80\r\n\xff\r\nlast\r',
    ('a\u2028\u2029\ufeff\u00a0\v\f\r\n' * 600).encode(),
    b'a' * 1999 + b'\r\n' + b'z' * 600,
    b'a' * 1999 + b'\xff\n' + b'z' * 600,
])
@pytest.mark.parametrize('origin', list(ExpectedOrigin))
@pytest.mark.parametrize('limit', [0, 1, 2000])
def test_diagnostic_matches_the_existing_executor(body, origin, limit):
    with snapshot(body) as (value, fd):
        offset = os.lseek(fd, 0, os.SEEK_CUR)
        assert text_files.snapshot_snippet(value, origin=origin, limit=limit) == oracle(body, origin, limit)
        assert os.lseek(fd, 0, os.SEEK_CUR) == offset


@pytest.mark.parametrize('chunk_size', [1, 2, 3, 7, 65536])
def test_decoder_crlf_bom_and_surrogate_boundaries(monkeypatch, chunk_size):
    monkeypatch.setattr(text_files, 'CHUNK_BYTES', chunk_size)
    rng = random.Random(20261207)
    alphabet = ['a', '\r', '\n', '\x00', '\ufeff', '\u00a0', '😀', '가', '\udc80', '\udcff']
    bodies = [b'\xef\xbb\xbf' + b'\xf0\x9f\x98\x80\r\n\xff\r' * 800]
    bodies += [''.join(rng.choice(alphabet) for _ in range(rng.randrange(0, 3100)))
               .encode('utf-8', errors='surrogateescape') for _ in range(25)]
    for body in bodies:
        for origin in ExpectedOrigin:
            with snapshot(body) as (value, _):
                assert text_files.snapshot_snippet(value, origin=origin) == oracle(body, origin, 2000)


def test_full_limit_uses_bounded_python_heap():
    with snapshot(size=FILE_LIMIT_BYTES) as (value, _):
        tracemalloc.start()
        try:
            result = text_files.snapshot_snippet(value, origin=ExpectedOrigin.INLINE_UTF8)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert result == '\x00' * 2000 + f'\n...(truncated {FILE_LIMIT_BYTES-2000} chars)'
        assert peak < 4 * 1024**2


def test_cancellation_releases_operation_without_a_partial_diagnostic():
    calls = 0
    def cancelled():
        nonlocal calls
        calls += 1
        return calls >= 5
    with snapshot(b'x' * 200000) as (value, _):
        with pytest.raises(CancelledError):
            text_files.snapshot_snippet(value, origin=ExpectedOrigin.INLINE_UTF8, cancelled=cancelled)
        value.close()


def test_busy_close_and_source_mutation_are_not_hidden(monkeypatch):
    with snapshot(b'x' * 200000) as (value, fd):
        original = value.read_at
        observed = False
        def reader(*args, **kwargs):
            nonlocal observed
            with pytest.raises(SnapshotBusy):
                value.close()
            data = original(*args, **kwargs)
            if not observed:
                observed = True
                os.pwrite(fd, b'y', 0)
            return data
        monkeypatch.setattr(value, 'read_at', reader)
        with pytest.raises(SnapshotError):
            text_files.snapshot_snippet(value, origin=ExpectedOrigin.INLINE_UTF8)


@pytest.mark.parametrize('limit', [-1, True, 65537, 1.5])
def test_invalid_character_limit_is_rejected(limit):
    with snapshot() as (value, _):
        with pytest.raises(ValueError):
            text_files.snapshot_snippet(value, origin=ExpectedOrigin.INLINE_UTF8, limit=limit)


def test_explicit_origin_is_required():
    with snapshot() as (value, _):
        with pytest.raises(ValueError):
            text_files.snapshot_snippet(value, origin='file')
