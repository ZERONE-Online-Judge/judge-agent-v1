import sys
from pathlib import Path
import subprocess
import pytest
from app.executor import JudgeExecutor,PreparedChecker


def test_invalid_utf8_is_not_accepted_as_a_valid_replacement_character(tmp_path):
    executor=JudgeExecutor(tmp_path/'work',sandbox_mode='local')
    case={'display_order':1,'input_text':'','output_text':'\ufffd'}
    job={'submission':{'language':'python313'},'problem':{'time_limit_ms':1000,'memory_limit_mb':128}}
    result=executor._run_single_testcase([sys.executable,'-c',"import sys;sys.stdout.buffer.write(b'\\xff')"],tmp_path/'job',job,case,None,'source',None)
    assert result.result.status=='wrong_answer'
    assert '\udcff' not in result.result.message
    result.result.message.encode('utf-8')


def test_custom_checker_receives_exact_invalid_utf8_nul_and_newline_bytes(tmp_path,monkeypatch):
    executor=JudgeExecutor(tmp_path/'work',sandbox_mode='local')
    checker_dir=tmp_path/'job'/'checker';checker_dir.mkdir(parents=True)
    checker=PreparedChecker(['checker'],checker_dir)
    original=executor._run_command
    seen=[]
    def run(command,cwd,**kwargs):
        if command[0]=='checker':
            seen.append(Path(command[2]).read_bytes())
            return subprocess.CompletedProcess(command,0,'','')
        return original(command,cwd,**kwargs)
    monkeypatch.setattr(executor,'_run_command',run)
    raw=b'\x00\xff\r\n'
    case={'display_order':1,'input_text':'','output_text':'\ufffd'}
    job={'submission':{'language':'python313'},'problem':{'time_limit_ms':1000,'memory_limit_mb':128}}
    result=executor._run_single_testcase([sys.executable,'-c',"import sys;sys.stdout.buffer.write(bytes([0,255,13,10]))"],tmp_path/'job',job,case,checker,'source',None)
    assert result.result.status=='accepted'
    assert seen==[raw]
    assert not (checker_dir/'checker-cases'/'001').exists()


def test_valid_utf8_replacement_character_remains_accepted(tmp_path):
    executor=JudgeExecutor(tmp_path/'work',sandbox_mode='local')
    case={'display_order':1,'input_text':'','output_text':'\ufffd'}
    job={'submission':{'language':'python313'},'problem':{'time_limit_ms':1000,'memory_limit_mb':128}}
    result=executor._run_single_testcase([sys.executable,'-c',"import sys;sys.stdout.buffer.write(bytes([239,191,189]))"],tmp_path/'job',job,case,None,'source',None)
    assert result.result.status=='accepted'


@pytest.mark.parametrize(('input_bytes','expected_bytes','source','status'),[
    (b'\x00\xff\r\n', b'\x00\xff\r\n', 'import sys;sys.stdout.buffer.write(sys.stdin.buffer.read())', 'accepted'),
    (b'\xff', '\ufffd'.encode(), 'import sys;sys.stdout.buffer.write(sys.stdin.buffer.read())', 'wrong_answer'),
    (b'', b'\xff', 'import sys;sys.stdout.buffer.write(bytes([239,191,189]))', 'wrong_answer'),
    (b'\xef\xbb\xbf1\xc2\xa02', b'1 2', 'import sys;sys.stdout.buffer.write(sys.stdin.buffer.read())', 'accepted'),
])
def test_raw_object_input_and_expected_round_trip_without_changing_normalization(tmp_path,input_bytes,expected_bytes,source,status):
    executor=JudgeExecutor(tmp_path/'work',sandbox_mode='local')
    input_file=tmp_path/'input';input_file.write_bytes(input_bytes)
    expected_file=tmp_path/'expected';expected_file.write_bytes(expected_bytes)
    case={'display_order':1,'input_storage_key':str(input_file),'output_storage_key':str(expected_file)}
    job={'submission':{'language':'python313'},'problem':{'time_limit_ms':1000,'memory_limit_mb':128}}
    result=executor._run_single_testcase([sys.executable,'-c',source],tmp_path/'job',job,case,None,'source',None)
    assert result.result.status==status
    if result.result.message:result.result.message.encode('utf-8')


def test_custom_checker_receives_all_three_raw_streams(tmp_path,monkeypatch):
    executor=JudgeExecutor(tmp_path/'work',sandbox_mode='local')
    checker_dir=tmp_path/'job'/'checker';checker_dir.mkdir(parents=True)
    checker=PreparedChecker(['checker'],checker_dir)
    input_bytes=b'\xff\x00input\r\n';expected_bytes=b'\xfeexpected\n';actual_bytes=b'\x80actual\x00'
    input_file=tmp_path/'input';input_file.write_bytes(input_bytes)
    expected_file=tmp_path/'expected';expected_file.write_bytes(expected_bytes)
    original=executor._run_command
    seen=[]
    def run(command,cwd,**kwargs):
        if command[0]=='checker':
            seen.append(tuple(Path(path).read_bytes() for path in command[1:]))
            return subprocess.CompletedProcess(command,0,'','')
        return original(command,cwd,**kwargs)
    monkeypatch.setattr(executor,'_run_command',run)
    case={'display_order':1,'input_storage_key':str(input_file),'output_storage_key':str(expected_file)}
    job={'submission':{'language':'python313'},'problem':{'time_limit_ms':1000,'memory_limit_mb':128}}
    source='import sys;sys.stdout.buffer.write('+repr(actual_bytes)+')'
    result=executor._run_single_testcase([sys.executable,'-c',source],tmp_path/'job',job,case,checker,'source',None)
    assert result.result.status=='accepted'
    assert seen==[(input_bytes,actual_bytes,expected_bytes)]
