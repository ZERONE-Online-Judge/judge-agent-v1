import shutil
import sys
from pathlib import Path

import pytest


@pytest.fixture
def host_runtime_for_verdict_semantics(monkeypatch):
    """Use explicit local test doubles, not claims about installed pinned tools.

    Native Isolate mocks retain catalog command paths. Only preexisting local
    verdict mechanics tests translate unavailable tools to their host peers.
    New catalog/admission tests and actual staging executors do not use this.
    """
    from app.executor import JudgeExecutor
    from app.judge_catalog import TOOLS
    original = JudgeExecutor._run_command
    replacements = {}
    for name, tool in TOOLS.items():
        if name.startswith("python") or name == "pypy3": replacement = sys.executable
        elif name.startswith("gpp"): replacement = shutil.which("g++")
        elif name.startswith("gcc"): replacement = shutil.which("gcc")
        else: continue
        replacements[tool] = replacement
    def run(self, command, *args, **kwargs):
        if self.sandbox_mode == "local" and command[0] in replacements and not Path(command[0]).exists():
            command = [replacements[command[0]], *command[1:]]
        return original(self, command, *args, **kwargs)
    monkeypatch.setattr(JudgeExecutor, "_run_command", run)


from types import SimpleNamespace


# Explicit double only for tests that already simulate Isolate.
@pytest.fixture
def simulated_taskfs(monkeypatch, tmp_path_factory):
    from app import executor
    created = []
    def create(root, **kwargs):
        folder = tmp_path_factory.mktemp('simulated-taskfs')
        values = {'folder':folder,'work':folder/'work','tmp':folder/'tmp',
                  'box':folder/'box','streams':folder/'streams','shm':folder/'shm'}
        for key, path in values.items():
            if key != 'folder':path.mkdir()
        arena = SimpleNamespace(**values, reservation=kwargs['extra_reserved_bytes'])
        arena.mount_shm = lambda size:setattr(arena, "shm_size", size)
        arena.close = lambda:shutil.rmtree(folder)
        created.append(arena)
        return arena
    monkeypatch.setattr(executor.TaskFilesystem,'create',create)
    yield created
    for arena in created:
        if arena.folder.exists():shutil.rmtree(arena.folder)


@pytest.fixture
def simulated_editor_taskfs(monkeypatch):
    """Pure opaque launch tests supply no Docker/privileged resources.

    Explicit opt-in only: actual sandbox tests and Docker-controller contract
    tests never request this fixture. Native taskFS simulation stays separate.
    """
    from app import editor_executor
    import hashlib
    owners,created={},{}
    class FixedTaskFilesystem:
        def __init__(self,folder,name,labels,**kwargs):
            self.labels=labels;self.name=name;self.value={'volume':'finite-'+name};owners[name]=self
        def open(self,check): check()
        def runtime_mounts(self): return []
        def close(self): pass
    monkeypatch.setattr(editor_executor,'DockerTaskFilesystem',FixedTaskFilesystem)
    def create(args,**kwargs):
        assert args[:2]==['docker','create']
        name=args[args.index('--name')+1];cid=hashlib.sha256(name.encode()).hexdigest();created[cid]=args
        return SimpleNamespace(returncode=0,stdout=cid,stderr='')
    def inspect(kind,cid):
        args=created[cid];name=args[args.index('--name')+1];fs=owners[name]
        memory=int(next(x for x in args if x.startswith('--memory=')).split('=')[1][:-1])*1024**2
        cpu=next((x.split('=')[1]for x in args if x.startswith('--cpuset-cpus=')),'')
        return dict(Id=cid,Name='/'+name,Image=args[-1],Config={'Labels':fs.labels},State=dict(Status='created',Running=False,Pid=0),HostConfig=dict(NetworkMode='none',ReadonlyRootfs=True,Privileged=False,NanoCpus=10**9,Memory=memory,MemorySwap=memory,PidsLimit=128,CpusetCpus=cpu),Mounts=[dict(Type='volume',Name='control'if d=='/control'else fs.value['volume'],Destination=d,RW=True)for d in('/work','/streams','/control')])
    monkeypatch.setattr(editor_executor,'taskfs_inspect',inspect)
    return create
