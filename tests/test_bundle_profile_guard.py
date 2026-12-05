import base64
from copy import deepcopy
import gzip
import hashlib
import json
import pytest

from app.executor import JudgeExecutor
from app.judge_catalog import CATALOG_ID,CATALOG_DIGEST,PROFILES,assignment_profile,runtime_profile_id


def fixtures(language='cpp17'):
    content=b'current checker source'
    original_case={'testcase_id':'case-current','display_order':1,'input_storage_key':'objects/input-current',
        'output_storage_key':'objects/expected-current','input_url':'https://private/input?token=SECRET',
        'output_url':'https://private/expected?token=SECRET','time_limit_ms_override':None,'memory_limit_mb_override':None}
    original_asset={'role':'checker','asset_id':'asset-current','storage_key':'objects/checker-current',
        'original_filename':'Main'+PROFILES[language]['sourceExtension'],'url':'https://private/checker?token=SECRET',
        'sha256':hashlib.sha256(content).hexdigest(),'source_language':language,'runtime_profile_id':runtime_profile_id(language)}
    job={**assignment_profile('cpp17'),'submission':{'language':'cpp17','source_code':'current submission'},
        'bundle_url':'https://private/bundle?token=SECRET','testcases':[original_case],'package_files':[original_asset]}
    bundled_case={k:v for k,v in original_case.items() if k not in {'input_url','output_url'}}
    bundled_case.update(input_text='1 2\n',output_text='3\n')
    bundled_asset={k:v for k,v in original_asset.items() if k!='url'}
    bundled_asset['inline_bytes_b64']=base64.b64encode(content).decode()
    bundle={'catalog_id':CATALOG_ID,'catalog_digest':CATALOG_DIGEST,'testcases':[bundled_case],'package_files':[bundled_asset]}
    return job,bundle


def hydrate(tmp_path,monkeypatch,job,bundle):
    runner=JudgeExecutor(tmp_path,sandbox_mode='local')
    monkeypatch.setattr(runner,'_read_object_bytes',lambda *_a,**_k:gzip.compress(json.dumps(bundle).encode()))
    runner._hydrate_job_bundle(job)


@pytest.mark.parametrize('language',list(PROFILES))
def test_current_typed_bundle_preserves_immutable_original_refs(tmp_path,monkeypatch,language):
    job,bundle=fixtures(language);cases=job['testcases'];assets=job['package_files'];original=deepcopy(job)
    hydrate(tmp_path,monkeypatch,job,bundle)
    assert job['testcases'][0]['input_text']=='1 2\n'
    assert job['package_files'][0]['inline_bytes_b64']==bundle['package_files'][0]['inline_bytes_b64']
    assert job['testcases'][0]['input_url']==original['testcases'][0]['input_url']
    assert job['package_files'][0]['url']==original['package_files'][0]['url']
    assert cases==original['testcases'] and assets==original['package_files']
    assert job['submission']==original['submission']


@pytest.mark.parametrize('kind',['missing-catalog','wrong-catalog','missing-digest','wrong-digest','wrong-primary',
    'untyped-language','untyped-profile','legacy-language','wrong-checker-profile','wrong-storage','wrong-case-id',
    'changed-limit','missing-case','duplicate-case','changed-filename','changed-checker-bytes','malformed-base64'])
def test_invalid_bundle_falls_back_atomically_without_losing_refs(tmp_path,monkeypatch,capsys,kind):
    job,bundle=fixtures();cases=job['testcases'];assets=job['package_files'];original=deepcopy(job)
    if kind=='missing-catalog':bundle.pop('catalog_id')
    elif kind=='wrong-catalog':bundle['catalog_id']='old'
    elif kind=='missing-digest':bundle.pop('catalog_digest')
    elif kind=='wrong-digest':bundle['catalog_digest']='0'*64
    elif kind=='wrong-primary':bundle['runtime_profile_id']=runtime_profile_id('python313')
    elif kind=='untyped-language':bundle['package_files'][0].pop('source_language')
    elif kind=='untyped-profile':bundle['package_files'][0].pop('runtime_profile_id')
    elif kind=='legacy-language':bundle['package_files'][0]['source_language']='python3'
    elif kind=='wrong-checker-profile':bundle['package_files'][0]['runtime_profile_id']=runtime_profile_id('python313')
    elif kind=='wrong-storage':bundle['testcases'][0]['input_storage_key']='objects/old-input'
    elif kind=='wrong-case-id':bundle['testcases'][0]['testcase_id']='old-case'
    elif kind=='changed-limit':bundle['testcases'][0]['time_limit_ms_override']=15000
    elif kind=='missing-case':bundle['testcases']=[]
    elif kind=='duplicate-case':bundle['testcases']*=2
    elif kind=='changed-filename':bundle['package_files'][0]['original_filename']='old.cc'
    elif kind=='changed-checker-bytes':bundle['package_files'][0]['inline_bytes_b64']=base64.b64encode(b'old checker source').decode()
    elif kind=='malformed-base64':bundle['package_files'][0]['inline_bytes_b64']='SECRET?invalid'
    hydrate(tmp_path,monkeypatch,job,bundle)
    assert job==original
    assert job['testcases'] is cases and job['package_files'] is assets
    assert 'SECRET' not in capsys.readouterr().out


def test_data_only_current_bundle_keeps_original_checker_metadata(tmp_path,monkeypatch):
    job,bundle=fixtures();assets=job['package_files'];bundle.pop('package_files')
    hydrate(tmp_path,monkeypatch,job,bundle)
    assert job['testcases'][0]['output_text']=='3\n'
    assert job['package_files'] is assets


def test_unversioned_assignment_never_applies_a_current_bundle(tmp_path,monkeypatch):
    job,bundle=fixtures();job.pop('runtime_profile_id');original=deepcopy(job)
    hydrate(tmp_path,monkeypatch,job,bundle)
    assert job==original


def test_null_optional_text_is_not_treated_as_a_current_inline_body(tmp_path,monkeypatch):
    job,bundle=fixtures();job['testcases'][0].update(input_text=None,output_text=None)
    hydrate(tmp_path,monkeypatch,job,bundle)
    assert job['testcases'][0]['input_text']=='1 2\n'


def test_same_case_ids_from_a_stale_testcase_set_version_fall_back(tmp_path,monkeypatch):
    job,bundle=fixtures();job['testcase_set']={'testcase_set_id':'set','version':3}
    bundle['testcase_set']={'testcase_set_id':'set','version':2}
    original=deepcopy(job)
    hydrate(tmp_path,monkeypatch,job,bundle)
    assert job==original


def test_even_current_bundle_cannot_inject_cases_absent_from_the_assignment(tmp_path,monkeypatch):
    job,bundle=fixtures();job['testcases']=[];original=deepcopy(job)
    hydrate(tmp_path,monkeypatch,job,bundle)
    assert job==original


def test_explicit_null_assets_are_not_accepted_as_a_data_only_bundle(tmp_path,monkeypatch):
    job,bundle=fixtures();bundle['package_files']=None;original=deepcopy(job)
    hydrate(tmp_path,monkeypatch,job,bundle)
    assert job==original
