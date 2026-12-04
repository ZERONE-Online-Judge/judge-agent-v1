from contextlib import contextmanager
from io import BytesIO
from types import SimpleNamespace
import hashlib
import pytest
from app import editor_executor
from app.editor_executor import EditorExecutor
from app.memory_pool import ResourceCapacityError
from app.editor_protocol import pack
from app.judge_catalog import bundle_profile


def payload(memory_mb=1024,output_bytes=128*1024**2):
    return {**bundle_profile(),'format':'zoj-editor-execute-v1','operation_id':'a'*32,'job_kind':'verify','runtime':'runtime',
        'config':{'command':['/usr/bin/true'],'cpu_ms':1000,'memory_mb':memory_mb,'output_bytes':output_bytes,
        'wall_seconds':5,'output_file':'stdout','compile_language':None,'export_files':[]},
        'files':{'.input':{'base64':'','executable':False}}}


def setup(monkeypatch,tmp_path,value):
    archive=pack(value)
    monkeypatch.setattr(editor_executor,'settings',SimpleNamespace(work_root=tmp_path,internal_api_base_url='http://localhost/api',object_read_timeout_seconds=10,memory_budget_mb=None))
    monkeypatch.setattr(editor_executor,'resolve_object_url',lambda *_:'synthetic-object')
    monkeypatch.setattr(editor_executor,'urlopen',lambda *a,**kw:BytesIO(archive))
    monkeypatch.setattr(editor_executor,'physical_budget_mib',lambda *_:6144)
    instance=EditorExecutor.__new__(EditorExecutor);instance.capabilities=['editor-execute-v1'];instance.images={}
    return instance,{**bundle_profile(),'runtime':'runtime','input_url':'synthetic','input_sha256':hashlib.sha256(archive).hexdigest()}


def test_oversized_opaque_combination_is_capacity_failure_before_cpu_or_docker(monkeypatch,tmp_path):
    instance,job=setup(monkeypatch,tmp_path,payload(4096,512*1024**2))
    monkeypatch.setattr(editor_executor,'production_pool',lambda *_:pytest.fail('CPU held while waiting for memory'))
    monkeypatch.setattr(editor_executor.subprocess,'Popen',lambda *_a,**_k:pytest.fail('oversized child started'))
    with pytest.raises(ResourceCapacityError,match='resource_capacity_unavailable'):
        instance.execute(job)


def test_opaque_memory_is_reserved_before_cpu_and_keeps_declared_limit(monkeypatch,tmp_path):
    instance,job=setup(monkeypatch,tmp_path,payload())
    events=[]
    class Memory:
        def __init__(self,*_):pass
        @contextmanager
        def stage(self,required,cancelled):
            events.append(('memory',required));yield;events.append(('release-memory',required))
    class Cpu:
        @contextmanager
        def lease(self,cancelled):
            events.append(('cpu',None));yield (100,1);events.append(('release-cpu',None))
    monkeypatch.setattr(editor_executor,'MemoryPool',Memory)
    monkeypatch.setattr(editor_executor,'production_pool',lambda *_:Cpu())
    def run(value,cancelled,cpu=None):
        assert value['config']['memory_mb']==1024 and cpu==1
        events.append(('run',None));return {'status':'ok'}
    monkeypatch.setattr(instance,'_run_payload',run)
    assert instance.execute(job)=={'status':'ok'}
    assert [e[0] for e in events]==['memory','cpu','run','release-cpu','release-memory']
