#!/usr/bin/python3
"""Guard the eight Intel judge VMs and pin both threads of four physical cores."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

PROFILE = Path('/etc/zoj-agent-pve03-profile.json')


def require(value, message):
    if not value:
        raise RuntimeError(message)


def config(vmid):
    result = {}
    for line in Path(f'/etc/pve/local/qemu-server/{vmid}.conf').read_text().splitlines():
        if line.startswith('['):
            break
        if ': ' in line:
            key, value = line.split(': ', 1)
            result[key] = value
    return result


def cpu_map(first):
    # Adjacent guest IDs are SMT siblings. CPU0/1 own the control core;
    # the existing shared CPU leases select actor CPUs 2, 4 and 6.
    return {0: first+3, 1: first+43, 2: first, 3: first+40,
            4: first+1, 5: first+41, 6: first+2, 7: first+42}


def topology(profile):
    require(os.geteuid() == 0 and socket.gethostname().split('.')[0] == 'pve03', 'Wrong host')
    require(profile['hostname'] == 'pve03' and profile['frequency_khz'] == 2200000, 'Unreviewed clock profile')
    require(profile['cpu_model_contains'] in Path('/proc/cpuinfo').read_text(), 'Unexpected CPU model')
    require(Path('/sys/devices/system/cpu/online').read_text().strip() == '0-79', 'Unexpected online CPUs')
    groups = {int(vm): cpu_map(first) for vm, first in profile['vm_first_cores'].items()}
    require(set(groups) == {111,112,113,114,115,116,132,133}, 'Unreviewed judge inventory')
    seen = set()
    for mapping in groups.values():
        group = set(mapping.values())
        require(len(group) == 8 and not group & seen, 'Overlapping judge CPU ownership')
        seen.update(group)
        node = 0 if min(group) < 20 else 1
        for cpu in group:
            require(Path(f'/sys/devices/system/cpu/cpu{cpu}/node{node}').exists(), 'Unexpected CPU NUMA node')
            path = Path(f'/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list')
            require(set(map(int, path.read_text().strip().split(','))) == {cpu % 40, cpu % 40+40}, 'Unexpected SMT topology')
    require(len(seen) == 64, 'Expected 32 dedicated physical cores')
    return groups


def frequency(groups):
    turbo = Path('/sys/devices/system/cpu/intel_pstate/no_turbo')
    if turbo.read_text().strip() != '1':
        turbo.write_text('1')
        time.sleep(.5)
    require(turbo.read_text().strip() == '1', 'Turbo must be disabled')
    for cpu in sorted({cpu for mapping in groups.values() for cpu in mapping.values()}):
        path = Path(f'/sys/devices/system/cpu/cpu{cpu}/cpufreq')
        def correct():
            return all(int((path/key).read_text()) == 2200000 for key in ('scaling_min_freq','scaling_max_freq'))
        if correct():
            continue
        if int((path/'scaling_min_freq').read_text()) > 2200000:
            (path/'scaling_min_freq').write_text('2200000')
        (path/'scaling_max_freq').write_text('2200000')
        (path/'scaling_min_freq').write_text('2200000')
        for _ in range(20):
            if correct():
                break
            time.sleep(.05)
        require(correct(), f'CPU {cpu} frequency mismatch')


def inventory(groups):
    for vm, mapping in groups.items():
        conf = config(vm)
        first = min(mapping.values())
        node = 0 if first < 20 else 1
        require(set(map(int, conf.get('affinity','').split(','))) == set(mapping.values()), f'VM {vm} CPU ownership mismatch')
        require(conf.get('cores') == '8' and conf.get('sockets','1') == '1', f'VM {vm} must expose eight vCPUs')
        require(conf.get('args') == '-smp 8,sockets=1,cores=4,threads=2,maxcpus=8', f'VM {vm} SMT topology mismatch')
        require(conf.get('memory') == '14336' and conf.get('balloon') == '0', f'VM {vm} memory mismatch')
        require(conf.get('numa') == '1' and conf.get('numa0') == f'cpus=0-7,hostnodes={node},memory=14336,policy=bind', f'VM {vm} NUMA mismatch')
    for path in Path('/etc/pve/local/qemu-server').glob('*.conf'):
        vm = int(path.stem)
        require(vm in groups or (vm == 190 and config(vm).get('template') == '1'), 'Unexpected VM on dedicated judge host')


def qmp_threads(vmid, pid):
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(8)
        connection.connect(f'/run/qemu-server/{vmid}.qmp')
        with connection.makefile('rwb') as stream:
            json.loads(stream.readline())
            def command(name):
                stream.write((json.dumps({'execute':name})+'\n').encode())
                stream.flush()
                while line := stream.readline():
                    reply = json.loads(line)
                    require('error' not in reply, 'QMP rejected CPU query')
                    if 'return' in reply:
                        return reply['return']
                raise RuntimeError('QMP connection closed')
            command('qmp_capabilities')
            rows = command('query-cpus-fast')
    tids = {row['cpu-index']:row['thread-id'] for row in rows}
    require(set(tids) == set(range(8)) and len(set(tids.values())) == 8, 'Expected eight distinct vCPU threads')
    require(all(Path(f'/proc/{pid}/task/{tid}').exists() for tid in tids.values()), 'QMP thread does not belong to this VM')
    return tids


def pin(vmid, mapping):
    pid = int(Path(f'/run/qemu-server/{vmid}.pid').read_text())
    args = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
    require(b'-id' in args and args[args.index(b'-id')+1] == str(vmid).encode(), 'Wrong QEMU process')
    tids = qmp_threads(vmid, pid)
    group = ','.join(map(str, sorted(mapping.values())))
    subprocess.run(['systemctl','set-property','--runtime',f'{vmid}.scope','AllowedCPUs='+group], check=True)
    by_tid = {tid:mapping[index] for index,tid in tids.items()}
    for task in Path(f'/proc/{pid}/task').iterdir():
        try:
            os.sched_setaffinity(int(task.name), {by_tid.get(int(task.name), mapping[0])})
        except ProcessLookupError:
            continue
    require(qmp_threads(vmid, pid) == tids, 'vCPU identity changed during pinning')
    require(all(os.sched_getaffinity(tid) == {mapping[index]} for index,tid in tids.items()), 'vCPU pin verification failed')


def main():
    if len(sys.argv) > 2 and sys.argv[2] in ('pre-stop','post-stop'):
        return
    profile = json.loads(PROFILE.read_text())
    groups = topology(profile)
    if sys.argv[1:] == ['frequency']:
        frequency(groups)
        return
    vmid, phase = int(sys.argv[1]), sys.argv[2]
    require(vmid in groups and phase in ('pre-start','post-start'), 'Unapproved judge start')
    inventory(groups)
    frequency(groups)
    if phase == 'post-start':
        pin(vmid, groups[vmid])


if __name__ == '__main__':
    main()
