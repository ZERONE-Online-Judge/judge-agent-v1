#!/usr/bin/python3
"""Install the reviewed two-file update over the existing immutable runtime."""
import hashlib
import json
from pathlib import Path
import subprocess

root = Path('/opt/zoj-agent')
release = json.loads((root/'release.json').read_text())
require_version = '0.4.5'
assert release['version'] == require_version
assert Path('/sys/devices/system/cpu/online').read_text().strip() == '0-7'
for name, digest in release['source_sha256'].items():
    assert hashlib.sha256((root/'release-0.4.5'/name).read_bytes()).hexdigest() == digest
base = release['base_image']
row = json.loads(subprocess.check_output(['docker', 'image', 'inspect', base]))[0]
assert row['Id'] == base
subprocess.run(['docker','stop','--timeout','30','deploy-judge-agent-1'], check=False)
subprocess.run(['docker','tag',base,'zoj-agent:base-0.4.4-pve03'], check=True)
tag = 'zoj-agent:pve03-smt8-0.4.5'
subprocess.run(['docker','build','--network=none','--pull=false',
                '--build-arg',f"SOURCE_DATE_EPOCH={release['epoch']}",
                '--label',f"org.opencontainers.image.revision={release['source_revision']}",
                '--tag',tag,str(root/'release-0.4.5')], check=True)
subprocess.run(['docker','compose','-p','deploy','-f',str(root/'compose.json'),
                'up','-d','--no-build','--pull','never','--force-recreate'], check=True)
value = subprocess.check_output(['docker','exec','deploy-judge-agent-1','python','-c',
    'from app.version import AGENT_VERSION; print(AGENT_VERSION)'], text=True).strip()
assert value == require_version
c = json.loads(subprocess.check_output(['docker','inspect','deploy-judge-agent-1']))[0]
assert c['HostConfig']['CpusetCpus'] == '0,2,4,6'
assert c['HostConfig']['CgroupParent'] == 'zoj-workload.slice'
assert c['HostConfig']['NanoCpus'] == 4000000000
assert c['HostConfig']['Memory'] == 12884901888
assert c['Config']['Labels']['zoj.agent.version'] == require_version
Path('/var/lib/zoj-agent-release-0.4.5').write_text(json.dumps({'version':value,'image':c['Image']}))
print('Verified agent '+value+' on four primary threads of four SMT pairs')
