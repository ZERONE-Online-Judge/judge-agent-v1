import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
import os
import pytest
from app.editor_protocol import FORMAT, pack
from app.editor_executor import EditorExecutor
from app import editor_executor
from app.judge_catalog import bundle_profile, CATALOG_ID, CATALOG_DIGEST, runtime_profile_id, TOOLS
from app.runtime_policy import compilation_plan, execution_environment, with_runtime_limits


def wire(files, command, **extra):
    config={'command':command,'cpu_ms':1000,'memory_mb':128,'output_bytes':1048576,'wall_seconds':8,
            'output_file':'stdout','compile_language':None,'export_files':[], **extra}
    if config.get('compile_language'):
        config['language_profile_id']=runtime_profile_id(config['compile_language'])
        config.setdefault('environment',execution_environment(config['compile_language'],'/work/run'))
    files={'.input':b'', **files}
    return {**bundle_profile(), 'format':FORMAT,'operation_id':uuid4().hex,'job_kind':'verify','runtime':'runtime','config':config,
            'files':{name:{'base64':base64.b64encode(value[0] if isinstance(value,tuple) else value).decode(),
                          'executable':value[1] if isinstance(value,tuple) else False} for name,value in files.items()}}


@pytest.fixture
def native(tmp_path,monkeypatch):
    if os.environ.get('RUN_EDITOR_EXECUTOR_TESTS')!='1':
        pytest.skip('Actual Editor Docker runtime images required')
    requested_node = os.getenv('JUDGE_NODE_NAME', '')
    node_name = requested_node if requested_node.startswith('catalog-smoke-editor-ci-') else 'catalog-smoke-editor-ci-'+uuid4().hex
    monkeypatch.setattr(editor_executor,'settings',SimpleNamespace(node_name=node_name,work_root=tmp_path/'work',internal_api_base_url='http://localhost/api',object_read_timeout_seconds=10,
                         memory_budget_mb=None,
                         editor_runtime_image=os.getenv('JUDGE_EDITOR_RUNTIME_IMAGE','zoj-editor-runtime:catalog-'+CATALOG_DIGEST[:24]),
                         editor_renderer_image=os.getenv('JUDGE_EDITOR_RENDERER_IMAGE','zoj-editor-renderer:catalog-'+CATALOG_DIGEST[:24])))
    executor=EditorExecutor()
    assert executor.capabilities, 'Build both Editor execution images'
    def run(value,cancelled=lambda:False):
        archive=pack(value);path=tmp_path/(uuid4().hex+'.zip');path.write_bytes(archive)
        return executor.execute({**bundle_profile('editor-'+value['runtime']+'-v2'), 'input_url':path.as_uri(),'input_sha256':hashlib.sha256(archive).hexdigest(),'runtime':value['runtime']},cancelled)
    return run


def test_editor_tasks_never_call_the_contest_executor(monkeypatch):
    from app.main import judge_one
    from unittest.mock import Mock
    client,judge,tools=Mock(),Mock(),Mock()
    tools.execute.return_value={'status':'ok'}
    job={'task_type':'editor-execute-v1','judge_job_id':'task','lease_token':'lease'}
    judge_one(client,judge,job,tools)
    judge.judge.assert_not_called();client.report_result.assert_not_called()
    client.report_editor_result.assert_called_once_with('task','lease',result={'status':'ok'})


def test_unready_runtime_does_not_advertise_editor_support(monkeypatch):
    monkeypatch.setattr(editor_executor.subprocess,'run',lambda *a,**kw:SimpleNamespace(returncode=1,stdout=''))
    assert EditorExecutor('missing','missing').capabilities==[]


def test_native_cpp_compiles_transfers_artifact_and_runs(native):
    value=wire({'main.cpp':b'#include <cstdio>\nint main(){int a,b;scanf("%d %d",&a,&b);printf("%d\\n",a+b);}'},['g++','-O2','main.cpp','-o','program'],compile_language='cpp17',cpu_ms=30000,memory_mb=2048,wall_seconds=60)
    compiled=native(value);assert compiled['status']=='ok' and compiled['exit_code']==0
    binary=base64.b64decode(compiled['artifacts']['program'])
    result=native(wire({'program':(binary,True),'.input':b'40 2\n'},['./program']))
    assert base64.b64decode(result['output_base64'])==b'42\n' and result['cpu_ms']>0


def test_native_python_limits_and_host_isolation(native):
    attack=b'''import os,socket
from pathlib import Path
assert not Path('/var/run/docker.sock').exists()
assert 'JUDGE_NODE_SECRET' not in os.environ
try: Path('/control/.editor-job.json').read_text(); raise AssertionError('read supervisor config')
except PermissionError: pass
try: socket.create_connection(('1.1.1.1',443),timeout=.1); raise AssertionError('network access')
except OSError: pass
print('SAFE')
'''
    result=native(wire({'safe.py':attack},[TOOLS['python311'],'safe.py']))
    assert result['exit_code']==0 and base64.b64decode(result['output_base64'])==b'SAFE\n'
    result=native(wire({'loop.py':b'while True: pass'},[TOOLS['python311'],'loop.py'],cpu_ms=250))
    assert result['status']=='time-limit' and result['cpu_ms']>=240
    result=native(wire({'memory.py':b'a=[]\nwhile True: a.append(bytearray(1024*1024))\n'},[TOOLS['python311'],'memory.py'],memory_mb=32))
    assert result['status']=='memory-limit'


@pytest.mark.parametrize("stream", ["stdout", "stderr", "answer.out"])
@pytest.mark.parametrize(("extra", "expected"), [(0, "ok"), (2, "output-limit")])
def test_native_output_boundary_including_caught_efbig(native, stream, extra, expected):
    limit = 4096
    code = f"""
import errno
import os

stream = {stream!r}
descriptor = (1 if stream == "stdout" else 2 if stream == "stderr"
              else os.open(stream, os.O_WRONLY | os.O_CREAT, 0o600))
remaining = {limit + extra}
while remaining:
    try:
        remaining -= os.write(descriptor, b"x" * remaining)
    except OSError as error:
        if error.errno != errno.EFBIG:
            raise
        break
""".encode()
    output_file = "answer.out" if stream == "answer.out" else "stdout"
    result = native(wire({"run.py": code}, [TOOLS["python311"], "run.py"], output_bytes=limit, output_file=output_file))
    assert result["status"] == expected
    assert result["exit_code"] == 0
    assert base64.b64decode(result["output_base64"]) == (b"" if stream == "stderr" else b"x" * limit)


def test_native_interactive_execution_keeps_actor_separate(native):
    value=wire({'solution/sum.py':b"x=int(input())\nfrom pathlib import Path\nfor name in ['/control/.editor-job.json','/control/.solution-metrics','/control/.actor-metrics','/streams/.interactor-log']:\n    try:\n        Path(name).read_bytes()\n        raise AssertionError('read private supervisor/actor data')\n    except PermissionError:\n        pass\n    try:\n        Path(name).write_bytes(b'FAKE')\n        raise AssertionError('wrote private supervisor/actor data')\n    except PermissionError:\n        pass\nprint(x*2,flush=True)\n",
                'interactor/actor.py':b"import sys\n# The candidate receives its input only after this real private log exists.\nsys.stderr.write('PRIVATE_ACTOR_MARKER\\n');sys.stderr.flush()\nx=int(open(sys.argv[1]).read());print(x,flush=True)\nans=int(input());assert ans==2*x\n",
                'interactor/input':b'21\n','interactor/answer':b'42\n'},[TOOLS['python311'],'sum.py'],interactive=True,interactor_command=[TOOLS['python311'],'actor.py','input','transcript','answer'])
    result=native(value);assert result['status']=='ok' and result['exit_code']==0 and result['interactor_exit_code']==0
    assert result['interactor_log']=='PRIVATE_ACTOR_MARKER\n'
    assert result['cpu_ms']>0


def test_native_pdf_export_is_bounded_and_offline(native):
    value=wire({'statement.tex':b'\\documentclass{article}\n\\begin{document}Hello $a+b$\\end{document}'},
               ['xelatex','-no-shell-escape','-halt-on-error','-interaction=nonstopmode','statement.tex'],cpu_ms=60000,memory_mb=1024,wall_seconds=90,export_files=['statement.pdf'])
    value['runtime']='renderer';value['job_kind']='render';value.update(bundle_profile('editor-renderer-v2'))
    result=native(value)
    assert result['status']=='ok' and result['exit_code']==0
    assert base64.b64decode(result['artifacts']['statement.pdf']).startswith(b'%PDF-')


def test_cancelled_native_task_leaves_no_work_files(native):
    with pytest.raises(RuntimeError,match='취소'):
        native(wire({'loop.py':b'while True:pass'},[TOOLS['python311'],'loop.py']),lambda:True)
    root = editor_executor.settings.work_root
    assert not root.exists(), "A pre-cancelled task must not materialize its work root"
    assert not list(root.glob("editor-task-*"))
    assert not list((root/".workspace-registry").glob("*.json"))


def test_editor_inputs_use_the_configured_private_object_proxy(monkeypatch):
    def inspect_image(args, **kw):
        query=args[-1]
        value='v1' if 'zoj.taskfs.supervisor' in query else CATALOG_ID if 'zoj.catalog_id' in query else CATALOG_DIGEST if 'zoj.catalog_digest' in query else 'v2' if 'index' in query else 'sha256:'+'a'*64
        return SimpleNamespace(returncode=0,stdout=value)
    monkeypatch.setattr(editor_executor.subprocess,'run',inspect_image)
    monkeypatch.setenv('JUDGE_OBJECT_URL_ORIGINS','https://zoj.kr')
    monkeypatch.setattr(editor_executor,'settings',SimpleNamespace(internal_api_base_url='https://10.10.10.110:6443/api',object_read_timeout_seconds=10,editor_runtime_image='runtime',editor_renderer_image='renderer'))
    def read(target,timeout):
        assert target=='https://10.10.10.110:6443/minio/private/test?signature=unchanged'
        raise RuntimeError('private proxy checked')
    monkeypatch.setattr(editor_executor,'urlopen',read)
    with pytest.raises(RuntimeError,match='private proxy checked'):
        EditorExecutor().execute({**bundle_profile(), 'runtime':'runtime','input_url':'https://zoj.kr/minio/private/test?signature=unchanged'})


def test_startup_cleanup_removes_only_own_labelled_editor_runs(monkeypatch):
    calls=[]
    def execute(args,**kw):
        calls.append(args)
        return SimpleNamespace(stdout='a'*12+'\n',returncode=0)
    monkeypatch.setattr(editor_executor.subprocess,'run',execute)
    editor_executor.cleanup_editor_containers('approved-node')
    assert calls[0]==['docker','ps','-aq','--filter','label=zoj.editor.node=approved-node','--filter','name=zoj-editor-task-']
    assert calls[1]==['docker','rm','-fv','a'*12]
    assert len(calls)==2

@pytest.mark.parametrize('language',['pypy3','kotlin'])
def test_native_icpc_compiler_artifact_and_execution(native,language):
    if language=='pypy3':
        name='sum.py';code=b'a,b=map(int,input().split());print(a+b)\n'
    else:
        name='Main.kt';code=b'fun main(){val(a,b)=readln().split(" ").map{it.toLong()};println(a+b)}'

    plan=compilation_plan(language,Path('.'),source_name=name)
    compiled=native(wire({name:code},plan.compile,compile_language=language,cpu_ms=120000,memory_mb=2048,wall_seconds=180,output_bytes=64*1024*1024))
    assert compiled['status']=='ok' and compiled['exit_code']==0,compiled
    files={name:code,'.input':b'40 2\n'}
    if language=='kotlin':
        assert set(compiled['artifacts'])=={'program.jar'}
        files['program.jar']=base64.b64decode(compiled['artifacts']['program.jar'])
        command=with_runtime_limits(plan.run,256)
    else:
        command=plan.run
    result=native(wire(files,command,memory_mb=256,cpu_ms=2000))
    assert result['status']=='ok' and result['exit_code']==0,result
    assert base64.b64decode(result['output_base64'])==b'42\n'
    assert result['cpu_ms']>0 and result['memory_kb']>0


@pytest.mark.parametrize(("compile_language","expected"), [("csharp",1024),("cpp17",128),(None,128)])
def test_native_compiler_descriptor_allowance_is_scoped(native,compile_language,expected):
    value=wire({},[TOOLS["python311"],"-c","import resource; print(resource.getrlimit(resource.RLIMIT_NOFILE)[0])"],
               compile_language=compile_language,cpu_ms=30000,memory_mb=128)
    result=native(value)
    assert result["status"]=="ok" and result["exit_code"]==0,result
    assert base64.b64decode(result["output_base64"])==str(expected).encode()+b"\n"


@pytest.mark.parametrize(("language","expected"), [("csharp","nofile=1024:1024"),("cpp17","nofile=256:256"),(None,"nofile=256:256")])
def test_only_csharp_compile_raises_the_container_descriptor_cap(monkeypatch,tmp_path,language,expected,simulated_editor_taskfs):
    from io import BytesIO
    value=wire({},[TOOLS["python311"],"-c","pass"],compile_language=language)
    archive=pack(value)
    monkeypatch.setattr(editor_executor,"settings",SimpleNamespace(work_root=tmp_path,internal_api_base_url="http://localhost/api",object_read_timeout_seconds=10,memory_budget_mb=None))
    monkeypatch.setattr(editor_executor,"resolve_object_url",lambda *args:"synthetic-object")
    monkeypatch.setattr(editor_executor,"urlopen",lambda *args,**kwargs:BytesIO(archive))
    calls=[]
    def create(args,**kwargs):
        calls.append(args)
        return simulated_editor_taskfs(args,**kwargs)
    monkeypatch.setattr(editor_executor.subprocess,"run",create)
    def capture(args,**kwargs):
        assert args[:4]==['docker','start','-a','-i']
        raise RuntimeError("captured isolated launch")
    monkeypatch.setattr(editor_executor.subprocess,"Popen",capture)
    instance=EditorExecutor.__new__(EditorExecutor);instance.images={"runtime":"sha256:"+"a"*64};instance.capabilities=["editor-execute-v1"]
    with pytest.raises(RuntimeError,match="captured isolated launch"):
        instance._execute({**bundle_profile(),"runtime":"runtime","input_url":"unused","input_sha256":hashlib.sha256(archive).hexdigest()},lambda:False)
    assert expected in calls[0]
    assert "--network=none" in calls[0] and "--read-only" in calls[0] and "--pids-limit=128" in calls[0]


def test_precancelled_task_reads_no_payload_and_creates_no_owned_workspace(tmp_path, monkeypatch):
    from io import BytesIO
    root = tmp_path/"not-created"
    monkeypatch.setattr(editor_executor,"settings",SimpleNamespace(
        work_root=root,internal_api_base_url="http://localhost/api",
        object_read_timeout_seconds=10,memory_budget_mb=None))
    monkeypatch.setattr(editor_executor,"resolve_object_url",lambda *args:"synthetic-object")
    class UnreadPayload(BytesIO):
        def read(self,*args):
            pytest.fail("A pre-cancelled task consumed payload bytes")
    monkeypatch.setattr(editor_executor,"urlopen",lambda *args,**kwargs:UnreadPayload(b"unused"))
    instance=EditorExecutor.__new__(EditorExecutor)
    instance.images={"runtime":"sha256:"+"a"*64}
    instance.capabilities=["editor-execute-v1"]
    with pytest.raises(RuntimeError,match="취소"):
        instance.execute({**bundle_profile(),"runtime":"runtime",
                          "input_url":"unused","input_sha256":"a"*64},lambda:True)
    assert not root.exists()
    assert not list(root.glob("editor-task-*"))
    assert not list((root/".workspace-registry").glob("*.json"))


@pytest.mark.parametrize("requested_node",["catalog-smoke-editor-ci-fixture","judge-demo"])
def test_native_fixture_preserves_optional_memory_budget(tmp_path, monkeypatch, requested_node):
    import sys
    from app.settings import Settings
    captured = {}
    class ConfiguredRuntime:
        capabilities = ["editor-execute-v1"]
        def __init__(self):
            # Exercise the gated fixture setup without launching Docker. Real
            # CI cases must reach execution rather than fail on settings drift.
            captured["budget"] = editor_executor.settings.memory_budget_mb
            captured["node"] = editor_executor.settings.node_name
    monkeypatch.setenv("JUDGE_NODE_NAME",requested_node)
    monkeypatch.setenv("RUN_EDITOR_EXECUTOR_TESTS","1")
    monkeypatch.setattr(sys.modules[__name__],"EditorExecutor",ConfiguredRuntime)
    native.__wrapped__(tmp_path,monkeypatch)
    assert "memory_budget_mb" in Settings.__dataclass_fields__
    assert captured["budget"] is None
    assert captured["node"].startswith("catalog-smoke-editor-ci-")
    assert (captured["node"] == requested_node) == requested_node.startswith("catalog-smoke-editor-ci-")


def test_old_sdk_cannot_ignore_new_taskfs_policy_with_same_catalog(monkeypatch):
    def inspect(args,**kw):
        query=args[-1]
        value=CATALOG_ID if 'zoj.catalog_id' in query else CATALOG_DIGEST if 'zoj.catalog_digest' in query else '' if 'zoj.taskfs.supervisor' in query else 'v2' if 'index' in query else 'sha256:'+'a'*64
        return SimpleNamespace(returncode=0,stdout=value)
    monkeypatch.setattr(editor_executor.subprocess,'run',inspect)
    assert EditorExecutor('old-runtime','old-renderer').capabilities==[]
