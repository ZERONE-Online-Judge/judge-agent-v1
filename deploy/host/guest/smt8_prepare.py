"""Apply only to a stopped, reviewed judge guest through libguestfs."""
import json
from pathlib import Path
import shutil

root = Path('/opt/zoj-agent')
root.mkdir(mode=0o700, parents=True, exist_ok=True)
if not (root/'agent-ca').exists():
    shutil.copytree('/home/zoj-a1/zoj-maintenance/core-queue-pilot/agent-ca', root/'agent-ca')
for name in ('system', 'user'):
    folder = Path(f'/etc/systemd/system/{name}.slice.d')
    folder.mkdir(parents=True, exist_ok=True)
    (folder/'zoj-housekeeping.conf').write_text('[Slice]\nAllowedCPUs=0-1\n')
Path('/etc/systemd/system/zoj-workload.slice').write_text(
    '[Unit]\nDescription=ZOJ sandbox workloads\n[Slice]\nAllowedCPUs=0-7\n')
daemon = Path('/etc/docker/daemon.json')
conf = json.loads(daemon.read_text()) if daemon.exists() else {}
conf['cgroup-parent'] = 'zoj-workload.slice'
options = [v for v in conf.get('exec-opts', []) if not v.startswith('native.cgroupdriver=')]
conf['exec-opts'] = [*options, 'native.cgroupdriver=systemd']
daemon.parent.mkdir(parents=True, exist_ok=True)
daemon.write_text(json.dumps(conf, indent=2)+'\n')
for service in ('docker', 'containerd'):
    folder = Path(f'/etc/systemd/system/{service}.service.d')
    folder.mkdir(parents=True, exist_ok=True)
    (folder/'zoj-workload.conf').write_text(
        '[Unit]\nRequires=zoj-workload.slice\nAfter=zoj-workload.slice\n'
        '[Service]\nSlice=zoj-workload.slice\n')
old = Path('/etc/systemd/system/multi-user.target.wants/zoj-agent-provision.service')
if old.is_symlink():
    old.unlink()
new = Path('/etc/systemd/system/multi-user.target.wants/zoj-agent-release045.service')
if not new.exists():
    new.symlink_to('/etc/systemd/system/zoj-agent-release045.service')
for name in ('compose.json', 'release.json'):
    (root/name).chmod(0o600)
print('Configured workload cgroup parent and guest OS control CPUs')
