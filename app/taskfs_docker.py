"""Owned Docker references for a canonical finite task filesystem.

Only trusted callers construct this object. None of its paths, geometry, image,
or device fields are accepted from an execution payload. Receipt writes precede
external mutations; uncertain cleanup deliberately preserves the receipt.
"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from uuid import UUID, uuid4

DISK_BYTES = 4 * 1024**3
DISK_INODES = 65536
OPAQUE_EXTRA_BYTES = 3 * 1024**3
LABEL = 'zoj.taskfs.'
TOKEN = re.compile(r'[a-f0-9]{32}')
IMAGE = re.compile(r'sha256:[a-f0-9]{64}')
LOOP = re.compile(r'/dev/loop[0-9]+')
RECEIPT = re.compile(r'\.taskfs-[a-f0-9]{32}\.json')


class DockerTaskFSError(RuntimeError):
    pass


def require(value, message):
    if not value:
        raise DockerTaskFSError(message)


def docker(*args, missing=False, timeout=20):
    result = subprocess.run(['docker', *args], capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        absent = any(value in result.stderr.lower() for value in
                     ('no such container', 'no such volume', 'no such object'))
        if missing and absent:
            return None
        raise DockerTaskFSError('TaskFS Docker command failed: ' + ' '.join(args[:2]))
    return result.stdout.strip()


def inspect(kind, name):
    output = docker(kind, 'inspect', name, missing=True)
    if output is None:
        return None
    try:
        value = json.loads(output)
        require(isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict),
                'Ambiguous taskFS Docker object')
        return value[0]
    except (ValueError, TypeError) as error:
        raise DockerTaskFSError('Invalid taskFS Docker inspection') from error


def labels_match(actual, expected):
    require(isinstance(actual, dict) and all(actual.get(key) == value for key, value in expected.items()),
            'TaskFS Docker ownership changed')


def remove_container(name, labels, image=None):
    item = inspect('container', name)
    if item is None:
        return
    labels_match(item.get('Config', {}).get('Labels'), labels)
    require(item.get('Name') == '/' + name, 'TaskFS container name changed')
    if image is not None:
        require(item.get('Image') == image, 'TaskFS helper image changed')
    docker('container', 'rm', '-fv', name)
    require(inspect('container', name) is None, 'TaskFS actor remains present')


def validate_ready(value, token, control_root):
    require(isinstance(value, dict) and value.get('token') == token and value.get('stage') == 'mounted',
            'Unexpected taskFS ready token/state')
    require(value.get('size_bytes') == DISK_BYTES and value.get('inode_limit') == DISK_INODES
            and value.get('extra_reserved_bytes') == OPAQUE_EXTRA_BYTES, 'TaskFS geometry changed')
    device, rdev = value.get('loop_device'), value.get('loop_rdev')
    require(isinstance(device, str) and LOOP.fullmatch(device) and isinstance(rdev, int)
            and not isinstance(rdev, bool) and os.major(rdev) == 7, 'Invalid taskFS loop identity')
    try:
        require(str(UUID(value.get('filesystem_uuid'))) == value['filesystem_uuid'], 'Invalid taskFS UUID')
    except (ValueError, TypeError, AttributeError) as error:
        raise DockerTaskFSError('Invalid taskFS UUID') from error
    folder = Path(control_root) / ('task-' + token)
    expected = {'folder': folder, 'mount_root': folder/'view', 'work': folder/'view/work',
                'box': folder/'view/box', 'tmp': folder/'view/tmp', 'streams': folder/'view/streams'}
    require(all(value.get(key) == str(path) for key, path in expected.items()), 'TaskFS path changed')
    return value


def helper_source_hashes():
    root=Path(__file__).resolve().parent
    return {name:hashlib.sha256((root/name).read_bytes()).hexdigest()
            for name in ('taskfs.py','workspace_registry.py')}


def verify_helper_image(item, expected_sources):
    require(item is not None and isinstance(item.get('Id'),str) and IMAGE.fullmatch(item['Id']),
            'Build the trusted taskFS helper image before local execution')
    labels=item.get('Config',{}).get('Labels',{})
    require(labels.get('zoj.taskfs.protocol')=='v1', 'Unsupported taskFS helper image')
    for name,digest in expected_sources.items():
        require(labels.get('zoj.taskfs.source.'+name.removesuffix('.py'))==digest,
                'TaskFS helper canonical source mismatch')
    return item['Id']


def resolve_helper_image(label):
    item = inspect('image',label)
    return verify_helper_image(item,helper_source_hashes())


class DockerTaskFilesystem:
    def __init__(self, workspace, actor_name, labels, *, pool_root=None, helper_image=None):
        require(not Path(workspace).is_symlink(), 'Unsafe trusted workspace symlink')
        self.workspace = Path(workspace).resolve()
        require(self.workspace.is_dir() and not self.workspace.is_symlink(), 'Missing trusted workspace')
        require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,199}', actor_name), 'Invalid actor name')
        require((pool_root is None) != (helper_image is None), 'Select exactly one taskFS backend')
        if helper_image is not None:
            require(IMAGE.fullmatch(helper_image), 'TaskFS helper must be an immutable image')
        self.token = uuid4().hex
        self.labels = {**labels, LABEL+'token': self.token,
                       LABEL+'owner': hashlib.sha256(str(self.workspace).encode()).hexdigest()}
        self.receipt = self.workspace / ('.taskfs-' + self.token + '.json')
        self.arena = None
        self.value = {'version': 1, 'token': self.token, 'actor': actor_name,
            'labels': self.labels, 'volume': 'zoj-taskfs-' + self.token,
            'pool_root': str(Path(pool_root).resolve()) if pool_root is not None else None,
            'helper': 'zoj-taskfs-helper-' + self.token if helper_image else None,
            'helper_image': helper_image,
            'pool_volume': 'zoj-taskfs-pool-' + hashlib.sha256(str(self.workspace.parent).encode()).hexdigest()[:24]
                           if helper_image else None,
            'ready': None, 'phase': 'intent',
            'helper_sources':helper_source_hashes() if helper_image else None}
        self._write(exclusive=True)

    @classmethod
    def from_receipt(cls, path):
        path = Path(path)
        require(RECEIPT.fullmatch(path.name), 'Invalid taskFS receipt name')
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1 and info.st_size <= 16384,
                'Unsafe taskFS receipt')
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as stream:
            value = json.loads(stream.read(16385))
        require(isinstance(value, dict) and set(value) == {'version','token','actor','labels','volume',
            'pool_root','helper','helper_image','pool_volume','ready','phase','helper_sources'} and value['version'] == 1,
            'Invalid taskFS receipt')
        require(value.get('phase') in {'intent','helper-intent','fs-intent','ready','volume-intent','mounted'}, 'Invalid taskFS mutation phase')
        token = value['token']
        require(isinstance(token, str) and TOKEN.fullmatch(token)
                and path.name == '.taskfs-'+token+'.json' and value['volume'] == 'zoj-taskfs-'+token,
                'Changed taskFS receipt identity')
        result = cls.__new__(cls)
        result.workspace = path.parent.resolve();result.token = token;result.receipt = path
        result.labels = value['labels'];result.arena = None;result.value = value
        require(isinstance(result.labels, dict) and result.labels.get(LABEL+'token') == token
                and result.labels.get(LABEL+'owner') == hashlib.sha256(str(result.workspace).encode()).hexdigest(),
                'Changed taskFS receipt owner')
        require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,199}',value['actor']), 'Changed actor name')
        require((value['pool_root'] is None) != (value['helper_image'] is None), 'Invalid taskFS backend')
        if value['helper_image'] is not None:
            sources=value['helper_sources']
            require(isinstance(sources,dict) and set(sources)=={'taskfs.py','workspace_registry.py'}
                    and all(isinstance(v,str) and re.fullmatch(r'[a-f0-9]{64}',v) for v in sources.values()),
                    'Changed taskFS helper sources')
            require(IMAGE.fullmatch(value['helper_image']) and value['helper'] == 'zoj-taskfs-helper-'+token
                    and value['pool_volume'] == 'zoj-taskfs-pool-'+hashlib.sha256(str(result.workspace.parent).encode()).hexdigest()[:24],
                    'Changed taskFS helper identity')
        else:
            require(value['helper'] is None and value['pool_volume'] is None and value['helper_sources'] is None
                    and value['pool_root'] == str(result.workspace.parent / '.taskfs'), 'Changed taskFS pool root')
        if value['ready'] is not None:
            validate_ready(value['ready'], token, result.control_root)
        return result

    @property
    def control_root(self):
        return self.value['pool_root'] or '/state/.taskfs'

    def _write(self, exclusive=False):
        target = self.receipt if exclusive else self.receipt.with_suffix('.tmp')
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump(self.value, stream, sort_keys=True)
                stream.flush();os.fsync(stream.fileno())
            if not exclusive:
                os.replace(target, self.receipt)
            directory = os.open(self.workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try: os.fsync(directory)
            finally: os.close(directory)
        finally:
            if not exclusive: target.unlink(missing_ok=True)

    def _helper_args(self, action):
        return ['python', '-m', 'app.taskfs', action, '--root', '/state/.taskfs', '--token', self.token,
                '--bytes', str(DISK_BYTES), '--inodes', str(DISK_INODES),
                '--extra-reserved-bytes', str(OPAQUE_EXTRA_BYTES)]

    def _pool(self, create=True):
        name = self.value['pool_volume']
        labels = {LABEL+'pool': hashlib.sha256(str(self.workspace.parent).encode()).hexdigest()}
        if inspect('volume',name) is None and create:
            docker('volume','create','--driver','local',
                   *(part for k,v in labels.items() for part in ('--label',k+'='+v)), name)
        item = inspect('volume',name)
        require(item is not None and item.get('Name') == name and item.get('Driver') == 'local'
                and not item.get('Options'), 'Changed taskFS persistent pool')
        labels_match(item.get('Labels'),labels)

    def open(self, check=lambda: None):
        check()
        if self.value['helper'] is None:
            from .taskfs import TaskFilesystem
            self.value['phase'] = 'fs-intent';self._write()
            self.arena = TaskFilesystem.create(self.control_root, token=self.token,
                size_bytes=DISK_BYTES, inode_limit=DISK_INODES, extra_reserved_bytes=OPAQUE_EXTRA_BYTES)
            ready = self.arena.status()
        else:
            require(verify_helper_image(inspect('image',self.value['helper_image']),self.value['helper_sources'])
                    ==self.value['helper_image'],'TaskFS helper image changed')
            self._pool()
            helper = self.value['helper']
            require(inspect('container',helper) is None, 'TaskFS helper name already exists')
            self.value['phase'] = 'helper-intent';self._write()
            docker('run','-d','--init','--name',helper,
                   *(part for k,v in self.labels.items() for part in ('--label',k+'='+v)),
                   '--label',LABEL+'role=helper','--privileged','--network=none','--read-only','--pids-limit=64',
                   '--memory=256m','--memory-swap=256m','--cpus=1',
                   '--mount','type=volume,src='+self.value['pool_volume']+',dst=/state,volume-nocopy',
                   self.value['helper_image'],*self._helper_args('serve'), timeout=150)
            deadline = time.monotonic()+150
            while True:
                check()
                item = inspect('container',helper)
                require(item is not None and item.get('Image') == self.value['helper_image'], 'TaskFS helper disappeared')
                labels_match(item.get('Config',{}).get('Labels'), self.labels)
                raw = docker('logs','--tail','1',helper)
                require(len(raw) <= 16384, 'TaskFS helper response exceeds limit')
                if raw:
                    ready = json.loads(raw)
                    if ready.get('ready') is False and ready.get('error') == 'capacity':
                        from .taskfs import TaskFSCapacityError
                        raise TaskFSCapacityError('Finite task filesystem capacity is reserved')
                    require(ready.get('ready') is True, 'TaskFS helper did not become ready')
                    require(item.get('State',{}).get('Running'), 'TaskFS owner exited during setup')
                    break
                require(item.get('State',{}).get('Running') and time.monotonic()<deadline,
                        'TaskFS helper setup failed or timed out')
                time.sleep(.1)
        self.value['ready'] = validate_ready(ready,self.token,self.control_root)
        self.value['phase'] = 'ready';self._write()
        require(inspect('volume',self.value['volume']) is None, 'TaskFS volume name already exists')
        options = {'type':'ext4','device':ready['loop_device'],'o':'rw,nodev,nosuid'}
        self.value['phase'] = 'volume-intent';self._write()
        docker('volume','create','--driver','local',
               *(part for k,v in self.labels.items() for part in ('--label',k+'='+v)),
               *(part for k,v in options.items() for part in ('--opt',k+'='+v)),self.value['volume'])
        self._volume()
        self.value['phase'] = 'mounted';self._write()
        return self

    def _volume(self):
        item = inspect('volume',self.value['volume'])
        if item is None: return None
        ready = self.value['ready']
        require(ready is not None, 'TaskFS volume exists without ready identity')
        require(item.get('Name') == self.value['volume'] and item.get('Driver') == 'local'
                and item.get('Options') == {'type':'ext4','device':ready['loop_device'],'o':'rw,nodev,nosuid'},
                'TaskFS volume device/options changed')
        labels_match(item.get('Labels'),self.labels)
        return item

    def runtime_mounts(self):
        ready = validate_ready(self.value['ready'],self.token,self.control_root)
        require(self._volume() is not None, 'Finite taskFS volume disappeared before actor start')
        if self.value['helper'] is not None:
            helper=inspect('container',self.value['helper'])
            require(helper is not None and helper.get('Image')==self.value['helper_image']
                    and helper.get('State',{}).get('Running'), 'TaskFS owner is not alive before actor start')
            labels_match(helper.get('Config',{}).get('Labels'),self.labels)
        volume = self.value['volume']
        return ['--label',LABEL+'role=actor','--mount','type=volume,src='+volume+',dst=/work,volume-subpath=work,volume-nocopy',
                '--mount','type=volume,src='+volume+',dst=/streams,volume-subpath=streams,volume-nocopy',
                '--volume','/control',
                '--tmpfs','/tmp:rw,nosuid,nodev,size=128m,nr_inodes=65536,mode=1777',
                '--tmpfs','/dev/shm:rw,nosuid,nodev,noexec,size=64m,nr_inodes=65536,mode=1777',
                '--env','ZOJ_TASKFS_RDEV='+str(ready['loop_rdev']),
                '--env','ZOJ_TASKFS_BYTES='+str(DISK_BYTES),
                '--env','ZOJ_TASKFS_INODES='+str(DISK_INODES)]

    def close(self):
        remove_container(self.value['actor'],self.labels)
        if self._volume() is not None:
            docker('volume','rm',self.value['volume'])
            require(inspect('volume',self.value['volume']) is None, 'TaskFS volume reference remains')
        if self.value['helper'] is None:
            from .taskfs import TaskFilesystem
            folder = Path(self.control_root)/('task-'+self.token)
            arena=self.arena
            if arena is None and (folder.exists() or folder.is_symlink()):
                arena=TaskFilesystem.from_state(self.control_root,self.token)
            if arena is not None:
                # from_state validates owned metadata even after a partial
                # setup. Geometry and any published identity remain fixed.
                stored=arena.status(verified=True)
                require(stored.get('size_bytes')==DISK_BYTES and stored.get('inode_limit')==DISK_INODES
                        and stored.get('extra_reserved_bytes')==OPAQUE_EXTRA_BYTES,
                        'Direct taskFS stored geometry changed')
                if self.value['ready'] is not None:
                    require(all(stored.get(key)==self.value['ready'].get(key)
                                for key in ('filesystem_uuid','loop_device','loop_rdev')),
                            'Direct taskFS published identity changed')
                arena.close()
        elif self.value['phase'] != 'intent':
            require(verify_helper_image(inspect('image',self.value['helper_image']),self.value['helper_sources'])
                    ==self.value['helper_image'],'TaskFS helper image changed')
            self._pool(create=False)
            helper = self.value['helper']
            item = inspect('container',helper)
            if item is not None:
                labels_match(item.get('Config',{}).get('Labels'),self.labels)
                require(item.get('Image') == self.value['helper_image'], 'TaskFS helper image changed')
            if item is not None and item.get('State',{}).get('Running') and self.value['ready'] is None:
                # Cancellation during fallocate/mkfs must not race a live
                # create with a second close process. Stop the whole helper
                # PID namespace first, retain its object/state, then recover.
                docker('container','stop','--time','10',helper,timeout=20)
                item=inspect('container',helper)
                require(item is not None and not item.get('State',{}).get('Running'),
                        'TaskFS helper setup is still active')
            closed_live_helper=item is not None and item.get('State',{}).get('Running')
            if closed_live_helper:
                raw = docker('exec',helper,*self._helper_args('close'),timeout=90)
            else:
                # A controller/host crash may stop the helper but leave its
                # durable pool state and loop association. A new trusted
                # namespace closes that exact token; it never allocates anew.
                recovery = helper + '-close'
                previous = inspect('container',recovery)
                if previous is not None:
                    remove_container(recovery,self.labels,self.value['helper_image'])
                raw = docker('run','--init','--name',recovery,
                    *(part for k,v in self.labels.items() for part in ('--label',k+'='+v)),
                    '--label',LABEL+'role=helper','--privileged','--network=none','--read-only',
                    '--pids-limit=64','--memory=256m','--memory-swap=256m','--cpus=1',
                    '--mount','type=volume,src='+self.value['pool_volume']+',dst=/state,volume-nocopy',
                    self.value['helper_image'],*self._helper_args('close'),timeout=120)
                remove_container(recovery,self.labels,self.value['helper_image'])
            result = json.loads(raw)
            require(result == {'closed':True,'token':self.token}, 'TaskFS helper close is unconfirmed')
            if closed_live_helper:
                # serve releases its canonical registry lease after seeing the
                # deleted folder. Do not SIGKILL it in that short interval.
                deadline=time.monotonic()+5
                while True:
                    stopped=inspect('container',helper)
                    require(stopped is not None and stopped.get('Image')==self.value['helper_image'],
                            'TaskFS owner vanished before lease release')
                    labels_match(stopped.get('Config',{}).get('Labels'),self.labels)
                    if not stopped.get('State',{}).get('Running'):
                        require(stopped.get('State',{}).get('ExitCode')==0,
                                'TaskFS owner lease release failed')
                        break
                    require(time.monotonic()<deadline,'TaskFS owner lease release remains active')
                    time.sleep(.05)
            remove_container(helper,self.labels,self.value['helper_image'])
        self.receipt.unlink()
        directory = os.open(self.workspace,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try: os.fsync(directory)
        finally: os.close(directory)


def recover_workspace(workspace):
    """Caller holds the workspace's exclusive/inactive ownership lease."""
    for receipt in sorted(Path(workspace).glob('.taskfs-*.json')):
        DockerTaskFilesystem.from_receipt(receipt).close()


def recover_registered_workspaces(work_root):
    """Release Docker refs before canonical loop recovery, without deleting roots.

    The registry's existing per-path lease is the outer lifetime owner. The
    helper's own taskFS lease may remain live after its client was SIGKILLed.
    Only this inactive outer lease permits reclaiming that helper.
    """
    from .workspace_registry import WorkspaceRegistry
    registry = WorkspaceRegistry(work_root)
    with registry._gate():
        for marker in registry.directory.glob('*.json'):
            path = registry._record(marker)
            if not re.fullmatch(r'editor-task-[a-f0-9]{32}',path.name):
                continue
            with registry._open_lock(registry._lock_name(path.name)) as lock:
                try:
                    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                recover_workspace(path)


def policy_fingerprint():
    """Identity changes with controller/engine code, fixed geometry or mappings."""
    root = Path(__file__).resolve().parent
    sources = {name: hashlib.sha256((root/name).read_bytes()).hexdigest()
               for name in ('taskfs.py','taskfs_docker.py','workspace_registry.py')}
    policy = {'version':1,'disk_bytes':DISK_BYTES,'disk_inodes':DISK_INODES,
              'extra_reserved_bytes':OPAQUE_EXTRA_BYTES,'work':'volume-subpath:work',
              'streams':'volume-subpath:streams','control':'private-anonymous-volume',
              'tmp_bytes':128*1024**2,'shm_bytes':64*1024**2,'tmpfs_inodes_each':65536,
              'granularity':'invocation;interactive-pair-shares','sources':sources}
    return hashlib.sha256(json.dumps(policy,sort_keys=True,separators=(',',':')).encode()).hexdigest()
