"""Build the trusted FD-only flush child inside the pinned judge-agent image."""
import hashlib
import json
from pathlib import Path
import subprocess

source = Path('/app/app/taskfs_flush.c')
target = Path('/usr/local/libexec/zoj-taskfs-flush')
target.parent.mkdir(parents=True, exist_ok=True)
subprocess.run(['gcc', '-O2', '-std=c11', '-Wall', '-Wextra', '-Werror',
                '-fPIE', '-pie', '-Wl,-z,relro,-z,now', str(source), '-o', str(target)],
               check=True, timeout=60)
target.chmod(0o755)
receipt = target.with_suffix('.json')
receipt.write_text(json.dumps(dict(schema='zoj-taskfs-flush/v1',
    source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
    binary_sha256=hashlib.sha256(target.read_bytes()).hexdigest()), sort_keys=True) + '\n')
receipt.chmod(0o644)
