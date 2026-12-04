from concurrent.futures import CancelledError
from contextlib import contextmanager
from pathlib import Path
import subprocess
import pytest
from app.executor import JudgeExecutor


def test_small_url_objects_reserve_actual_storage_and_remain_outside_case_mount(tmp_path,monkeypatch):
    executor=JudgeExecutor(tmp_path/'work',sandbox_mode='isolate')
    folder=tmp_path/'job';folder.mkdir();(folder/'main').write_bytes(b'compiled')
    inp=tmp_path/'in';out=tmp_path/'out';inp.write_bytes(b'1 2\n');out.write_bytes(b'3\n')
    case={'display_order':1,'input_url':inp.as_uri(),'output_url':out.as_uri(),'input_storage_key':'input','output_storage_key':'expected'}
    job={'submission':{'language':'cpp17'},'problem':{'time_limit_ms':1000,'memory_limit_mb':64}}
    reservations=[]
    @contextmanager
    def memory(required):reservations.append(required);yield
    monkeypatch.setattr(executor,'_memory_stage',memory)
    def run(command,cwd,**kwargs):
        assert kwargs['stdin']=='1 2\n'
        assert {p.name for p in cwd.iterdir()}=={'main'}
        assert (folder/'.case-inputs'/'001'/'output.raw').read_bytes()==b'3\n'
        return subprocess.CompletedProcess(command,0,'3\n','')
    monkeypatch.setattr(executor,'_run_command',run)
    result=executor._run_single_testcase([str(folder/'main')],folder,job,case,None,'source',None)
    assert result.result.status=='accepted'
    assert reservations and reservations[0]<4096
    assert not (folder/'.case-inputs'/'001').exists()
    assert '_native_input_path' not in case and '_native_output_path' not in case


@pytest.mark.parametrize(('data','minimum','maximum'),[(b'abc',131,131),('a\U0001f600'.encode(),136,136),(b'a\xff',132,132)])
def test_spool_counts_decoded_width_instead_of_assuming_four_times_file_cap(tmp_path,data,minimum,maximum):
    executor=JudgeExecutor(tmp_path/'work',sandbox_mode='local')
    source=tmp_path/'source';source.write_bytes(data)
    case={'display_order':1,'input_storage_key':str(source)}
    size=executor._spool_case_text(tmp_path/'job',case,'input')
    assert minimum<=size<=maximum
    assert case['_native_input_path'].read_bytes()==data


def test_cancelled_spool_releases_private_files_before_any_program_runs(tmp_path,monkeypatch):
    executor=JudgeExecutor(tmp_path/'work',sandbox_mode='local')
    source=tmp_path/'source';source.write_bytes(b'x')
    calls=[]
    def cancelled():calls.append(1);return len(calls)>1
    executor._cancelled=cancelled
    monkeypatch.setattr(executor,'_run_command',lambda *_a,**_k:pytest.fail('cancelled spool launched child'))
    case={'display_order':1,'input_storage_key':str(source),'output_storage_key':str(source)}
    job={'submission':{'language':'cpp17'}}
    with pytest.raises(CancelledError):
        executor._run_single_testcase(['main'],tmp_path/'job',job,case,None,'source',None)
    assert not (tmp_path/'job'/'.case-inputs'/'001').exists()
