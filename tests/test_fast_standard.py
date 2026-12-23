from concurrent.futures import CancelledError
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import standard_tokens as std, performance, native_file_io as native
from app.output_files import FileSnapshot
from test_native_bounded_memory import (base_harness, harness, checker_harness,
                                        reset_health, disk, opt_in, assert_clean)


@pytest.mark.parametrize('data,accepted', [
    (b'\r\n1 \t 2\n', True), (b'1 2', True), (b'1 2 3', False), (b'1', False),
    (b'1\x0b2', False), (b'1\x0c2', False), (b'1\x002', False), (b'1 2\xff', False),
    (b'', False), (b'1 2' + b' ' * std.MAX_BYTES, False),
])
def test_only_definite_matches_use_shortcut(tmp_path, data, accepted):
    with (tmp_path/'sample').open('w+b') as f:
        f.write(data)
        f.flush()
        with FileSnapshot(f.fileno()) as view:
            assert std.matches(std.tokens('1\n2'), view, None) is accepted
            assert f.tell() == len(data)
            if accepted:
                with pytest.raises(CancelledError):
                    std.matches(std.tokens('1\n2'), view, lambda: True)


def test_identity_requires_unique_sources_header_and_validated_artifacts():
    pairs = [('std-wcmp.cpp', std.WCMP), ('testlib.h', std.TESTLIB), ('input.in', 'x')]
    assert std.trusted('cpp17', pairs[0][0], pairs)
    for extra in [('testlib.h','bad'), ('bits.h','x'), ('stdio','x'), ('wcmp.cpp','x')]:
        assert not std.trusted('cpp17', pairs[0][0], pairs+[extra])
    spec = dict(language='cpp17', source_name=pairs[0][0],
                inputs=[dict(name=k, sha256=v) for k,v in pairs])
    doc = dict(files=[dict(path=k, sha256=v) for k,v in pairs])
    assert not std.prepared_build(spec, doc)
    doc['files'].append(dict(path='checker', size=12345, executable=True))
    assert std.prepared_build(spec, doc)
    doc['files'][1]['sha256'] = 'changed'
    assert not std.prepared_build(spec, doc)
    assert not std.local_build('cpp17', 'std-wcmp.cpp', b'wrong', [])


def test_blank_slots_never_contain_outputs(checker_harness):
    h = checker_harness
    object.__setattr__(h.checker, 'standard_tokens', True)
    h.value._performance = performance.Performance()
    h.value._testcase_memory_limit_mb = lambda *a: 2080
    with native.BlankReservations([{'display_order':1}]) as bank:
        h.value._blanks = bank
        for _ in range(3):
            result, _ = h.run_checker(expected='  answer \n')
            assert result.result.status == 'accepted'
            assert len(bank.free) == 1
            assert all(p.stat().st_size == 0 for p in Path(h.job/'checker/checker-cases').rglob('*.txt'))
            assert not any(e in ('capture', 'checker-run') for e in h.events)
        assert len({owner.owner for owner in h.owners}) == 1
        p = h.value._performance.result()
        assert p['fast_checks'] == 3 and p['isolated_checks'] == 0
        assert p['reservation_mib'] == 3584
    assert_clean(h)


@pytest.mark.parametrize('strict,text',[(True,'answer'), (False,'different'), (False,'답')])
def test_fallback_seals_original_data(checker_harness, strict, text):
    h = checker_harness
    object.__setattr__(h.checker, 'standard_tokens', True)
    h.run_checker(expected=text, strict=strict)
    assert h.state['checker_bytes']['expected'] == text.encode()
    assert h.state['checker_bytes']['actual'] == b'answer\n'
    assert_clean(h)


def test_performance_timelines_are_bounded_and_do_not_store_source():
    p = performance.Performance()
    for order in range(250):
        case = performance.Case(p)
        case.running, case.finished = p.start, p.start+20_000_000
        case.commit(SimpleNamespace(guest_cpu=4, timing=SimpleNamespace(
            cpu_seconds=.015, wall_seconds=.018), message='secret'), order)
    value = p.result()
    assert len(value['spans']) == 192 and value['attempts'] == 250
    assert value['lanes'] == [[4,250,3750]]
    assert 'secret' not in str(value)
