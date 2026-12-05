"""Large valid suites use object fallback instead of whole-suite JSON copies."""

from concurrent.futures import CancelledError
import gzip
import io
import json

import pytest

from app import executor as module
from app.executor import JudgeExecutor
from app.judge_catalog import CATALOG_ID, CATALOG_DIGEST, assignment_profile


def executor(tmp_path):
    return JudgeExecutor(tmp_path, sandbox_mode='local')


def test_small_gzip_bundle_keeps_the_optimization(tmp_path, monkeypatch):
    runner = executor(tmp_path)
    case = {'display_order': 1, 'input_storage_key': 'input', 'output_storage_key': 'expected', 'input_text': '', 'output_text': '42\n'}
    monkeypatch.setattr(runner, '_read_object_bytes', lambda *a, **kw: gzip.compress(json.dumps({'catalog_id': CATALOG_ID, 'catalog_digest': CATALOG_DIGEST, 'testcases': [case]}).encode()))
    job = {**assignment_profile('cpp17'), 'submission': {'language': 'cpp17'}, 'bundle_url': 'private://bundle', 'testcases': [{'display_order': 1, 'input_storage_key': 'input', 'output_storage_key': 'expected'}]}
    runner._hydrate_job_bundle(job)
    assert job['testcases'] == [case]


def test_expansion_limit_falls_back_before_json_parse(tmp_path, monkeypatch, capsys):
    runner = executor(tmp_path)
    monkeypatch.setattr(module, 'MAX_INLINE_BUNDLE_BYTES', 256)
    monkeypatch.setattr(runner, '_read_object_bytes', lambda *a, **kw: gzip.compress(b' ' * 4096))
    monkeypatch.setattr(module.json, 'loads', lambda *_: pytest.fail('oversized bundle parsed'))
    cases = [{'input_url': 'private://input', 'output_url': 'private://expected', 'display_order': 1}]
    assets = [{'url': 'private://checker'}]
    job = {'bundle_url': 'private://bundle?token=SECRET', 'testcases': cases, 'package_files': assets}
    runner._hydrate_job_bundle(job)
    assert job['testcases'] is cases and job['package_files'] is assets
    assert 'SECRET' not in capsys.readouterr().out


def test_wire_limit_falls_back_without_truncating_testcases(tmp_path, monkeypatch):
    runner = executor(tmp_path)
    calls = []

    def oversized(*args, **kwargs):
        calls.append(kwargs['max_bytes'])
        raise ValueError('artifact exceeds limit')

    monkeypatch.setattr(runner, '_read_object_bytes', oversized)
    cases = [{'input_url': 'private://input', 'output_url': 'private://expected'}]
    job = {'bundle_url': 'private://bundle', 'testcases': cases}
    runner._hydrate_job_bundle(job)
    assert calls == [module.MAX_INLINE_BUNDLE_BYTES]
    assert job['testcases'] is cases


def test_bundle_cancel_is_not_treated_as_a_download_fallback(tmp_path, monkeypatch):
    runner = executor(tmp_path)
    monkeypatch.setattr(runner, '_read_object_bytes', lambda *a, **kw: (_ for _ in ()).throw(CancelledError()))
    with pytest.raises(CancelledError):
        runner._hydrate_job_bundle({'bundle_url': 'private://bundle', 'testcases': []})


@pytest.mark.parametrize('length', [255, 256, 257])
def test_local_object_byte_boundary(tmp_path, length):
    runner = executor(tmp_path)
    source = tmp_path / 'data'
    source.write_bytes(b'x' * length)
    if length > 256:
        with pytest.raises(ValueError, match='file limit'):
            runner._read_object_bytes(None, str(source), max_bytes=256)
    else:
        assert runner._read_object_bytes(None, str(source), max_bytes=256) == b'x' * length


def test_remote_overflow_reads_only_limit_plus_one(tmp_path, monkeypatch):
    runner = executor(tmp_path)
    stream = io.BytesIO(b'x' * 4096)
    counts = []

    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self, size):
            counts.append(size)
            return stream.read(size)

    monkeypatch.setattr(module, 'urlopen', lambda *a, **kw: Response())
    monkeypatch.setattr(runner, '_absolute_url', lambda url: url)
    with pytest.raises(ValueError, match='file limit'):
        runner._read_object_bytes('private://fixture', '', max_bytes=256)
    assert stream.tell() == 257 and counts == [257]


def test_object_read_observes_cancellation_before_io(tmp_path, monkeypatch):
    runner = executor(tmp_path)
    source = tmp_path / 'data'
    source.write_bytes(b'valid')
    runner._cancelled = lambda: True
    with pytest.raises(CancelledError):
        runner._read_object_bytes(None, str(source))
