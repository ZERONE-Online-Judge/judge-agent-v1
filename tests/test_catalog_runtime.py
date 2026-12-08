import ast
import base64
from pathlib import Path

import pytest

from app.editor_protocol import config, validate_payload, validate_result
from app.executor import JudgeExecutor
from app.judge_catalog import PROFILES, CATALOG_DIGEST, assignment_profile, bundle_profile
from app.runtime_policy import compilation_plan, jvm_heap_mb, prepare_compiler_files, with_runtime_limits


def configuration(language=None):
    profile = PROFILES.get(language)
    return {"command": ["/bin/true"], "cpu_ms": 1000, "memory_mb": 256,
            "output_bytes": 1024, "wall_seconds": 5, "output_file": "stdout",
            "compile_language": language, "export_files": [],
            **({"language_profile_id": profile["profile_id"]} if profile else {})}


def test_all_published_profiles_have_usable_nonlegacy_execution_plans(tmp_path):
    expected = {"c99", "c11", "c17", "cpp14", "cpp17", "cpp20", "cpp23", "python311", "python313",
                "python314", "pypy3", "java8", "java17", "java21", "java25", "kotlin", "kotlin24",
                "javascript", "typescript", "csharp", "go", "rust2024"}
    assert set(PROFILES) == expected
    for language, profile in PROFILES.items():
        plan = compilation_plan(language, tmp_path)
        assert plan.profile_id == profile["profile_id"]
        assert plan.source.name == profile["sourceName"]
        assert not any("{" in arg or "}" in arg for arg in [*plan.compile, *plan.run])
        assert plan.run
        assert config(configuration(language))["compile_language"] == language
    for retired in ("python3", "java7", "cpp11"):
        with pytest.raises(ValueError):
            compilation_plan(retired, tmp_path)


@pytest.mark.parametrize("language", ["java8", "java17", "java21", "java25", "kotlin", "kotlin24"])
def test_dynamic_heap_keeps_each_requested_jdk_and_boj_stack(language, tmp_path):
    plan = compilation_plan(language, tmp_path)
    limited = with_runtime_limits(plan.run, 128)
    assert limited[0] == plan.run[0]
    assert "-Xss512m" in limited
    assert f"-Xmx{jvm_heap_mb(128)}m" in limited
    assert "-XX:ActiveProcessorCount=1" in limited
    assert "-J-Xss512m" in plan.compile
    assert "-J-XX:ActiveProcessorCount=1" in plan.compile


def test_python_source_name_is_never_interpolated_as_code(tmp_path):
    filename = "file'); raise RuntimeError('injected.py"
    plan = compilation_plan("python313", tmp_path, source_name=filename)
    expression = ast.parse(plan.compile[-1])
    call = expression.body[1].value
    assert isinstance(call, ast.Call)
    assert ast.literal_eval(call.args[0]) == str(tmp_path/filename)
    assert len(expression.body) == 2


def test_csharp_uses_fixed_offline_framework_and_console_defaults(tmp_path):
    plan = compilation_plan("csharp", tmp_path)
    prepare_compiler_files(plan)
    project = (tmp_path/"Main.csproj").read_text()
    assert '<ImplicitUsings>enable</ImplicitUsings>' in project
    assert '<Nullable>enable</Nullable>' in project
    assert '<TargetLatestRuntimePatch>false</TargetLatestRuntimePatch>' in project
    assert '<RuntimeFrameworkVersion>6.0.1</RuntimeFrameworkVersion>' in project
    assert '/opt/zoj/toolchains/nuget-offline' in project
    assert 'https://' not in (tmp_path/'NuGet.Config').read_text()


def test_unpinned_native_job_never_hydrates_or_executes(tmp_path, monkeypatch):
    executor = JudgeExecutor(tmp_path, sandbox_mode="local")
    monkeypatch.setattr(executor, '_hydrate_job_bundle', lambda job: pytest.fail('unversioned job hydrated'))
    job = {"judge_job_id": "unversioned", "submission": {"language": "cpp23", "source_code": "int main(){}"}}
    assert executor.judge(job).message == 'runtime_profile_mismatch'
    job.update(assignment_profile('cpp23'))
    job['catalog_digest'] = '0'*64
    assert executor.judge(job).message == 'runtime_profile_mismatch'


def test_opaque_bundle_requires_full_catalog_and_correct_role():
    payload = {**bundle_profile(), 'format': 'zoj-editor-execute-v1', 'operation_id': 'a'*32,
               'job_kind': 'prepare', 'runtime': 'runtime', 'config': configuration(), 'files': {'.input': {'base64': '', 'executable': False}}}
    assert validate_payload(payload) is payload
    for key in ('catalog_id', 'catalog_digest', 'runtime_profile_id'):
        with pytest.raises(ValueError):
            validate_payload({k: v for k, v in payload.items() if k != key})
    with pytest.raises(ValueError):
        validate_payload({**payload, **bundle_profile('editor-renderer-v2')})


def test_csharp_compiler_artifacts_allow_directory_without_relaxing_user_limits():
    data = base64.b64encode(b'x'*(20*1024**2)).decode()
    result = {'status': 'ok', 'exit_code': 0, 'artifacts': {'published/Main.dll': data, 'published/lib.dll': data}}
    assert validate_result(result, configuration('csharp')) is result
    with pytest.raises(ValueError):
        validate_result(result, configuration('cpp23'))
    with pytest.raises(ValueError):
        validate_result({**result, 'artifacts': {'published/../../outside.dll': data}}, configuration('csharp'))
    with pytest.raises(ValueError):
        validate_result({**result, 'output_base64': base64.b64encode(b'x'*1025).decode()}, configuration('csharp'))


def test_opaque_compiler_profile_cannot_be_forged():
    cfg = configuration('java25')
    cfg['language_profile_id'] = PROFILES['java8']['profile_id']
    with pytest.raises(ValueError):
        config(cfg)


@pytest.mark.parametrize('language', ['python311', 'python313', 'python314', 'pypy3'])
def test_zero_exit_python_compile_requires_actual_bytecode(tmp_path, monkeypatch, language):
    import subprocess
    import sys
    executor = JudgeExecutor(tmp_path, sandbox_mode='local')
    def compile_official_command(command, cwd, **kwargs):
        # Exercise the exact py_compile program with the local interpreter.
        # The pinned interpreter versions are tested by the staging matrix.
        return subprocess.run([sys.executable, *command[1:]], cwd=cwd, capture_output=True, text=True)
    monkeypatch.setattr(executor, '_run_compiler', compile_official_command)
    failure = executor._prepare_command(tmp_path, language, 'def broken(:\n')
    assert failure.status == 'compile_error' and 'SyntaxError' in failure.message
    command = executor._prepare_command(tmp_path, language, 'print(42)\n')
    assert isinstance(command, list)
    assert list((tmp_path/'__pycache__').glob('Main.*.pyc'))


def test_typescript_offline_types_link_lives_only_during_compilation(tmp_path, monkeypatch):
    from app import runtime_policy
    modules = tmp_path/'node/lib/node_modules'
    modules.mkdir(parents=True)
    monkeypatch.setitem(runtime_policy.TOOLS, 'node', str(tmp_path/'node/bin/node'))
    work = tmp_path/'work'; work.mkdir()
    plan = compilation_plan('typescript', work)
    with pytest.raises(RuntimeError, match='test compiler failure'):
        with runtime_policy.compiler_workspace(plan):
            assert (work/'node_modules').resolve() == modules
            raise RuntimeError('test compiler failure')
    assert not (work/'node_modules').exists()


def test_opaque_executor_forwards_verified_full_catalog_to_supervisor(tmp_path, monkeypatch, simulated_editor_taskfs):
    import json
    import hashlib
    from types import SimpleNamespace
    from app import editor_executor
    from app.editor_protocol import pack
    from app.judge_catalog import CATALOG_ID
    monkeypatch.setattr(editor_executor, 'settings', SimpleNamespace(work_root=tmp_path/'work',
        internal_api_base_url='http://localhost/api', object_read_timeout_seconds=10,
        editor_runtime_image='staged-runtime', editor_renderer_image='staged-renderer', memory_budget_mb=None))
    def docker(args, **kwargs):
        if args[:2]==['docker','create']:
            return simulated_editor_taskfs(args,**kwargs)
        query=args[-1]
        value='v1' if 'zoj.taskfs.supervisor' in query else CATALOG_ID if 'zoj.catalog_id' in query else CATALOG_DIGEST if 'zoj.catalog_digest' in query else 'v2' if 'index' in query else 'sha256:'+'a'*64
        return SimpleNamespace(returncode=0,stdout=value)
    monkeypatch.setattr(editor_executor.subprocess, 'run', docker)
    monkeypatch.setattr(editor_executor, 'production_pool', lambda _: None)
    def launch(args, stdin, stdout, stderr):
        wire=json.load(stdin)
        assert {k:wire[k] for k in bundle_profile()} == bundle_profile()
        stdout.write(json.dumps({'status':'ok','exit_code':0,'cpu_ms':1,'wall_ms':2,'memory_kb':3,
                                 'stderr':'','output_base64':'NDIK','artifacts':{}}).encode())
        stdout.flush()
        return SimpleNamespace(poll=lambda:0,wait=lambda **_:0)
    monkeypatch.setattr(editor_executor.subprocess, 'Popen', launch)
    payload={**bundle_profile(), 'format':'zoj-editor-execute-v1','operation_id':'a'*32,
             'job_kind':'verify','runtime':'runtime','config':configuration(),
             'files':{'.input':{'base64':'','executable':False}}}
    wire=pack(payload); archive=tmp_path/'job.zip';archive.write_bytes(wire)
    result=editor_executor.EditorExecutor().execute({**bundle_profile(),'runtime':'runtime',
            'input_url':archive.as_uri(),'input_sha256':hashlib.sha256(wire).hexdigest()})
    assert result['status']=='ok'
    assert {p.name for p in (tmp_path/'work').iterdir()} == {'memory-leases', '.workspace-registry'}
    assert {p.name for p in (tmp_path/'work'/'.workspace-registry').iterdir()} == {'registry.lock'}
    import fcntl
    for path in (tmp_path/'work'/'memory-leases').iterdir():
        with path.open('a+b') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize('role',['runtime','renderer'])
def test_supervisor_role_comes_from_the_trusted_image(role):
    from app.runtime_policy import assert_supervisor_profile
    assert_supervisor_profile(bundle_profile('editor-'+role+'-v2'),role)
    other='renderer' if role=='runtime' else 'runtime'
    with pytest.raises(ValueError,match='runtime_profile_mismatch'):
        assert_supervisor_profile(bundle_profile('editor-'+other+'-v2'),role)


def test_rust_linker_alternatives_are_read_only_and_compile_scoped(tmp_path):
    executor=JudgeExecutor(tmp_path,sandbox_mode='isolate')
    if Path('/etc/alternatives').is_dir():
        assert '--dir=/etc/alternatives=/etc/alternatives' in executor._isolate_system_dir_args(['/opt/rust/bin/rustc'])
    assert not any('/etc/alternatives' in option for option in executor._isolate_system_dir_args(['./main']))
    assert not any(option.endswith(':rw') for option in executor._isolate_system_dir_args(['/opt/rust/bin/rustc']))


def test_compiler_message_keeps_dotnet_stdout_errors_beside_isolate_status():
    import subprocess
    value=subprocess.CompletedProcess(['dotnet'],1,'error CS1002: ; expected','Exited with error status 1')
    message=JudgeExecutor._compiler_message(value)
    assert 'CS1002' in message and 'Exited with error status 1' in message
