from pathlib import Path
import sys
from app.executor import JudgeExecutor


def test_compiler_diagnostics_are_bounded_tails_without_changing_raw_output_size(tmp_path):
    executor=JudgeExecutor(tmp_path,sandbox_mode='local')
    result=executor._run_compiler([sys.executable,'-c',"import sys;sys.stderr.write('x'*70000+'diagnostic-tail');sys.stdout.write('z'*70000+'stdout-tail');sys.exit(1)"],tmp_path)
    assert result.returncode==1
    assert len(result.stderr)==16*1024 and result.stderr.endswith('diagnostic-tail')
    assert len(result.stdout)==16*1024 and result.stdout.endswith('stdout-tail')
    assert result.stdout_size==70000+len('stdout-tail')
    # Ordinary submitted program output must retain the full declared bound.
    ordinary=executor._run_command([sys.executable,'-c',"print('x'*70000,end='')"],tmp_path,timeout_seconds=2,memory_limit_mb=128)
    assert len(ordinary.stdout)==70000
