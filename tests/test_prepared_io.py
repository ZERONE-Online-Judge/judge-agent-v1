"""Large bundles stay streamed and checker reuse never executes a compiler."""
from contextlib import contextmanager
from concurrent.futures import CancelledError
import hashlib
import io
import json
from pathlib import Path
import stat
import tracemalloc
import zipfile

import pytest
from app.executor import JudgeExecutor
from app.prepared_io import BundleReader, bundle_reader, prepared_checker
from app.prepared_protocol import (BUNDLE_FORMAT, CHECKER_FORMAT, checker_spec, identity, canonical, extract_checker)
from app.judge_catalog import runtime_profile_id


def archive(path, files, *, spec=None, edit=None):
    if spec:
        manifest={'format':CHECKER_FORMAT,'spec':spec,'key':identity(spec),'source_name':spec['source_name'],'entrypoint':'checker',
            'files':[{'path':n,'size':len(v),'sha256':hashlib.sha256(v).hexdigest(),'executable':n=='checker'}for n,v in files.items()]}
        prefix='files/'
    else:
        manifest={'format':BUNDLE_FORMAT,'files':sorted(files),'sizes':{n:len(v)for n,v in files.items()}}
        prefix='blobs/'
    if edit:edit(manifest)
    with zipfile.ZipFile(path,'w')as out:
        out.writestr('manifest.json',canonical(manifest))
        for name,content in files.items():out.writestr(prefix+name,content)
    path.chmod(0o600)
    return manifest


def descriptor(path):
    return {'sha256':hashlib.sha256(path.read_bytes()).hexdigest(),'size':path.stat().st_size,'url':'https://core.test/'+path.name}


def test_20mib_file_is_read_in_bounded_chunks(tmp_path):
    content=b'1234567890'*(2*1024**2);sha=hashlib.sha256(content).hexdigest();path=tmp_path/'large.zip'
    archive(path,{sha:content});del content
    tracemalloc.start()
    reader=BundleReader(path,[sha]);digest=hashlib.sha256();count=0
    with reader.open(sha,128*1024**2,lambda:None)as incoming:
        while block:=incoming.read(1024**2):digest.update(block);count+=len(block)
    _,peak=tracemalloc.get_traced_memory();tracemalloc.stop()
    assert count==20*1024**2 and digest.hexdigest()==sha
    assert peak<5*1024**2


def test_checker_package_is_reused_without_compile_and_cancel_is_preserved(tmp_path,monkeypatch):
    source_sha=hashlib.sha256(b'int main(){}').hexdigest()
    job={'package_files':[{'role':'checker','original_filename':'checker.cpp','url':'artifact://'+source_sha,
        'source_language':'cpp17','runtime_profile_id':runtime_profile_id('cpp17')}]}
    spec=checker_spec(job);path=tmp_path/'checker.zip';archive(path,{'checker':b'binary'},spec=spec)
    job['compiled_checker']={**descriptor(path),'key':identity(spec)}
    executor=JudgeExecutor(tmp_path/'work',sandbox_mode='local')
    @contextmanager
    def cached(*args,**kwargs):yield path
    monkeypatch.setattr('app.prepared_io.cached_archive',cached)
    monkeypatch.setattr(executor,'_run_compiler',lambda*a,**kw:pytest.fail('recompiled checker'))
    folder=tmp_path/'job';folder.mkdir()
    checker=prepared_checker(executor,folder,job)
    assert (checker.cwd/'checker').read_bytes()==b'binary'
    assert stat.S_IMODE((checker.cwd/'checker').stat().st_mode)==0o755
    folder2=tmp_path/'cancelled';folder2.mkdir()
    monkeypatch.setattr(executor,'_check_cancelled',lambda:(_ for _ in ()).throw(CancelledError()))
    with pytest.raises(CancelledError):prepared_checker(executor,folder2,job)


@pytest.mark.parametrize('mutation',[
    lambda m:m['files'][0].update(path='../escape'),
    lambda m:m['files'].append(m['files'][0]),
    lambda m:m.update(key='0'*64),
    lambda m:m['files'][0].update(sha256='0'*64),
    lambda m:m['files'][0].update(size=999),
])
def test_modified_or_unsafe_compiled_package_is_rejected(tmp_path,mutation):
    spec=checker_spec({'package_files':[{'role':'checker','original_filename':'checker.cpp','sha256':'a'*64,
        'source_language':'cpp17','runtime_profile_id':runtime_profile_id('cpp17')}]})
    path=tmp_path/'bad.zip';archive(path,{'checker':b'binary'},spec=spec,edit=mutation)
    with pytest.raises((ValueError,KeyError)):extract_checker(path,tmp_path/'out',spec)
    assert not (tmp_path/'escape').exists()


def test_bundle_setup_failure_falls_back_but_execution_error_is_not_swallowed(tmp_path,monkeypatch):
    path=tmp_path/'data.zip';sha=hashlib.sha256(b'data').hexdigest();archive(path,{sha:b'data'})
    executor=JudgeExecutor(tmp_path/'work',sandbox_mode='local')
    @contextmanager
    def cached(*args,**kwargs):yield path
    monkeypatch.setattr('app.prepared_io.cached_archive',cached)
    with bundle_reader(executor,{'disk_bundle':descriptor(path),'testcases':[{'input_url':'artifact://'+sha}]})as ready:
        assert ready is not executor
    with pytest.raises(RuntimeError,match='execution failed'):
        with bundle_reader(executor,{'disk_bundle':descriptor(path),'testcases':[{'input_url':'artifact://'+sha}]})as ready:
            raise RuntimeError('execution failed')
    with bundle_reader(executor,{'disk_bundle':descriptor(path),'testcases':[]})as ready:assert ready is executor
