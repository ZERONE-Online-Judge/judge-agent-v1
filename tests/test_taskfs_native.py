"""Native finite-stage wiring and bounded transfer contracts, without mounts."""
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from threading import Event, Barrier
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock
import os
import subprocess

import pytest

from app import executor as executor_module, memory_pool, main, runtime_policy, taskfs_native, taskfs as taskfs_native_taskfs
from app.executor import JudgeExecutor
from app.runtime_policy import compilation_plan
from app.taskfs import TaskFSCapacityError, TaskFSCleanupError
from app.taskfs_native import stage_tree, export_compiler_artifacts, CompilerArtifactLimit, StageIntegrityError


@pytest.fixture(autouse=True)
def fresh_health(monkeypatch):
    monkeypatch.setattr(memory_pool, '_unhealthy', Event())
    monkeypatch.setattr(memory_pool, '_unhealthy_reason', '')


def test_native_uses_original_inside_alias_and_all_disk_rw_maps(simulated_taskfs, tmp_path, monkeypatch):
    (tmp_path/'program').write_bytes(b'synthetic binary')
    command=[str(tmp_path/'program'),'unchanged-argument']
    executor=JudgeExecutor(tmp_path,sandbox_mode='isolate')
    def isolate(args,**kwargs):
        if '--run' in args:
            arena=simulated_taskfs[-1]
            assert f'--dir={tmp_path}={arena.work}:rw' in args
            assert f'--dir={tmp_path}={tmp_path}:rw' not in args
            assert f'--dir=/box={arena.box}:rw' in args
            assert f'--dir=/tmp={arena.tmp}:rw' in args
            assert f'--dir=/dev/shm={arena.shm}:rw' in args
            assert args[-2:]==command and f'--chdir={tmp_path}' in args
            assert str(arena.streams) in os.readlink(f'/proc/self/fd/{kwargs["stdout"].fileno()}')
            assert str(arena.streams) in os.readlink(f'/proc/self/fd/{kwargs["stderr"].fileno()}')
            assert str(arena.folder) not in os.readlink(f'/proc/self/fd/{kwargs["stdin"].fileno()}')
            Path(next(v.split('=',1)[1] for v in args if v.startswith('--meta='))).write_text('time:0.01\ntime-wall:0.02\nexitcode:0\n')
            kwargs['stdout'].write(b'42\n')
        return subprocess.CompletedProcess(args,0,'','')
    monkeypatch.setattr(executor_module.subprocess,'run',isolate)
    result=executor._run_isolate_box(command,tmp_path,1,'19 23\n',tmp_path,128,100)
    assert result.stdout=='42\n' and result.returncode==0
    assert simulated_taskfs[0].reservation==1024**3
    assert not simulated_taskfs[0].folder.exists()


def test_parallel_invocations_have_independent_arenas(simulated_taskfs,tmp_path,monkeypatch):
    executor=JudgeExecutor(tmp_path,sandbox_mode='isolate')
    barrier=Barrier(2)
    seen=[]
    def execute(*args,arena=None,**kwargs):
        seen.append(arena.folder);barrier.wait(timeout=3)
        return subprocess.CompletedProcess(args[0],0,'','')
    monkeypatch.setattr(executor,'_run_isolate_box_in_arena',execute)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures=[pool.submit(executor._run_isolate_box,['fixture'],tmp_path,1,'',tmp_path,128,100+i) for i in range(2)]
        assert all(f.result().returncode==0 for f in futures)
    assert len(set(seen))==2 and all(not folder.exists() for folder in seen)


def test_only_compiler_artifacts_are_exported_without_copying_scratch(tmp_path,monkeypatch):
    stage=tmp_path/'stage';stage.mkdir();target=tmp_path/'target';target.mkdir()
    plan=compilation_plan('cpp17',target,output_name='main')
    (stage/'main').write_bytes(b'compiler artifact');(stage/'scratch').write_bytes(b'junk')
    assert export_compiler_artifacts(stage,target,plan)==len(b'compiler artifact')
    assert (target/'main').read_bytes()==b'compiler artifact' and not (target/'scratch').exists()
    (stage/'main').unlink();(stage/'main').symlink_to(tmp_path/'foreign')
    with pytest.raises(CompilerArtifactLimit):export_compiler_artifacts(stage,target,plan)


@pytest.mark.parametrize('language', ['python311','python313','python314','pypy3'])
@pytest.mark.parametrize('filename', ['Main.py','checker.py'])
def test_script_compiler_bytecode_roundtrip_survives_arena_cleanup(tmp_path,language,filename):
    import py_compile
    import shutil
    from app.runtime_policy import python_bytecode_ready
    stage=tmp_path/'finite-stage';stage.mkdir();target=tmp_path/'trusted-artifacts';target.mkdir()
    source=b'import sys\nprint(sum(map(int, sys.stdin.buffer.read().split())))\n'
    (stage/filename).write_bytes(source);(target/filename).write_bytes(source)
    plan=compilation_plan(language,target,source_name=filename)
    assert plan.artifact=='script'
    # Make an actual local bytecode file to test transfer/lifetime only. The
    # pinned per-language compiler itself remains an actual-runtime gate.
    compiled=Path(py_compile.compile(str(stage/filename),doraise=True))
    expected=compiled.read_bytes()
    (compiled.parent/'unrelated.cpython-312.pyc').write_bytes(b'not the compiled source')
    (stage/'scratch').write_bytes(b'not an artifact')
    export_compiler_artifacts(stage,target,plan)
    assert (target/compiled.relative_to(stage)).read_bytes()==expected
    assert python_bytecode_ready(language,target,filename)
    assert not (target/'__pycache__'/'unrelated.cpython-312.pyc').exists()
    assert not (target/'scratch').exists()
    shutil.rmtree(stage)
    assert python_bytecode_ready(language,target,filename)
    assert (target/filename).read_bytes()==source
    stage.mkdir();(stage/'__pycache__').mkdir()
    (stage/'__pycache__'/compiled.name).symlink_to(target/compiled.relative_to(tmp_path/'finite-stage'))
    with pytest.raises(CompilerArtifactLimit):export_compiler_artifacts(stage,target,plan)


def test_sparse_or_aggregate_compiler_exports_are_bounded_before_read(tmp_path,monkeypatch):
    stage=tmp_path/'stage';stage.mkdir();target=tmp_path/'target';target.mkdir()
    plan=compilation_plan('java17',target)
    (stage/'A.class').write_bytes(b'1234');(stage/'B.class').write_bytes(b'5678')
    monkeypatch.setattr(taskfs_native,'DEFAULT_BYTES',7)
    with pytest.raises(CompilerArtifactLimit):export_compiler_artifacts(stage,target,plan,per_file_bytes=4)
    assert sum(p.stat().st_size for p in target.iterdir())<=7
    with (stage/'huge.class').open('wb') as stream:stream.truncate(128*1024**2+1)
    with pytest.raises(CompilerArtifactLimit):export_compiler_artifacts(stage,target,plan)


def test_staging_preserves_immutable_links_and_excludes_other_checker_cases(tmp_path):
    source=tmp_path/'source';source.mkdir();target=tmp_path/'stage';target.mkdir()
    tools=tmp_path/'immutable';tools.mkdir();(tools/'types').write_text('trusted')
    (source/'node_modules').symlink_to(tools,target_is_directory=True)
    for number in ['001','002']:
        folder=source/'checker-cases'/number;folder.mkdir(parents=True);(folder/'input').write_text(number)
    stage_tree(source,target,command=[str(source/'checker-cases/002/input')],immutable_roots=(tools,))
    assert (target/'node_modules').is_symlink()
    assert not (target/'checker-cases/001').exists()
    assert (target/'checker-cases/002/input').read_text()=='002'
    (source/'unsafe').symlink_to(tmp_path/'foreign')
    other=tmp_path/'other';other.mkdir()
    with pytest.raises((StageIntegrityError,FileNotFoundError)):
        stage_tree(source,other,immutable_roots=(tools,))


def test_host_capacity_failure_never_reports_participant_verdict():
    client=Mock();executor=Mock();executor.judge.side_effect=TaskFSCapacityError('synthetic capacity')
    main.judge_one(client,executor,{'judge_job_id':'owned','lease_token':'synthetic'})
    client.report_result.assert_not_called();client.report_editor_result.assert_not_called()
    memory_pool.check_healthy()


def test_cleanup_quarantine_precedes_cpu_lease_release(simulated_taskfs,tmp_path,monkeypatch,capsys):
    executor=JudgeExecutor(tmp_path,sandbox_mode='isolate')
    monkeypatch.setattr(executor,'_run_isolate_box_in_arena',lambda *a,**k:subprocess.CompletedProcess(a[0],0,'',''))
    original=executor_module.TaskFilesystem.create
    def create(*a,**k):
        arena=original(*a,**k)
        def fail():
            try:raise taskfs_native_taskfs.TaskFSIdentityError('TaskFS loop detach remains unconfirmed')
            except taskfs_native_taskfs.TaskFSIdentityError as error:
                raise TaskFSCleanupError('Exact taskFS cleanup could not be confirmed') from error
        arena.close=fail;return arena
    monkeypatch.setattr(executor_module.TaskFilesystem,'create',create)
    released=[]
    class Pool:
        @contextmanager
        def lease(self,**kwargs):
            try:yield 100,0
            finally:
                with pytest.raises(memory_pool.WorkerUnhealthyError):memory_pool.check_healthy()
                released.append(True)
    executor.cpu_pool=Pool()
    with pytest.raises(memory_pool.WorkerUnhealthyError):
        executor._run_isolate_command(['fixture'],tmp_path,1,'',tmp_path,128)
    assert released==[True]
    logged = capsys.readouterr().out
    assert 'TaskFSIdentityError' in logged and 'TaskFS loop detach remains unconfirmed' in logged
    assert str(tmp_path) not in logged


def test_failed_startup_taskfs_recovery_prevents_registration(tmp_path,monkeypatch):
    order=[]
    monkeypatch.setattr(main.faulthandler,'register',lambda *a,**k:None)
    monkeypatch.setattr(main,'settings',SimpleNamespace(work_root=tmp_path,node_name='owned'))
    monkeypatch.setattr(main,'cleanup_isolate_boxes',lambda:order.append('native-actors'))
    monkeypatch.setattr(main,'cleanup_editor_containers',lambda name:order.append('opaque-actors-and-volumes'))
    monkeypatch.setattr(main,'recover_taskfs',lambda root:order.append('taskfs') or {'failed':1,'invalid':0})
    monkeypatch.setattr(main,'BackendClient',lambda:pytest.fail('Registered before owned filesystem recovery'))
    with pytest.raises(memory_pool.WorkerUnhealthyError):main._run_main()
    assert order==['native-actors','opaque-actors-and-volumes','taskfs']


def test_native_fingerprint_changes_when_only_taskfs_source_changes(monkeypatch):
    from app import taskfs_flush
    monkeypatch.setattr(taskfs_flush,'verify_flush_helper',lambda:{'binary_sha256':'frozen'})
    monkeypatch.setattr(runtime_policy,'verify_go_cache_helper',lambda:None)
    monkeypatch.setattr(runtime_policy,'verify_go_telemetry_config',lambda:None)
    monkeypatch.setattr(runtime_policy,'TOOLS',{})
    before=runtime_policy.runtime_fingerprint()
    original=Path.read_bytes
    monkeypatch.setattr(Path,'read_bytes',lambda path:b'synthetic helper-only change' if path.name=='taskfs.py' else original(path))
    assert runtime_policy.runtime_fingerprint()!=before
