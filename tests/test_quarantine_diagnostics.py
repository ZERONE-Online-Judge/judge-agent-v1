"""Quarantine diagnostics never expose exception text or change health policy."""
from concurrent.futures import CancelledError, ThreadPoolExecutor
import hashlib
import json
from threading import Barrier, Event
from unittest.mock import Mock

import pytest

from app import memory_pool as m


@pytest.fixture(autouse=True)
def isolated_health(monkeypatch):
    monkeypatch.setattr(m, '_unhealthy', Event())
    monkeypatch.setattr(m, '_unhealthy_reason', '')


def diagnostic(capsys):
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    prefix = '[judge-agent] quarantine first-failure='
    assert lines[0].startswith(prefix)
    return json.loads(lines[0][len(prefix):])


def test_first_reason_survives_secondary_cleanup_and_only_first_emits(capsys):
    m.quarantine('first-owned-resource-unknown')
    m.quarantine('later-pool-close-unknown')
    with pytest.raises(m.WorkerUnhealthyError, match='^first-owned-resource-unknown$'):
        m.check_healthy()
    record = diagnostic(capsys)
    assert record['causes'] == [] and not record['cause_chain_truncated']
    assert record['reason']['str_sha256'] == hashlib.sha256(b'first-owned-resource-unknown').hexdigest()


def test_empty_first_reason_keeps_original_default_instead_of_later_reason(capsys):
    m.quarantine('')
    m.quarantine('second')
    with pytest.raises(m.WorkerUnhealthyError, match='worker resource cleanup is unconfirmed'):
        m.check_healthy()
    diagnostic(capsys)


def test_concurrent_callers_share_one_reason_and_one_own_exception(capsys):
    barrier = Barrier(12)
    def enter(number):
        try:
            raise OSError(number + 1, 'private message ' + str(number), '/private/actor/file')
        except OSError:
            barrier.wait(timeout=3)
            m.quarantine('failure-' + str(number))
    with ThreadPoolExecutor(max_workers=12) as pool:
        futures = [pool.submit(enter, n) for n in range(12)]
        for future in futures:
            future.result(timeout=5)
    record = diagnostic(capsys)
    winner = int(m._unhealthy_reason.removeprefix('failure-'))
    assert record['causes'][0]['errno'] == winner + 1
    assert record['reason']['str_sha256'] == hashlib.sha256(m._unhealthy_reason.encode()).hexdigest()
    with pytest.raises(m.WorkerUnhealthyError, match='^failure-' + str(winner) + '$'):
        m.check_healthy()


def test_diagnostic_work_does_not_hold_health_lock_or_delay_other_quarantine(capsys, monkeypatch):
    entered, finish = Event(), Event()
    original = m._first_failure_diagnostic
    def delayed(reason, error):
        entered.set()
        assert finish.wait(3)
        return original(reason, error)
    monkeypatch.setattr(m, '_first_failure_diagnostic', delayed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(m.quarantine, 'first')
        try:
            assert entered.wait(3)
            with pytest.raises(m.WorkerUnhealthyError, match='^first$'):
                m.check_healthy()
            second = pool.submit(m.quarantine, 'later')
            assert second.result(timeout=1) is None
        finally:
            finish.set()
        first.result(timeout=3)
    diagnostic(capsys)


def test_reentrant_exception_formatting_does_not_deadlock_or_replace_first(capsys):
    class Reentrant(RuntimeError):
        def __str__(self):
            m.quarantine('nested-diagnostic-callback')
            return 'private internal value'
    try:
        raise Reentrant()
    except Reentrant:
        m.quarantine('original')
    assert m._unhealthy_reason == 'original'
    assert diagnostic(capsys)['causes'][0]['type'] == 'Reentrant'


def test_safe_explicit_cause_chain_has_errno_and_hash_without_raw_values(capsys):
    private = 'secret-signed-url=/data/actor/source.in?token=private-value'
    try:
        try:
            raise OSError(16, private, '/data/private/output')
        except OSError as error:
            raise RuntimeError(private) from error
    except RuntimeError:
        m.quarantine('static-reason:' + private)
    record = diagnostic(capsys)
    assert [c['type'] for c in record['causes']] == ['RuntimeError', 'OSError']
    assert [c['errno'] for c in record['causes']] == [None, 16]
    assert record['causes'][0]['str_sha256'] == hashlib.sha256(private.encode()).hexdigest()
    assert private not in json.dumps(record) and '/data/' not in json.dumps(record)
    assert 'private-value' not in json.dumps(record)


def test_implicit_context_is_included_and_explicit_suppression_is_respected(capsys):
    try:
        try:
            raise OSError(5, 'private')
        except OSError:
            raise RuntimeError('wrapper')
    except RuntimeError:
        m.quarantine('original')
    assert [r['type'] for r in diagnostic(capsys)['causes']] == ['RuntimeError', 'OSError']


def test_suppressed_context_is_not_reconstructed(capsys):
    try:
        try:
            raise OSError(5, 'private')
        except OSError:
            raise RuntimeError('wrapper') from None
    except RuntimeError:
        m.quarantine('original')
    assert [r['type'] for r in diagnostic(capsys)['causes']] == ['RuntimeError']


@pytest.mark.parametrize('value', [True, -1, 4096, '16', object()])
def test_errno_is_bounded_integer_only(capsys, value):
    error = RuntimeError('private')
    error.errno = value
    try:
        raise error
    except RuntimeError:
        m.quarantine('original')
    assert diagnostic(capsys)['causes'][0]['errno'] is None


def test_untrusted_type_name_is_not_printed(capsys):
    kind = type('/data/private\nsecret', (RuntimeError,), {})
    try:
        raise kind('private')
    except RuntimeError:
        m.quarantine('original')
    assert diagnostic(capsys)['causes'][0]['type'] == 'UnknownError'


def test_chain_text_and_record_are_bounded(capsys):
    error = None
    for _ in range(20):
        following = RuntimeError('private-' + 'x' * 100000)
        following.__cause__ = error
        error = following
    try:
        raise error
    except RuntimeError:
        m.quarantine('original')
    record = diagnostic(capsys)
    assert len(record['causes']) == 6 and record['cause_chain_truncated']
    assert all(r['str_truncated'] for r in record['causes'])
    assert len(json.dumps(record)) <= 2048 and 'x' * 20 not in json.dumps(record)


def test_cyclic_cause_does_not_loop(capsys):
    error = RuntimeError('private')
    error.__cause__ = error
    try:
        raise error
    except RuntimeError:
        m.quarantine('original')
    record = diagnostic(capsys)
    assert len(record['causes']) == 1 and record['cause_chain_truncated']


@pytest.mark.parametrize('failure', [TypeError('serialization detail'), CancelledError('private cancellation')])
def test_diagnostic_serialization_failure_preserves_health_and_original_exception(capsys, monkeypatch, failure):
    def broken(*args, **kwargs):
        raise failure
    monkeypatch.setattr(m.json, 'dumps', broken)
    original = CancelledError('original cancellation')
    with pytest.raises(CancelledError) as caught:
        try:
            raise original
        except CancelledError:
            m.quarantine('first')
            raise
    assert caught.value is original and m._unhealthy_reason == 'first'
    record = diagnostic(capsys)
    assert record['diagnostic_unavailable'] is True
    with pytest.raises(m.WorkerUnhealthyError, match='^first$'):
        m.check_healthy()


def test_broken_exception_string_and_output_never_replace_first_reason(monkeypatch):
    class Broken(RuntimeError):
        def __str__(self):
            raise ValueError('private formatting detail')
    emit = Mock(side_effect=BrokenPipeError('private output detail'))
    monkeypatch.setattr('builtins.print', emit)
    try:
        raise Broken()
    except Broken:
        m.quarantine('first')
    m.quarantine('later')
    assert emit.call_count == 1 and 'diagnostic_unavailable' in emit.call_args.args[0]
    with pytest.raises(m.WorkerUnhealthyError, match='^first$'):
        m.check_healthy()
