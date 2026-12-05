from contextlib import contextmanager
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
import os
import subprocess

import pytest

pytestmark = pytest.mark.usefixtures("simulated_taskfs")

from app import executor as executor_module, main, memory_pool
from app.executor import JudgeExecutor
from app.memory_pool import MemoryPool, WorkerUnhealthyError
from catalog_test_fixtures import versioned


@pytest.fixture(autouse=True)
def independent_worker_health(monkeypatch):
    monkeypatch.setattr(memory_pool, '_unhealthy', Event())
    monkeypatch.setattr(memory_pool, '_unhealthy_reason', '')


def simulate_isolate(monkeypatch, cleanup, *, init_code=0):
    calls, descriptors, metadata = [], [], []
    def run(command, **kwargs):
        calls.append(command)
        if '--cleanup' in command:
            if isinstance(cleanup, Exception):
                raise cleanup
            return subprocess.CompletedProcess(command, cleanup, '', '')
        if '--init' in command:
            return subprocess.CompletedProcess(command, init_code, '', '')
        if '--run' in command:
            meta = Path(next(v.split('=', 1)[1] for v in command if v.startswith('--meta=')))
            metadata.append(meta)
            meta.write_text('time:0.001\ntime-wall:0.002\nexitcode:0\n')
            kwargs['stdout'].write(b'42\n');kwargs['stdout'].flush()
            descriptors.extend(kwargs[name].fileno() for name in ('stdin','stdout','stderr'))
        return subprocess.CompletedProcess(command, 0, '', '')
    monkeypatch.setattr(executor_module.subprocess, 'run', run)
    return calls, descriptors, metadata


@pytest.mark.parametrize('cleanup', [7, subprocess.TimeoutExpired(['isolate','--cleanup'],5), OSError('synthetic cleanup unavailable')])
def test_unknown_cleanup_quarantines_before_cpu_release_and_closes_private_files(tmp_path, monkeypatch, cleanup):
    calls, descriptors, metadata = simulate_isolate(monkeypatch, cleanup)
    executor = JudgeExecutor(tmp_path, sandbox_mode='isolate')
    class Pool:
        unhealthy_at_release = False
        @contextmanager
        def lease(self, cancelled=None):
            try:
                yield 100, 0
            finally:
                try:memory_pool.check_healthy()
                except WorkerUnhealthyError:self.unhealthy_at_release = True
    pool = Pool();executor.cpu_pool = pool
    with pytest.raises(WorkerUnhealthyError):
        executor._run_isolate_command(['fixture'], tmp_path, 1, '', tmp_path, 64)
    assert pool.unhealthy_at_release
    assert sum('--cleanup' in c for c in calls) == 1
    for fd in descriptors:
        with pytest.raises(OSError):os.fstat(fd)
    assert all(not path.parent.exists() for path in metadata)
    with pytest.raises(WorkerUnhealthyError):
        with MemoryPool(tmp_path/'future-memory',256).lease(64):
            pytest.fail('new allocation after unknown native sandbox cleanup')


def test_confirmed_cleanup_preserves_normal_native_result_and_health(tmp_path, monkeypatch):
    simulate_isolate(monkeypatch, 0)
    executor = JudgeExecutor(tmp_path, sandbox_mode='isolate')
    result = executor._run_isolate_box(['fixture'], tmp_path, 1, '', tmp_path, 64, 100)
    assert result.returncode == 0 and result.stdout == '42\n'
    memory_pool.check_healthy()


def test_uncertain_native_cleanup_is_not_a_participant_verdict_and_retains_workspace(tmp_path, monkeypatch):
    simulate_isolate(monkeypatch, 9)
    executor = JudgeExecutor(tmp_path, sandbox_mode='isolate', testcase_parallelism=1)
    monkeypatch.setattr(executor, '_prepare_command', lambda *_:['fixture'])
    job = versioned({'judge_job_id':'owned-native-cleanup', 'submission':{'language':'cpp17','source_code':'synthetic'},
        'problem':{'time_limit_ms':1000,'memory_limit_mb':64},
        'testcases':[{'display_order':1,'input_text':'','output_text':'42\n'}]})
    with pytest.raises(WorkerUnhealthyError):executor.judge(job)
    assert (tmp_path/'owned-native-cleanup').is_dir()
    assert list((tmp_path/'.workspace-registry').glob('*.json'))


@pytest.mark.parametrize('cleanup', [2, subprocess.TimeoutExpired(['isolate','--cleanup'],2), OSError('synthetic missing isolate')])
def test_unknown_startup_native_cleanup_blocks_registration(tmp_path, monkeypatch, cleanup):
    calls = []
    def run(command, **kwargs):
        calls.append(command)
        if len(calls) == 2:
            if isinstance(cleanup, Exception):raise cleanup
            return subprocess.CompletedProcess(command, cleanup, '', '')
        return subprocess.CompletedProcess(command, 0, '', '')
    monkeypatch.setattr(main, 'settings', SimpleNamespace(isolate_box_id_base=100,isolate_box_id_count=2,node_name='owned-stage'))
    monkeypatch.setattr(main.subprocess,'run',run)
    monkeypatch.setattr(main.faulthandler,'register',lambda *_a,**_k:None)
    monkeypatch.setattr(main,'cleanup_editor_containers',lambda *_:pytest.fail('native cleanup unknown but continued startup'))
    monkeypatch.setattr(main,'BackendClient',lambda:pytest.fail('registered after unknown native cleanup'))
    with pytest.raises(WorkerUnhealthyError):main._run_main()
    assert [next(v for v in c if v.startswith('--box-id=')) for c in calls] == ['--box-id=100','--box-id=101']
    with pytest.raises(WorkerUnhealthyError):memory_pool.check_healthy()


def test_native_worker_health_failure_does_not_report_result():
    client = Mock();executor = Mock();executor.judge.side_effect = WorkerUnhealthyError('unknown native cleanup')
    with pytest.raises(WorkerUnhealthyError):
        main.judge_one(client,executor,{'judge_job_id':'owned','lease_token':'lease'})
    client.report_result.assert_not_called()


def test_confirmed_startup_cleanup_visits_only_configured_owned_range(monkeypatch):
    calls, _, _ = simulate_isolate(monkeypatch, 0)
    monkeypatch.setattr(main,'settings',SimpleNamespace(isolate_box_id_base=130,isolate_box_id_count=3))
    main.cleanup_isolate_boxes()
    assert [next(v for v in c if v.startswith('--box-id=')) for c in calls] == [
        '--box-id=130','--box-id=131','--box-id=132']
    assert all('--cleanup' in c for c in calls)
    memory_pool.check_healthy()


@pytest.mark.parametrize('phase',['before-claim','in-flight-claim'])
def test_main_quarantine_never_starts_new_work_or_another_claim(tmp_path,monkeypatch,phase):
    from app import runtime_policy
    client=Mock()
    def register(*_a,**_k):
        if phase=='before-claim':memory_pool.quarantine('synthetic native cleanup uncertainty')
        return 'owned-node'
    def claim(*_a,**_k):
        memory_pool.quarantine('synthetic native cleanup uncertainty')
        return [{'judge_job_id':'never-execute','submission':{'submission_id':'never'}}]
    client.register_node.side_effect=register;client.claim.side_effect=claim
    monkeypatch.setattr(main,'settings',SimpleNamespace(work_root=tmp_path,node_name='owned-stage',
        total_slots=2,heartbeat_interval_seconds=2,poll_interval_seconds=0,run_once=True))
    monkeypatch.setattr(main.faulthandler,'register',lambda *_a,**_k:None)
    monkeypatch.setattr(main,'cleanup_isolate_boxes',lambda:None)
    monkeypatch.setattr(main,'cleanup_editor_containers',lambda *_:None)
    monkeypatch.setattr(main,'BackendClient',lambda:client)
    monkeypatch.setattr(main,'JudgeExecutor',Mock)
    monkeypatch.setattr(main,'EditorExecutor',lambda:SimpleNamespace(revision='frozen',capabilities=[]))
    monkeypatch.setattr(runtime_policy,'runtime_fingerprint',lambda:'frozen')
    log=Mock();monkeypatch.setattr(main,'LogForwarder',lambda *_:log)
    class Pool:
        def __init__(self,**_):pass
        def __enter__(self):return self
        def __exit__(self,*_):pass
        def submit(self,*_a,**_k):pytest.fail('started work after native quarantine')
    monkeypatch.setattr(main,'ThreadPoolExecutor',Pool)
    with pytest.raises(WorkerUnhealthyError):main._run_main()
    assert client.claim.call_count == (0 if phase=='before-claim' else 1)
    log.close.assert_called_once()


@pytest.mark.parametrize('cleanup_code',[0,7])
def test_restart_confirms_owned_native_cleanup_before_deleting_preserved_workspace(tmp_path,monkeypatch,cleanup_code):
    from app import runtime_policy
    from app.workspace_registry import WorkspaceRegistry,WorkspaceBusy
    registry=WorkspaceRegistry(tmp_path)
    preserved=tmp_path/'owned-prior-native'
    with registry.lease(preserved,'native'):
        preserved.mkdir();(preserved/'compiled').write_bytes(b'owned')
    assert list((tmp_path/'.workspace-registry').glob('*.json'))
    events=[]
    def isolate(command,**_):
        assert '--cleanup' in command
        box=next(v for v in command if v.startswith('--box-id='))
        events.append(box)
        # The process-wide instance fence must already cover native cleanup.
        with pytest.raises(WorkspaceBusy):
            with WorkspaceRegistry(tmp_path).instance():pytest.fail('startup had no instance fence')
        assert preserved.exists()
        return subprocess.CompletedProcess(command,cleanup_code if box=='--box-id=101' else 0,'','')
    monkeypatch.setattr(main.subprocess,'run',isolate)
    monkeypatch.setattr(main,'settings',SimpleNamespace(work_root=tmp_path,node_name='owned-stage',
        isolate_box_id_base=100,isolate_box_id_count=2,sandbox_mode='isolate',checker_sandbox_mode='isolate',
        total_slots=1,heartbeat_interval_seconds=2,poll_interval_seconds=0,run_once=True))
    monkeypatch.setattr(main.faulthandler,'register',lambda *_a,**_k:None)
    monkeypatch.setattr(main,'cleanup_editor_containers',lambda *_:events.append('editor-clean'))
    original_sweep=WorkspaceRegistry.sweep
    def sweep(self,*args,**kwargs):
        assert events==['--box-id=100','--box-id=101','editor-clean']
        events.append('workspace-sweep')
        return original_sweep(self,*args,**kwargs)
    monkeypatch.setattr(WorkspaceRegistry,'sweep',sweep)
    client=Mock();client.claim.return_value=[]
    def register(*_a,**_k):
        assert not preserved.exists()
        events.append('register');return 'owned-node'
    client.register_node.side_effect=register
    monkeypatch.setattr(main,'BackendClient',lambda:client)
    monkeypatch.setattr(main,'JudgeExecutor',Mock)
    monkeypatch.setattr(main,'EditorExecutor',lambda:SimpleNamespace(revision='frozen',capabilities=[]))
    monkeypatch.setattr(runtime_policy,'runtime_fingerprint',lambda:'frozen')
    monkeypatch.setattr(main,'LogForwarder',lambda *_:Mock())
    if cleanup_code:
        with pytest.raises(WorkerUnhealthyError):main.main()
        assert events==['--box-id=100','--box-id=101']
        assert preserved.exists() and list((tmp_path/'.workspace-registry').glob('*.json'))
        client.register_node.assert_not_called();client.claim.assert_not_called()
    else:
        main.main()
        assert events==['--box-id=100','--box-id=101','editor-clean','workspace-sweep','register']
        assert not preserved.exists() and not list((tmp_path/'.workspace-registry').glob('*.json'))
