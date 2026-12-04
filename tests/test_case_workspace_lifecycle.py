from pathlib import Path
import subprocess
import pytest

from app.executor import JudgeExecutor, PreparedChecker


def fixture_job(language='csharp'):
    return {'judge_job_id': 'lifecycle', 'submission': {'language': language},
            'problem': {'time_limit_ms': 1000, 'memory_limit_mb': 64},
            'collect_all_results': True}


@pytest.mark.parametrize('mode', ['accepted', 'wrong_answer', 'run_error', 'checker_error'])
def test_case_releases_private_io_but_keeps_shared_artifacts(tmp_path, monkeypatch, mode):
    executor = JudgeExecutor(tmp_path/'work', sandbox_mode='isolate')
    job_dir = tmp_path/'job'
    (job_dir/'published').mkdir(parents=True)
    (job_dir/'published'/'Main').write_bytes(b'compiled')
    checker_dir = job_dir/'checker'
    checker_dir.mkdir()
    (checker_dir/'program').write_bytes(b'checker')
    checker = PreparedChecker([str(checker_dir/'program')], checker_dir)
    def run(command, cwd, **kwargs):
        if cwd == checker_dir:
            assert (cwd/'checker-cases'/'001'/'actual.txt').read_text() == ('41\n' if mode == 'wrong_answer' else '42\n')
            if mode == 'checker_error':
                raise RuntimeError('checker infrastructure failure')
            return subprocess.CompletedProcess(command, 1 if mode == 'wrong_answer' else 0, '', '')
        assert (cwd/'published'/'Main').read_bytes() == b'compiled'
        (cwd/'created-at-runtime').write_bytes(b'scratch')
        if mode == 'run_error':
            raise RuntimeError('sandbox initialization failed')
        return subprocess.CompletedProcess(command, 0, '41\n' if mode == 'wrong_answer' else '42\n', '')
    monkeypatch.setattr(executor, '_run_command', run)
    case = {'display_order': 1, 'input_text': '', 'output_text': '42\n'}
    if mode == 'checker_error':
        with pytest.raises(RuntimeError, match='checker infrastructure'):
            executor._run_single_testcase([str(job_dir/'published'/'Main')], job_dir, fixture_job(), case, checker, 'source', None)
    else:
        result = executor._run_single_testcase([str(job_dir/'published'/'Main')], job_dir, fixture_job(), case, checker, 'source', None)
        assert result.result.status == {'accepted':'accepted', 'wrong_answer':'wrong_answer', 'run_error':'system_error'}[mode]
    assert not (job_dir/'cases'/'001').exists()
    assert not (checker_dir/'checker-cases'/'001').exists()
    assert (job_dir/'published'/'Main').read_bytes() == b'compiled'
    assert (checker_dir/'program').read_bytes() == b'checker'


def test_csharp_runtime_copy_skips_build_duplicates_and_scans_once(tmp_path, monkeypatch):
    executor = JudgeExecutor(tmp_path/'work', sandbox_mode='isolate', testcase_parallelism=1)
    job_dir = tmp_path/'job'
    for directory in ['published', 'bin', 'obj']:
        (job_dir/directory).mkdir(parents=True)
        (job_dir/directory/'Main.dll').write_bytes(b'compiled')
    scans = []
    original = getattr(executor, '_runtime_artifact_paths', None)
    if original:
        def scan(*args):
            scans.append(1)
            return original(*args)
        monkeypatch.setattr(executor, '_runtime_artifact_paths', scan)
    def run(command, cwd, **kwargs):
        assert (cwd/'published'/'Main.dll').is_file()
        assert not (cwd/'bin').exists()
        assert not (cwd/'obj').exists()
        assert sum(p.is_file() for p in (job_dir/'cases').rglob('*')) == 1
        return subprocess.CompletedProcess(command, 0, '42\n', '')
    monkeypatch.setattr(executor, '_run_command', run)
    cases = [{'display_order': order, 'input_text':'', 'output_text':'42\n'} for order in range(1, 13)]
    result = executor._run_testcases(['dotnet', str(job_dir/'published'/'Main.dll')], job_dir, fixture_job(), cases, 'source')
    assert result.status == 'accepted'
    assert len(scans) == 1
    assert not list((job_dir/'cases').glob('*'))
    assert (job_dir/'bin'/'Main.dll').is_file()
    assert (job_dir/'obj'/'Main.dll').is_file()
