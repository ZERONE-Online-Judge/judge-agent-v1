"""Trusted checker failures are distinct from contestant rejection."""
import subprocess

import pytest

from app.executor import JudgeExecutor, PreparedChecker


@pytest.mark.parametrize('strict',[False,True])
@pytest.mark.parametrize('returncode',[0,127])
def test_missing_checker_execution_evidence_is_always_system_error(tmp_path,monkeypatch,strict,returncode):
    executor=JudgeExecutor(tmp_path,sandbox_mode='local')
    completed=subprocess.CompletedProcess(['checker'],returncode,'','')
    completed.execution_error='측정 정보가 없습니다.'
    monkeypatch.setattr(executor,'_run_command',lambda *a,**kw:completed)
    result=executor._run_checker(PreparedChecker(['checker'],tmp_path),tmp_path,1,'','42\n','42\n','case',strict_errors=strict)
    assert result.status=='system_error' and result.failed_testcase_order==1
    assert '측정 정보가 없습니다' in result.message


@pytest.mark.parametrize('strict',[False,True])
@pytest.mark.parametrize('returncode',[0,1,2,3,4,7,8,124,127,137,-9,-11])
def test_checker_rejection_and_failure_exit_codes_are_not_conflated(tmp_path,monkeypatch,strict,returncode):
    executor=JudgeExecutor(tmp_path,sandbox_mode='local')
    completed=subprocess.CompletedProcess(['checker'],returncode,'','checker diagnostic')
    monkeypatch.setattr(executor,'_run_command',lambda *a,**kw:completed)
    result=executor._run_checker(PreparedChecker(['checker'],tmp_path),tmp_path,1,'','42\n','41\n','case',strict_errors=strict)
    if returncode==0:
        assert result is None
    elif returncode in ({1,2} if strict else {1,2,4,8}):
        assert result.status=='wrong_answer'
    else:
        assert result.status=='system_error' and result.failed_testcase_order==1
        assert 'checker failed' in result.message
        assert '(exit '+str(returncode)+')' in result.message
