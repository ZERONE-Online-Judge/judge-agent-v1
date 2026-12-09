from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import contextmanager
import errno
import hashlib
import os
from pathlib import Path
import random
import shutil
import threading
from types import SimpleNamespace
import tracemalloc

import pytest

from app.executor import JudgeExecutor
import app.output_files as f


@contextmanager
def descriptor(body=b'', *, size=None):
    fd = os.memfd_create('output-files-unit', os.MFD_CLOEXEC)
    try:
        if size is not None: os.ftruncate(fd,size)
        offset = 0
        while offset < len(body):
            written=os.pwrite(fd,body[offset:offset+65536],offset)
            assert written>0,'Synthetic fixture write made no progress'
            offset+=written
        os.fchmod(fd,0o600)
        yield fd
    finally: os.close(fd)


@contextmanager
def snapshot(body=b'', *, size=None):
    with descriptor(body,size=size) as fd:
        with f.FileSnapshot(fd) as value: yield value, fd


def matches(expected, actual, origin=f.ExpectedOrigin.FILE_BACKED, **kwargs):
    with snapshot(expected) as (left,_), snapshot(actual) as (right,_):
        return f.outputs_match_files(left,right,expected_origin=origin,**kwargs)


def oracle(expected, actual, origin):
    left = expected.decode('utf-8-sig' if origin is f.ExpectedOrigin.FILE_BACKED else 'utf-8',errors='surrogateescape')
    right = actual.decode('utf-8',errors='surrogateescape')
    owner = SimpleNamespace(_normalized_output_lines=JudgeExecutor._normalized_output_lines)
    return JudgeExecutor._outputs_match(owner,left,right)


@pytest.mark.parametrize('expected,actual', [
    (b'',b''),(b' \r\n\t',b''),(b'a\nb',b'a \n b'),(b'a \n\t\nb ',b'a\n\nb'),
    (b'a\n\nb',b'a\nb'),(b'a\r\nb',b'a\nb'),(b'a\rb',b'ab'),
    (b'a\vb',b'a\nb'),(b'a\fb',b'a\nb'),(b'a\x00',b'a'),
    (b'\xff\xfe',b'\xff\xfe'),(b'\xff',b'\xef\xbf\xbd'),
    (b'\xef\xbb\xbfx',b'x'),(b'\xef\xbb\xbfx',b'\xef\xbb\xbfx'),
    (b'\xef\xbb\xbf\xef\xbb\xbfx',b'\xef\xbb\xbfx'),
    ('\u2003a\u00a0\n\tb\u202f'.encode(),b'a\n\tb'),
    ('a\u2028b'.encode(),b'a\nb'),('a\ufeff'.encode(),b'a'),
    ('😀\n漢字'.encode(),'😀 \n漢字\t'.encode()),
])
@pytest.mark.parametrize('origin',list(f.ExpectedOrigin))
def test_exact_existing_oracle_for_text_and_invalid_bytes(expected,actual,origin):
    assert matches(expected,actual,origin) == oracle(expected,actual,origin)


def test_file_bom_policy_and_inline_feff_are_explicitly_distinct():
    raw = '\ufeffvalue'.encode()
    assert matches(raw,b'value',f.ExpectedOrigin.FILE_BACKED)
    assert not matches(raw,b'value',f.ExpectedOrigin.INLINE_UTF8)
    assert matches(raw,raw,f.ExpectedOrigin.INLINE_UTF8)
    with snapshot(b'a') as (left,_),snapshot(b'a') as (right,_):
        with pytest.raises(ValueError): f.outputs_match_files(left,right,expected_origin='file')


@pytest.mark.parametrize('codepoint', [*range(9,14),*range(28,33),0x85,0xa0,0x1680,
    *range(0x2000,0x200b),0x2028,0x2029,0x202f,0x205f,0x3000])
def test_unicode_whitespace_class_matches_current_strip_rules(codepoint):
    space=chr(codepoint)
    left=(space+'a'+space+'\n'+space+'b'+space).encode()
    right=('a\n'+space+'b').encode()
    for origin in f.ExpectedOrigin:
        assert matches(left,right,origin)==oracle(left,right,origin)


@pytest.mark.parametrize('chunk',[1,2,3,4,7,31,65536])
def test_every_utf8_bom_invalid_and_whitespace_boundary_matches_oracle(monkeypatch,chunk):
    monkeypatch.setattr(f,'CHUNK_BYTES',chunk)
    left = '\ufeff \u2003😀\u00a0\t\n\n \ufeff漢字\u2028\r\nlast\t'.encode()+b'\xff\xe2\x82'
    right = '😀\n\n \ufeff漢字\nlast\t'.encode()+b'\xff\xe2\x82'
    for origin in f.ExpectedOrigin:
        assert matches(left,right,origin) == oracle(left,right,origin)


def test_seeded_unicode_and_raw_byte_matrix_matches_current_function(monkeypatch):
    monkeypatch.setattr(f,'CHUNK_BYTES',17)
    rng = random.Random(20703)
    tokens = [b'a',b'b',b' ',b'\n',b'\r',b'\t',b'\x00',b'\xff',b'\xc0',b'\xe2\x82',
              '\u001c'.encode(),'\u0085'.encode(),'\u00a0'.encode(),'\u2028'.encode(),
              '\ufeff'.encode(),'😀'.encode(),'漢'.encode()]
    for index in range(400):
        left = b''.join(rng.choice(tokens) for _ in range(rng.randrange(50)))
        right = left if index%4==0 else b''.join(rng.choice(tokens) for _ in range(rng.randrange(50)))
        if index%4==1: right = b' \n'+left+b' \r\n'
        for origin in f.ExpectedOrigin:
            assert matches(left,right,origin) == oracle(left,right,origin),(index,origin)


def test_long_line_astral_and_chunk_spanning_whitespace(monkeypatch):
    monkeypatch.setattr(f,'CHUNK_BYTES',1024)
    line = b'a'*100000+'😀'.encode()+b'a'*100000
    expected = b' \n'+line+b' '*(1024*4)+b'\n\nlast\t\n'
    actual = line+b'\n \t\nlast'
    assert matches(expected,actual)
    assert not matches(expected,line+b'\nlast')


def test_maximum_128mib_long_line_is_bounded_and_full_content_is_compared():
    size = f.FILE_LIMIT_BYTES
    with snapshot(size=size) as (left,lfd),snapshot(size=size) as (right,rfd):
        # Snapshot must be created after writes, so close these and re-open
        # duplicates below without allocating either full byte string.
        left.close(); right.close()
        os.pwrite(lfd,b' ',size-1); os.pwrite(rfd,b'\n',size-1)
        with f.FileSnapshot(lfd) as a,f.FileSnapshot(rfd) as b:
            tracemalloc.start()
            try:
                assert f.outputs_match_files(a,b,expected_origin=f.ExpectedOrigin.FILE_BACKED)
                _,peak = tracemalloc.get_traced_memory()
            finally: tracemalloc.stop()
            assert peak < 8*1024**2  # Python heap only; not a cgroup/page-cache proof.


def test_one_byte_over_file_limit_is_rejected():
    with descriptor(size=f.FILE_LIMIT_BYTES+1) as fd:
        with pytest.raises(f.SnapshotError,match='byte limit'): f.FileSnapshot(fd)


def test_short_reads_are_completed_and_offsets_do_not_move(monkeypatch):
    original = os.pread; calls = []
    def short(fd,count,offset):
        calls.append(count); assert count <= f.CHUNK_BYTES
        return original(fd,min(count,3),offset)
    monkeypatch.setattr(f.os,'pread',short)
    with snapshot(b'\xef\xbb\xbfabc \n def') as (left,fd):
        os.lseek(fd,5,os.SEEK_SET)
        assert left.read_at(1,7) == b'\xbb\xbfabc \n'
        assert os.lseek(fd,0,os.SEEK_CUR) == 5
        with snapshot(b'abc\n def') as (right,_):
            assert f.outputs_match_files(left,right,expected_origin=f.ExpectedOrigin.FILE_BACKED)
    assert calls


def test_unexpected_eof_cannot_accept_partial_snapshot(monkeypatch):
    with snapshot(b'abcdef') as (source,_):
        monkeypatch.setattr(f.os,'pread',lambda *a:b'')
        with pytest.raises(f.SnapshotError,match='ended before'): source.read_at(0,3)


@pytest.mark.parametrize('mutation',['write','truncate','chmod','hardlink'])
def test_snapshot_mutation_before_read_is_rejected(tmp_path,mutation):
    path = tmp_path/'input'; path.write_bytes(b'abc')
    with path.open('r+b') as stream:
        with f.FileSnapshot(stream.fileno()) as source:
            if mutation=='write': os.pwrite(stream.fileno(),b'x',0)
            elif mutation=='truncate': os.ftruncate(stream.fileno(),2)
            elif mutation=='chmod': path.chmod(0o400)
            else: os.link(path,tmp_path/'alias')
            with pytest.raises(f.SnapshotError,match='changed'): source.read_at(0,3)


def test_mutation_during_compare_is_rejected_not_wrong_answer(monkeypatch):
    with snapshot(b'a'*100) as (left,fd),snapshot(b'a'*100) as (right,_):
        original = os.pread; mutated = False
        def mutate(read_fd,count,offset):
            nonlocal mutated
            body = original(read_fd,count,offset)
            if not mutated:
                mutated = True; os.pwrite(fd,b'x',99)
            return body
        monkeypatch.setattr(f.os,'pread',mutate)
        with pytest.raises(f.SnapshotError,match='changed'):
            f.outputs_match_files(left,right,expected_origin=f.ExpectedOrigin.FILE_BACKED)


def test_source_handle_is_caller_owned_but_duplicate_has_explicit_lifetime():
    with descriptor(b'abc') as fd:
        source = f.FileSnapshot(fd)
        assert not os.get_inheritable(source._fd)
        source.close(); source.close()
        assert os.pread(fd,3,0) == b'abc'
        with pytest.raises(f.SnapshotError): source.read_at(0,0)


def test_public_snapshot_size_is_immutable():
    with snapshot(b'abcdef') as (source,_):
        with pytest.raises(AttributeError): source.size_bytes=1
        assert source.size_bytes==6


def test_close_during_operation_is_nonblocking_and_preserves_reader():
    with snapshot(b'abc') as (source,_):
        entered,release = threading.Event(),threading.Event()
        def worker():
            with source.operation():
                entered.set(); assert release.wait(3)
                return source.read_at(0,3)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(worker); assert entered.wait(3)
            with pytest.raises(f.SnapshotBusy): source.close()
            release.set(); assert future.result(timeout=3)==b'abc'


@pytest.mark.parametrize('chunk',[1,2,3,7,65536])
@pytest.mark.parametrize('origin',list(f.ExpectedOrigin))
def test_input_normalization_matches_exact_existing_transform(monkeypatch,chunk,origin):
    monkeypatch.setattr(f,'CHUNK_BYTES',chunk)
    body = '\ufeffA\u00a0B\ufeff😀\u00a0\r\n漢字'.encode()+b'\xff\xa0\xe2\x82'
    encoding = 'utf-8-sig' if origin is f.ExpectedOrigin.FILE_BACKED else 'utf-8'
    expected = body.decode(encoding,errors='surrogateescape').replace('\ufeff','').replace('\u00a0',' ').encode('utf-8',errors='surrogateescape')
    with snapshot(body) as (source,sfd),descriptor() as target:
        os.lseek(sfd,4,os.SEEK_SET); os.lseek(target,3,os.SEEK_SET)
        result = f.normalize_input_file(source,target,origin=origin)
        assert os.pread(target,len(expected),0)==expected
        assert result == f.NormalizedInput(len(expected),hashlib.sha256(expected).hexdigest())
        assert os.lseek(sfd,0,os.SEEK_CUR)==4 and os.lseek(target,0,os.SEEK_CUR)==3


def test_maximum_input_normalization_is_not_whole_buffered(tmp_path):
    if shutil.disk_usage(tmp_path).free < 2*f.FILE_LIMIT_BYTES: pytest.skip('Local temporary disk headroom')
    with descriptor(size=f.FILE_LIMIT_BYTES) as fd,(tmp_path/'normalized').open('w+b') as out:
        os.fchmod(out.fileno(),0o600)
        with f.FileSnapshot(fd) as source:
            tracemalloc.start()
            try:
                result=f.normalize_input_file(source,out.fileno(),origin=f.ExpectedOrigin.FILE_BACKED)
                _,peak=tracemalloc.get_traced_memory()
            finally: tracemalloc.stop()
            assert result.size_bytes==f.FILE_LIMIT_BYTES and out.seek(0,os.SEEK_END)==f.FILE_LIMIT_BYTES
            assert peak < 8*1024**2


@pytest.mark.parametrize('phase',['compare','normalize'])
def test_cancellation_does_not_leak_operations_or_partial_input(phase):
    event=threading.Event(); calls=0
    def cancelled():
        nonlocal calls
        calls+=1
        return calls>=5
    with snapshot(b'a'*(f.CHUNK_BYTES*2)) as (source,_),descriptor() as target:
        if phase=='normalize':
            with pytest.raises(CancelledError): f.normalize_input_file(source,target,origin=f.ExpectedOrigin.FILE_BACKED,cancelled=cancelled)
            assert os.fstat(target).st_size==0
        else:
            with snapshot(b'a'*(f.CHUNK_BYTES*2)) as (actual,_):
                with pytest.raises(CancelledError): f.outputs_match_files(source,actual,expected_origin=f.ExpectedOrigin.FILE_BACKED,cancelled=cancelled)
        assert source._active==0
        source.close()


def test_partial_pwrite_and_enospc_rollback(monkeypatch):
    original=os.pwrite
    with snapshot(b'x'*100) as (source,_),descriptor() as target:
        monkeypatch.setattr(f.os,'pwrite',lambda fd,body,off:original(fd,body[:7],off))
        result=f.normalize_input_file(source,target,origin=f.ExpectedOrigin.FILE_BACKED)
        assert result.size_bytes==100 and os.pread(target,100,0)==b'x'*100
    with snapshot(b'x'*(f.CHUNK_BYTES*2)) as (source,_),descriptor() as target:
        def fail(fd,body,offset):
            if offset: raise OSError(errno.ENOSPC,'synthetic full disk')
            return original(fd,body,offset)
        monkeypatch.setattr(f.os,'pwrite',fail)
        with pytest.raises(OSError) as error: f.normalize_input_file(source,target,origin=f.ExpectedOrigin.FILE_BACKED)
        assert error.value.errno==errno.ENOSPC and os.fstat(target).st_size==0


def test_short_read_cancellation_releases_operation(monkeypatch):
    original=os.pread; event=threading.Event()
    with snapshot(b'abcdef') as (source,_):
        def one_byte(fd,count,offset):
            result=original(fd,1,offset); event.set(); return result
        monkeypatch.setattr(f.os,'pread',one_byte)
        with pytest.raises(CancelledError): source.read_at(0,6,cancelled=event.is_set)
        assert source._active==0


def test_cancel_during_final_fsync_rolls_back_input(monkeypatch):
    original=os.fsync; event=threading.Event()
    def cancel(fd): original(fd); event.set()
    with snapshot(b'input') as (source,_),descriptor() as target:
        monkeypatch.setattr(f.os,'fsync',cancel)
        with pytest.raises(CancelledError):
            f.normalize_input_file(source,target,origin=f.ExpectedOrigin.FILE_BACKED,cancelled=event.is_set)
        assert os.fstat(target).st_size==0


def test_zero_pwrite_and_unknown_cleanup_are_never_partial_success(monkeypatch):
    original=os.pwrite
    with snapshot(b'input') as (source,_),descriptor() as target:
        monkeypatch.setattr(f.os,'pwrite',lambda *a:0)
        with pytest.raises(OSError) as error: f.normalize_input_file(source,target,origin=f.ExpectedOrigin.FILE_BACKED)
        assert error.value.errno==errno.EIO and os.fstat(target).st_size==0
    monkeypatch.setattr(f.os,'pwrite',original)
    with snapshot(b'input') as (source,_),descriptor() as target:
        def mutate(fd,body,offset):
            result=original(fd,body,offset); os.fchmod(fd,0o400); return result
        monkeypatch.setattr(f.os,'pwrite',mutate)
        with pytest.raises(f.SnapshotError,match='cleanup is unconfirmed'):
            f.normalize_input_file(source,target,origin=f.ExpectedOrigin.FILE_BACKED)
        assert os.fstat(target).st_size>0  # Caller-owned evidence, not an accepted/truncated result.


def test_destination_contract_rejects_append_nonempty_and_self():
    with snapshot(b'a') as (source,sfd),descriptor(b'not-empty') as target:
        with pytest.raises(f.SnapshotError): f.normalize_input_file(source,target,origin=f.ExpectedOrigin.FILE_BACKED)
        with pytest.raises(f.SnapshotError): f.normalize_input_file(source,sfd,origin=f.ExpectedOrigin.FILE_BACKED)
    with snapshot() as (source,sfd),descriptor() as target:
        import fcntl
        fcntl.fcntl(target,fcntl.F_SETFL,fcntl.fcntl(target,fcntl.F_GETFL)|os.O_APPEND)
        with pytest.raises(f.SnapshotError,match='non-append'): f.normalize_input_file(source,target,origin=f.ExpectedOrigin.FILE_BACKED)
        with pytest.raises(f.SnapshotError,match='source'): f.normalize_input_file(source,sfd,origin=f.ExpectedOrigin.FILE_BACKED)


def test_destination_fd_reuse_cannot_write_or_truncate_a_foreign_file(monkeypatch):
    original=os.pwrite
    with snapshot(b'normalized-input') as (source,_),descriptor() as target,descriptor(b'foreign') as other:
        replaced=False
        def replace(fd,body,offset):
            nonlocal replaced
            if not replaced:
                replaced=True
                os.close(target); os.dup2(other,target)
            return original(fd,body,offset)
        monkeypatch.setattr(f.os,'pwrite',replace)
        with pytest.raises(f.SnapshotError,match='descriptor was closed or replaced'):
            f.normalize_input_file(source,target,origin=f.ExpectedOrigin.FILE_BACKED)
        assert os.pread(other,7,0)==b'foreign'


def test_repeated_operations_close_every_owned_duplicate():
    before=len(list(Path('/proc/self/fd').iterdir()))
    for index in range(80):
        assert matches(b' \na \n b\t',b'a\n b')
        with snapshot(b'\xef\xbb\xbfx\xc2\xa0y') as (source,_),descriptor() as target:
            assert f.normalize_input_file(source,target,origin=f.ExpectedOrigin.FILE_BACKED).size_bytes==3
    assert len(list(Path('/proc/self/fd').iterdir()))==before


def test_new_helper_has_no_production_callers():
    root=Path(__file__).parents[1]
    for name in ('executor.py','main.py','settings.py','memory_pool.py','native_taskfs_pool.py'):
        assert 'output_files' not in (root/'app'/name).read_text()
    assert '"output_files.py"' in (root/'app/runtime_policy.py').read_text()
    from app.version import AGENT_VERSION
    from scripts.check_agent_version import version_precedence
    assert version_precedence(AGENT_VERSION) >= version_precedence('0.4.2-dev.3')
