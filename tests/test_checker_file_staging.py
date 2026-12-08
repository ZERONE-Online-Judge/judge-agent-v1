"""Real ext4 host reservations + unprivileged fake arena staging only."""
from concurrent.futures import CancelledError,ThreadPoolExecutor
from dataclasses import FrozenInstanceError
import builtins
import errno
import hashlib
import os
from pathlib import Path
import stat
import tempfile
import threading

import pytest

import app.checker_file_staging as staging
import app.disk_spool as disk
from app.output_files import FileSnapshot
from app.owned_capture import CaptureOwner
from app.taskfs_native import stage_tree


OWNER=CaptureOwner('checker-job','attempt-1')


def test_fixed_write_shares_common_proof_but_keeps_file_checks_and_sync(host,monkeypatch):
    counts=[]
    for index,combined in enumerate((False,True),101):
        owner=reserve(host,index);group=owner._reservation;relative=owner._path('input')
        calls=dict(proof=0,entry=0,fdinfo=0,sync=0)
        original_proof,original_entry=group._check_filesystem_proof,group._check_entry
        original_open,original_sync=builtins.open,os.fsync
        def proof():calls['proof']+=1;return original_proof()
        def entry(value):calls['entry']+=1;return original_entry(value)
        def opened(path,*args,**kwargs):
            if isinstance(path,str)and path.startswith('/proc/self/fdinfo/'):calls['fdinfo']+=1
            return original_open(path,*args,**kwargs)
        def sync(fd):calls['sync']+=1;return original_sync(fd)
        with monkeypatch.context()as patch:
            patch.setattr(group,'_check_filesystem_proof',proof);patch.setattr(group,'_check_entry',entry)
            patch.setattr(builtins,'open',opened);patch.setattr(os,'fsync',sync)
            if combined:result=group.write_sealed(relative,iter((b'public',b' bytes')),12)
            else:
                with group.writer(relative)as writer:os.pwrite(writer.fileno(),b'public bytes',0)
                group.seal(relative)
        path=owner.job_dir/relative
        assert path.read_bytes()==b'public bytes'and stat.S_IMODE(path.stat().st_mode)==0o400
        assert path.stat().st_blocks*512>=group.info[relative].rounded_bytes
        assert not group.active_leases and not group._validation_active
        if combined:assert result.size_bytes==12 and result.sha256==hashlib.sha256(b'public bytes').hexdigest()
        counts.append(calls);owner.close();assert owner.cleanup_confirmed
    before,after=counts
    assert before['proof']==5 and after['proof']==2
    assert before['entry']==after['entry']==10
    assert before['sync']==after['sync']==1
    assert before['fdinfo']-after['fdinfo']==9


@pytest.mark.parametrize('operation',['ready','writer','seal','snapshot','close','alias_close','alias_fileno'])
def test_producer_reentry_is_rejected_even_if_producer_swallows_busy(host,operation):
    owner=reserve(host);group=owner._reservation;relative=owner._path('input');before=len(os.listdir('/proc/self/fd'))
    def blocks():
        alias=group.active_leases[0]
        actions=dict(ready=group.actor_ready,writer=lambda:group.writer(relative),seal=lambda:group.seal(relative),
            snapshot=lambda:group.snapshot_lease(relative),close=group.close,alias_close=alias.close,alias_fileno=alias.fileno)
        with pytest.raises(disk.DiskReservationBusy):actions[operation]()
        yield b'x'
    with pytest.raises(disk.DiskReservationError):owner._write('input',blocks(),1)
    assert owner._failed and not owner._written and not group.active_leases and not group._validation_active
    with pytest.raises(disk.DiskReservationBusy):group.actor_ready()
    owner.close();assert owner.cleanup_confirmed and len(os.listdir('/proc/self/fd'))<before


@pytest.mark.parametrize('fault',['iterator','cancel','oversize','short','type'])
def test_sealed_write_failure_closes_writer_and_allows_only_confirmed_cleanup(host,fault):
    owner=reserve(host);group=owner._reservation
    def blocks():
        if fault=='iterator':raise ValueError('synthetic producer failure')
        if fault=='cancel':raise CancelledError('synthetic cancellation')
        yield b'x'*(staging.CHUNK_BYTES+1)if fault=='oversize'else ('wrong type'if fault=='type'else b'')
    with pytest.raises((ValueError,CancelledError,disk.DiskReservationError)):owner._write('input',blocks(),1)
    assert not group.active_leases and not group._validation_active and not group._prepare_callback_active
    assert not owner._written
    with pytest.raises(disk.DiskReservationBusy):group.actor_ready()
    owner.close();assert owner.cleanup_confirmed


def test_cancel_callback_cannot_reenter_even_if_it_returns_false(host):
    owner=reserve(host);group=owner._reservation
    def cancelled():
        with pytest.raises(disk.DiskReservationBusy):group.close()
        return False
    owner.cancelled=cancelled
    with pytest.raises(disk.DiskReservationBusy):owner._write('input',iter((b'x',)),1)
    assert not group.active_leases and not owner._written
    owner.close();assert owner.cleanup_confirmed


def test_iter_callback_and_swallowed_stop_reentry_cannot_publish(host):
    for index,at_iter in enumerate((False,True),201):
        owner=reserve(host,index);group=owner._reservation
        class Blocks:
            def __iter__(self):
                if at_iter:
                    with pytest.raises(disk.DiskReservationBusy):group.close()
                return self
            def __next__(self):
                with pytest.raises(disk.DiskReservationBusy):group.actor_ready()
                raise StopIteration
        with pytest.raises(disk.DiskReservationError):owner._write('input',Blocks(),0)
        assert not owner._written and not group.active_leases and not group._validation_active
        owner.close();assert owner.cleanup_confirmed


def test_sealed_write_holds_same_lock_until_final_proof_then_releases_other_thread(host):
    owner=reserve(host);group=owner._reservation;entered,release,attempted=threading.Event(),threading.Event(),threading.Event()
    def blocks():
        entered.set();assert release.wait(3);yield b'x'
    def other():attempted.set();return group.actor_ready()
    with ThreadPoolExecutor(max_workers=2)as pool:
        writer=pool.submit(owner._write,'input',blocks(),1)
        assert entered.wait(2)
        ready=pool.submit(other);assert attempted.wait(2)
        assert not ready.done()
        release.set();assert writer.result(timeout=3).size_bytes==1
        assert ready.result(timeout=3)is True
    assert not group._validation_active and not group.active_leases
    owner.close();assert owner.cleanup_confirmed


def test_final_proof_failure_never_publishes_or_returns_an_alias(host,monkeypatch):
    owner=reserve(host);group=owner._reservation;original=group._check_filesystem_proof;calls=[]
    def proof():
        calls.append(True)
        if len(calls)==2:group._filesystem_proof=('synthetic changed namespace',())
        return original()
    try:
        with monkeypatch.context()as patch:
            patch.setattr(group,'_check_filesystem_proof',proof)
            with pytest.raises(disk.DiskReservationCleanup):owner.write_text('input','x')
        assert group._uncertain and not group.active_leases and not owner._written
        assert not group._validation_active and not group._preparing
        with pytest.raises(staging.CheckerStagingCleanup):owner.close()
    finally:_test_recover(owner)


@pytest.mark.parametrize('change',['path','parent','mode','link','extents'])
def test_fixed_write_retains_each_file_identity_permissions_links_and_extents(host,change):
    owner=reserve(host);group=owner._reservation;relative=owner._path('input');path=owner.job_dir/relative
    moved=path.with_name('preserved-original');linked=path.with_name('extra-link')
    def blocks():
        if change=='path':path.rename(moved);path.write_bytes(b'foreign')
        elif change=='parent':owner.case_dir.rename(owner.case_dir.with_name('preserved-parent'));owner.case_dir.mkdir(mode=0o700)
        elif change=='mode':path.chmod(0o644)
        elif change=='link':os.link(path,linked)
        else:os.ftruncate(group._entries[relative].descriptor,0)
        yield b'x'
    try:
        with pytest.raises(disk.DiskReservationError):owner._write('input',blocks(),1)
        assert not owner._written and not group.active_leases
        if change=='path':assert path.read_bytes()==b'foreign'and moved.exists()
        if change=='link':assert linked.exists()
    finally:_test_recover(owner)


def test_fixed_write_unknown_close_keeps_alias_and_never_retries_recycled_fd(host,monkeypatch):
    owner=reserve(host);group=owner._reservation;original=os.close;target=[]
    foreign=os.open(owner.case_dir,os.O_RDONLY|os.O_DIRECTORY)
    def close(fd):
        if group.active_leases and fd==group.active_leases[0]._fd:
            target.append(fd);original(fd);os.dup2(foreign,fd,inheritable=False)
            raise OSError(errno.EIO,'synthetic closed then reused alias')
        return original(fd)
    try:
        with monkeypatch.context()as patch:
            patch.setattr(os,'close',close)
            with pytest.raises(disk.DiskReservationCleanup):owner.write_text('input','x')
        assert len(target)==1 and group._uncertain and len(group.active_leases)==1
        assert group.active_leases[0]._uncertain and not owner._written
        with pytest.raises(disk.DiskReservationCleanup):group.active_leases[0].close()
        with pytest.raises(staging.CheckerStagingCleanup):owner.close()
        assert len(target)==1 and os.fstat(target[0]).st_ino==os.fstat(foreign).st_ino
    finally:
        _test_recover(owner)
        if target:original(target[0])
        original(foreign)


@pytest.fixture
def host():
    parent=Path('/data/project/zerone_online_judge/artifacts/judge-io-v1-20261207')
    if not parent.is_dir():parent=Path(__file__).resolve().parents[1]/'.pytest_cache'/'checker-staging'
    parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='checker-stage-test-',dir=parent) as temporary:
        root=Path(temporary);root.chmod(0o700)
        (root/'.taskfs').mkdir(mode=0o700)
        job=root/'job';job.mkdir(mode=0o755);job.chmod(0o755)
        checker=job/'checker';checker.mkdir(mode=0o755);checker.chmod(0o755)
        (checker/'checker').write_bytes(b'fake executable; never executed')
        (checker/'checker').chmod(0o755)
        (checker/'resource').write_bytes(b'checker resource')
        (checker/'resource').chmod(0o600)
        fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY)
        try:
            try:disk._filesystem_type(fd)
            except disk.DiskReservationUnsupported:pytest.skip('A real persistent ext4 fixture is required')
        finally:os.close(fd)
        yield root,job


@pytest.fixture
def arena():
    if not Path('/dev/shm').is_dir():pytest.skip('A separate-device unprivileged arena fixture is required')
    with tempfile.TemporaryDirectory(prefix='checker-arena-test-',dir='/dev/shm') as temporary:
        yield Path(temporary)


def reserve(host,order=1,maxima=None):
    return staging.CheckerCaseStaging.reserve(*host,OWNER,order,
        maxima or {name:1024**2 for name in staging.NAMES})


def complete(owner):
    owner.write_text('input','1 2\r\n')
    owner.write_text('expected','\ufeffanswer\u00a0\n')
    descriptor=os.memfd_create('checker-actual-unit',os.MFD_CLOEXEC)
    try:
        os.write(descriptor,b'actual\x00\xff\r\n')
        with FileSnapshot(descriptor) as snapshot:owner.write_snapshot('actual',snapshot)
    finally:os.close(descriptor)


def copy(owner,arena):
    metadata=owner.metadata
    command=[str(metadata.source_root/'checker'),*metadata.arguments]
    stage_tree(metadata.source_root,arena,command=command)
    return command


def apply(context,arena,command):
    return context.apply_after_stage(arena,source_root=context.metadata.source_root,
                                     command=command,arena_device=arena.stat().st_dev)


def test_exact_checker_factory_keeps_default_private_policy(host):
    root,job=host
    owner=reserve(host)
    assert owner.reservation_ready()
    paths=owner.policy.paths
    assert set(paths.values())=={'checker/checker-cases/001/'+name+'.txt' for name in staging.NAMES}
    for path in paths.values():
        info=(job/path).stat()
        assert info.st_size==0 and info.st_blocks*512>=1024**2 and stat.S_IMODE(info.st_mode)==0o600
    assert {p.name for p in (root/'.taskfs'/'.workspace-registry').iterdir()}=={'allocation.lock'}
    owner.close();assert owner.cleanup_confirmed
    # A new order exists, but generic private reserve still rejects0755 ancestors.
    case=job/'checker'/'checker-cases'/'002';case.mkdir(mode=0o700)
    with pytest.raises(disk.DiskReservationError,match='not private'):
        disk.DiskReservationSet.reserve(root/'.taskfs',job,OWNER,
            {'checker/checker-cases/002/input.txt':1024},workspace_root=root)
    assert not list(case.iterdir())


@pytest.mark.parametrize('order',[-1,True,1.5,'1',2147483648])
def test_invalid_checker_order_has_no_files(host,order):
    with pytest.raises(ValueError):reserve(host,order)
    assert not (host[1]/'checker'/'checker-cases').exists()


@pytest.mark.parametrize('mapping',[{}, {'input':1,'actual':1}, {'input':1,'actual':1,'expected':1,'extra':1},
    {'input':-1,'actual':1,'expected':1},{'input':1,'actual':True,'expected':1},
    {'input':1,'actual':staging.LIMIT+1,'expected':1}])
def test_only_three_bounded_roles_are_permitted(host,mapping):
    with pytest.raises(ValueError):
        staging.CheckerCaseStaging.reserve(*host,OWNER,1,mapping)
    assert not (host[1]/'checker'/'checker-cases').exists()


@pytest.mark.parametrize('mode',[0o700,0o755])
def test_only_qualified_checker_ancestor_modes_work(host,mode):
    (host[1]/'checker').chmod(mode)
    owner=reserve(host,1234)
    assert owner.policy.case_name=='1234'
    owner.close();assert owner.cleanup_confirmed


def test_sealed_sources_and_arena_permission_change_use_distinct_inodes(host,arena):
    before=len(os.listdir('/proc/self/fd'))
    owner=reserve(host);complete(owner)
    identities={name:(owner.case_dir/(name+'.txt')).stat().st_ino for name in staging.NAMES}
    assert stat.S_IMODE(owner.case_dir.stat().st_mode)==0o700
    assert all(stat.S_IMODE((owner.case_dir/(name+'.txt')).stat().st_mode)==0o400 for name in staging.NAMES)
    context=owner.stage_context()
    with pytest.raises(FrozenInstanceError):context.metadata.order=4
    with pytest.raises(staging.CheckerStagingBusy):owner.close()
    command=copy(owner,arena)
    copied=arena/'checker-cases'/'001'
    assert stat.S_IMODE(copied.stat().st_mode)==0o700
    assert apply(context,arena,command)==owner.metadata
    assert not context._leases and not owner._reservation.active_leases
    assert owner.reservation_ready()  # No preparation FD aliases before actor start.
    assert stat.S_IMODE(copied.stat().st_mode)==0o755
    assert stat.S_IMODE((arena/'checker-cases').stat().st_mode)==0o755
    assert stat.S_IMODE(arena.stat().st_mode)==0o755
    for name in staging.NAMES:
        src=owner.case_dir/(name+'.txt');dst=copied/(name+'.txt')
        assert src.read_bytes()==dst.read_bytes()
        assert src.stat().st_ino==identities[name] and src.stat().st_dev!=dst.stat().st_dev
        assert stat.S_IMODE(src.stat().st_mode)==0o400 and stat.S_IMODE(dst.stat().st_mode)==0o444
    assert stat.S_IMODE(owner.case_dir.stat().st_mode)==0o700
    assert stat.S_IMODE((arena/'resource').stat().st_mode)==0o600  # Other resources unchanged.
    with pytest.raises(staging.CheckerStagingBusy):owner.close()
    context.close();context.close();owner.close();owner.close()
    assert owner.cleanup_confirmed and not owner.case_dir.exists()
    assert len(os.listdir('/proc/self/fd'))==before


def test_canonical_stage_tree_skips_other_cases_and_context_only_modifies_selected(host,arena):
    first,second=reserve(host,1),reserve(host,2)
    complete(first);complete(second)
    with first.stage_context() as context:
        command=copy(first,arena)
        assert not (arena/'checker-cases'/'002').exists()
        apply(context,arena,command)
    assert stat.S_IMODE(second.case_dir.stat().st_mode)==0o700
    assert all(stat.S_IMODE(path.stat().st_mode)==0o400 for path in second.case_dir.iterdir())
    first.close();second.close()


def _test_recover(owner,context=None):
    # Test-only fault recovery knows whether injected OS close actually ran.
    if context is not None:
        for lease in context._leases.values():
            for fd in (lease._descriptor,getattr(lease._snapshot,'_fd',None)):
                if fd is not None:
                    try:os.close(fd)
                    except OSError as error:assert error.errno==errno.EBADF
        context._leases.clear();owner._contexts.discard(context)
    group=owner._reservation
    if group is not None:
        for entry in group._entries.values():
            for fd in (entry.descriptor,entry.parent_fd):
                if fd is not None:
                    try:os.close(fd)
                    except OSError as error:assert error.errno==errno.EBADF
        for fd in (group._workspace_fd,group._allocation_fd,group._root_fd,group._namespace_fd):
            if fd is not None:os.close(fd)


@pytest.mark.parametrize('change',['bytes','symlink','hardlink','extra-file','extra-case','directory-link','wrong-device','argv','source-root'])
def test_bad_copy_or_binding_is_rejected_before_actor_and_preserves_owner(host,arena,change):
    owner=reserve(host);complete(owner);context=owner.stage_context();command=copy(owner,arena)
    copied=arena/'checker-cases'/'001'
    path=copied/'actual.txt'
    if change=='bytes':path.chmod(0o600);path.write_bytes(b'wrong!');path.chmod(0o400)
    if change=='symlink':path.unlink();path.symlink_to(copied/'input.txt')
    if change=='hardlink':os.link(path,arena/'another-link')
    if change=='extra-file':(copied/'foreign').write_bytes(b'unknown')
    if change=='extra-case':(arena/'checker-cases'/'002').mkdir()
    if change=='directory-link':
        copied.rename(arena/'moved');copied.symlink_to(arena/'moved',target_is_directory=True)
    if change=='argv':command[-2]=str(owner.case_dir/'different.txt')
    try:
        with pytest.raises(staging.CheckerStagingIntegrity):
            context.apply_after_stage(arena,source_root=(owner.metadata.source_root/'wrong' if change=='source-root' else owner.metadata.source_root),
                command=command,arena_device=(owner._case_identity[0] if change=='wrong-device' else arena.stat().st_dev))
        assert owner._unsafe and not owner.cleanup_confirmed
        with pytest.raises(staging.CheckerStagingCleanup):context.close()
        with pytest.raises(staging.CheckerStagingCleanup):owner.close()
        assert all((owner.case_dir/(name+'.txt')).exists() for name in staging.NAMES)
        # Validation failures must not broadly make unknown/sibling data readable.
        if change in {'bytes','extra-file','extra-case','argv','source-root','wrong-device'}:
            assert stat.S_IMODE(copied.stat().st_mode)==0o700
    finally:_test_recover(owner,context)


def test_partial_write_cancel_closes_alias_and_allows_confirmed_cleanup(host,monkeypatch):
    owner=reserve(host);calls=[];original=os.pwrite
    def write(fd,body,offset):
        calls.append(1)
        if len(calls)>1:raise OSError(errno.ENOSPC,'synthetic partial checker write')
        return original(fd,body[:2],offset)
    monkeypatch.setattr(os,'pwrite',write)
    with pytest.raises(OSError):owner.write_text('input','input text')
    assert not owner._reservation.active_leases
    with pytest.raises(staging.CheckerStagingIntegrity):owner.reservation_ready()
    owner.close();assert owner.cleanup_confirmed


def test_cancelled_stage_closes_sources_without_quarantine_or_replay(host,arena,monkeypatch):
    owner=reserve(host);complete(owner);context=owner.stage_context();command=copy(owner,arena)
    owner.cancelled=lambda:True
    with pytest.raises(CancelledError):apply(context,arena,command)
    assert not context._leases and not owner._unsafe
    with pytest.raises(staging.CheckerStagingBusy):apply(context,arena,command)
    context.close();owner.close();assert owner.cleanup_confirmed


def test_active_stage_blocks_close_until_verified_and_all_aliases_closed(host,arena,monkeypatch):
    owner=reserve(host);complete(owner);context=owner.stage_context();command=copy(owner,arena)
    entered,release=threading.Event(),threading.Event()
    original=os.pread
    def read(fd,count,offset):
        entered.set();assert release.wait(3)
        return original(fd,count,offset)
    monkeypatch.setattr(os,'pread',read)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future=pool.submit(apply,context,arena,command)
        assert entered.wait(3)
        try:
            with pytest.raises(staging.CheckerStagingBusy):context.close()
            with pytest.raises(staging.CheckerStagingBusy):owner.close()
        finally:release.set();future.result(timeout=3)
    assert not context._leases and not owner._reservation.active_leases
    context.close();owner.close();assert owner.cleanup_confirmed


def test_short_reads_and_writes_preserve_every_byte(host,arena,monkeypatch):
    owner=reserve(host)
    original_write,original_read=os.pwrite,os.pread
    monkeypatch.setattr(os,'pwrite',lambda fd,body,offset:original_write(fd,body[:2],offset))
    complete(owner)
    monkeypatch.setattr(os,'pread',lambda fd,count,offset:original_read(fd,min(count,2),offset))
    with owner.stage_context() as context:apply(context,arena,copy(owner,arena))
    owner.close();assert owner.cleanup_confirmed


def test_permission_only_arena_stage_adds_no_new_fsync_barriers(host,arena,monkeypatch):
    owner=reserve(host);complete(owner);context=owner.stage_context();command=copy(owner,arena)
    original,calls=os.fsync,[]
    def sync(fd):calls.append(fd);return original(fd)
    with monkeypatch.context() as patch:
        patch.setattr(os,'fsync',sync)
        apply(context,arena,command)
    assert not calls
    context.close();owner.close();assert owner.cleanup_confirmed


def test_reserve_capacity_cleans_exact_case_directory(host,monkeypatch):
    monkeypatch.setattr(disk,'_allocate',lambda *a:(_ for _ in ()).throw(OSError(errno.ENOSPC,'synthetic checker allocation')))
    with pytest.raises(disk.DiskReservationCapacity):reserve(host)
    assert not (host[1]/'checker'/'checker-cases'/'001').exists()


def test_sealing_refuses_live_writer_and_never_reopens_a_writable_alias(host):
    owner=reserve(host)
    path=owner._path('input')
    writer=owner._reservation.writer(path)
    with pytest.raises(disk.DiskReservationBusy):owner._reservation.seal(path)
    writer.close();owner._reservation.seal(path)
    with pytest.raises(disk.DiskReservationError,match='empty private'):owner._reservation.writer(path)
    owner.close();assert owner.cleanup_confirmed


def test_host_content_change_after_sealing_is_not_adopted_as_a_new_snapshot(host):
    owner=reserve(host);complete(owner)
    path=owner.case_dir/'actual.txt';body=path.read_bytes()
    path.chmod(0o600)
    with path.open('r+b') as changed:changed.write(b'x'*len(body))
    path.chmod(0o400)
    try:
        with pytest.raises(staging.CheckerStagingIntegrity):owner.stage_context()
        assert owner._unsafe and not owner._reservation.active_leases
        with pytest.raises(staging.CheckerStagingCleanup):owner.close()
    finally:_test_recover(owner)


def test_case_parent_must_remain700_even_for_explicit_policy(host):
    root,job=host
    cases=job/'checker'/'checker-cases';cases.mkdir(mode=0o755);cases.chmod(0o755)
    case=cases/'001';case.mkdir(mode=0o755);case.chmod(0o755)
    with pytest.raises(disk.DiskReservationError,match='not private'):
        disk.DiskReservationSet.reserve_checker_case(root/'.taskfs',job,OWNER,
            {name:100 for name in staging.NAMES},workspace_root=root,order=1)
    assert not list(case.iterdir())


@pytest.mark.parametrize('mode',[0o750,0o777])
def test_unqualified_checker_ancestor_mode_is_not_a_general_exception(host,mode):
    (host[1]/'checker').chmod(mode)
    with pytest.raises(staging.CheckerStagingIntegrity) as caught:reserve(host)
    assert not (host[1]/'checker'/'checker-cases').exists()
    assert caught.value.staging_owner._setup_fds.closed


def test_unknown_arena_close_never_retries_recycled_fd_or_releases_owner(host,arena,monkeypatch):
    owner=reserve(host);complete(owner);context=owner.stage_context();command=copy(owner,arena)
    original_open,original_close=staging._FDs.open,os.close
    target,calls=[],[]
    def opened(fds,path,*args,**kwargs):
        fd=original_open(fds,path,*args,**kwargs)
        if path=='expected.txt':target.append(fd)
        return fd
    def close(fd):
        if target and fd==target[0]:
            calls.append(fd);original_close(fd)
            raise OSError(errno.EIO,'synthetic arena descriptor close ambiguity')
        original_close(fd)
    with monkeypatch.context() as patch:
        patch.setattr(staging._FDs,'open',opened);patch.setattr(os,'close',close)
        with pytest.raises(staging.CheckerStagingIntegrity):apply(context,arena,command)
    assert calls==target and context._arena_fds.unknown==target
    foreign=os.memfd_create('checker-close-fd-reuse',os.MFD_CLOEXEC)
    if foreign!=target[0]:os.dup2(foreign,target[0],inheritable=False);original_close(foreign);foreign=target[0]
    try:
        with pytest.raises(staging.CheckerStagingCleanup):context.close()
        with pytest.raises(staging.CheckerStagingCleanup):owner.close()
        assert os.fstat(foreign) and calls==target and not owner.cleanup_confirmed
        _test_recover(owner,context)
        assert os.fstat(foreign)
    finally:original_close(foreign)


def test_source_close_ambiguity_keeps_snapshot_token_and_physical_reservation(host,arena,monkeypatch):
    owner=reserve(host);complete(owner);context=owner.stage_context();command=copy(owner,arena)
    target=context._leases['actual'].snapshot._fd
    original,calls=os.close,[]
    def close(fd):
        if fd==target:
            calls.append(fd);original(fd)
            raise OSError(errno.EIO,'synthetic checker source snapshot close')
        original(fd)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(os,'close',close)
            with pytest.raises(staging.CheckerStagingIntegrity):apply(context,arena,command)
        assert calls==[target] and context._leases['actual'].quarantined
        with pytest.raises(staging.CheckerStagingCleanup):context.close()
        assert calls==[target] and owner._reservation.active_leases
        assert (owner.case_dir/'actual.txt').stat().st_blocks*512>=1024**2
        with pytest.raises(staging.CheckerStagingCleanup):owner.close()
    finally:_test_recover(owner,context)


def test_file_path_swap_during_verification_is_detected_before_permission_change(host,arena,monkeypatch):
    owner=reserve(host);complete(owner);context=owner.stage_context();command=copy(owner,arena)
    case=arena/'checker-cases'/'001';original=os.pread;changed=[]
    def read(fd,count,offset):
        body=original(fd,count,offset)
        if not changed and os.fstat(fd).st_dev==arena.stat().st_dev:
            changed.append(True)
            (case/'actual.txt').rename(arena/'original-actual')
            (case/'actual.txt').write_bytes(b'foreign')
            (case/'actual.txt').chmod(0o400)
        return body
    monkeypatch.setattr(os,'pread',read)
    try:
        with pytest.raises(staging.CheckerStagingIntegrity):apply(context,arena,command)
        assert stat.S_IMODE(case.stat().st_mode)==0o700
        assert (case/'actual.txt').read_bytes()==b'foreign'
        with pytest.raises(staging.CheckerStagingCleanup):context.close()
    finally:_test_recover(owner,context)


def test_fifo_copy_is_rejected_without_blocking(host,arena):
    owner=reserve(host);complete(owner);context=owner.stage_context();command=copy(owner,arena)
    actual=arena/'checker-cases'/'001'/'actual.txt';actual.unlink();os.mkfifo(actual,0o400)
    try:
        with pytest.raises(staging.CheckerStagingIntegrity):apply(context,arena,command)
        with pytest.raises(staging.CheckerStagingCleanup):context.close()
    finally:_test_recover(owner,context)


def test_repeated_parallel_case_reservations_and_staging_do_not_leak_fds(host):
    before=len(os.listdir('/proc/self/fd'))
    def run(index):
        owner=reserve(host,index+1);complete(owner)
        with tempfile.TemporaryDirectory(prefix='parallel-checker-arena-',dir='/dev/shm') as temporary:
            arena=Path(temporary)
            with owner.stage_context() as context:apply(context,arena,copy(owner,arena))
        owner.close();assert owner.cleanup_confirmed
    with ThreadPoolExecutor(max_workers=3) as pool:list(pool.map(run,range(12)))
    assert not list((host[1]/'checker'/'checker-cases').iterdir())
    assert len(os.listdir('/proc/self/fd'))==before


def test_three_writes_publish_only_after_single_final_data_and_mode_sync(host,monkeypatch):
    owner=reserve(host);original,events=os.fsync,[]
    def sync(fd):
        info=os.fstat(fd)
        name=next(name for name in staging.NAMES if owner._reservation._entries[owner._path(name)].descriptor==fd)
        entry=owner._reservation._entries[owner._path(name)]
        assert stat.S_IMODE(info.st_mode)==0o400 and not entry.leases
        assert name not in owner._written and name not in owner._sealed_signatures
        with pytest.raises(staging.CheckerStagingIntegrity,match='All three'):owner.stage_context()
        events.append(name);return original(fd)
    with monkeypatch.context()as patch:
        patch.setattr(os,'fsync',sync);complete(owner)
    assert events==['input','expected','actual'] and set(owner._written)==set(staging.NAMES)
    assert all(stat.S_IMODE(path.stat().st_mode)==0o400 for path in owner.case_dir.iterdir())
    owner.close();assert owner.cleanup_confirmed


@pytest.mark.parametrize('fault',['eio','enospc','cancel','interrupted'])
def test_final_combined_sync_failure_never_publishes_or_admits_checker(host,monkeypatch,fault):
    class SimulatedPowerLoss(BaseException):pass
    owner=reserve(host)
    errors={'eio':OSError(errno.EIO,'synthetic data/mode sync error'),
            'enospc':OSError(errno.ENOSPC,'synthetic final sync capacity error'),
            'cancel':CancelledError('synthetic cancellation before publication'),
            'interrupted':SimulatedPowerLoss('fault injection, not an actual crash')}
    def sync(fd):
        assert stat.S_IMODE(os.fstat(fd).st_mode)==0o400
        assert 'input'not in owner._written
        raise errors[fault]
    try:
        with monkeypatch.context()as patch:
            patch.setattr(os,'fsync',sync)
            with pytest.raises(disk.DiskReservationCleanup):owner.write_text('input','known input')
        assert owner._failed and owner._reservation._uncertain and not owner._written
        assert not owner._reservation.active_leases
        with pytest.raises(staging.CheckerStagingIntegrity):owner.stage_context()
        with pytest.raises(staging.CheckerStagingCleanup):owner.close()
        assert (owner.case_dir/'input.txt').read_bytes()==b'known input' and not owner.cleanup_confirmed
    finally:_test_recover(owner)


def test_unknown_writer_close_keeps_token_and_skips_final_sync(host,monkeypatch):
    owner=reserve(host);original_close=disk.DiskWriterLease.close;original_os_close=os.close
    failed,syncs=[],[]
    def close(lease):
        if not failed:
            failed.append(lease.fileno());original_os_close(lease.fileno())
            lease._uncertain=lease._owner._uncertain=True
            raise disk.DiskReservationCleanup('synthetic writer close ambiguity')
        return original_close(lease)
    try:
        with monkeypatch.context()as patch:
            patch.setattr(disk.DiskWriterLease,'close',close)
            patch.setattr(os,'fsync',lambda fd:syncs.append(fd))
            with pytest.raises(disk.DiskReservationCleanup):owner.write_text('input','known bytes')
        assert not syncs and failed and not owner._written and owner._reservation.active_leases
        foreign=os.memfd_create('sealed-writer-reuse',os.MFD_CLOEXEC)
        if foreign!=failed[0]:os.dup2(foreign,failed[0],inheritable=False);original_os_close(foreign);foreign=failed[0]
        try:
            with pytest.raises(staging.CheckerStagingIntegrity):owner.stage_context()
            with pytest.raises(staging.CheckerStagingCleanup):owner.close()
            assert os.fstat(foreign) and not owner.cleanup_confirmed
            _test_recover(owner)
            assert os.fstat(foreign)
        finally:original_os_close(foreign)
    except BaseException:
        if not owner._unsafe:_test_recover(owner)
        raise


def test_inode_swap_after_alias_close_is_not_sealed_or_published(host,monkeypatch):
    owner=reserve(host);original=disk.DiskWriterLease.close;changed=[]
    path=owner.case_dir/'input.txt';moved=owner.case_dir/'unconfirmed-original'
    def close(lease):
        value=original(lease)
        if not changed:
            changed.append(1);path.rename(moved);path.write_bytes(b'foreign input');path.chmod(0o600)
        return value
    try:
        with monkeypatch.context()as patch:
            patch.setattr(disk.DiskWriterLease,'close',close)
            with pytest.raises(disk.DiskReservationError):owner.write_text('input','known input')
        assert not owner._written and path.read_bytes()==b'foreign input'
        assert stat.S_IMODE(path.stat().st_mode)==0o600 and moved.read_bytes()==b'known input'
        with pytest.raises(staging.CheckerStagingIntegrity):owner.stage_context()
        with pytest.raises(staging.CheckerStagingCleanup):owner.close()
        assert path.read_bytes()==b'foreign input' and moved.exists()
    finally:_test_recover(owner)
