"""Explicit private checker files and post-stage permissions; not executed yet.

The final host inodes are physically reserved separately from participant
captures. Canonical stage_tree makes DIFFERENT copies inside the existing
finite arena. This module changes neither its argv/content nor resource limits.
"""
from concurrent.futures import CancelledError
from contextlib import ExitStack
from dataclasses import dataclass
import errno
import os
from pathlib import Path, PurePosixPath
import stat
from threading import RLock

from .disk_spool import (CheckerCasePolicy, DiskReservationSet, DiskReservationBusy,
                         DiskReservationCapacity, DiskReservationUnsupported)
from .output_files import CHUNK_BYTES, FileSnapshot, SnapshotBusy
from .owned_capture import CaptureOwner


NAMES = ('input','actual','expected')
LIMIT = 128 * 1024**2


class CheckerStagingError(RuntimeError):
    pass


class CheckerStagingIntegrity(CheckerStagingError):
    """The future invocation must quarantine, never use legacy after this."""


class CheckerStagingCleanup(CheckerStagingError):
    pass


class CheckerStagingBusy(CheckerStagingError):
    pass


def _need(value,reason):
    if not value:
        raise CheckerStagingIntegrity(reason)


def _cancel(cancelled):
    if cancelled is not None and cancelled():
        raise CancelledError('Checker file preparation was cancelled')


def _inode(info):
    return info.st_dev,info.st_ino


def _signature(info):
    return (_inode(info),info.st_uid,info.st_nlink,stat.S_IMODE(info.st_mode),
            info.st_size,info.st_mtime_ns,info.st_ctime_ns)


def _directory(info,private=False):
    _need(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
          and stat.S_IMODE(info.st_mode) in ((0o700,) if private else (0o700,0o755)),
          'Checker directory owner, type or permissions changed')


class _FDs:
    """Track from open through one confirmed close, including partial failures."""
    def __init__(self):
        self.pending,self.unknown = [],[]
        self.closed = False

    def open(self,path,flags,*,dir_fd=None):
        _need(not self.closed and not self.unknown,'Checker descriptor owner is unusable')
        descriptor = os.open(path,flags|os.O_NOFOLLOW|os.O_CLOEXEC,dir_fd=dir_fd)
        self.pending.append(descriptor)
        return descriptor

    def close(self):
        if self.unknown:
            error=CheckerStagingCleanup('Checker descriptor close needs quarantine recovery')
            error.fd_owner=self
            raise error
        if self.closed:
            return
        while self.pending:
            descriptor=self.pending.pop()  # Never retry a possibly recycled FD.
            try: os.close(descriptor)
            except BaseException: self.unknown.append(descriptor)
        if self.unknown:
            error=CheckerStagingCleanup('Checker descriptor close is unconfirmed')
            error.fd_owner=self
            raise error
        self.closed=True

    def __enter__(self): return self
    def __exit__(self,*_): self.close()


@dataclass(frozen=True)
class CheckerStageMetadata:
    order: int
    source_root: Path
    arguments: tuple[str,str,str]
    relative_files: tuple[PurePosixPath,PurePosixPath,PurePosixPath]


class CheckerCaseStaging:
    @classmethod
    def reserve(cls,work_root,job_dir,owner,order,maxima,*,cancelled=None):
        policy=CheckerCasePolicy(order)
        if (not isinstance(owner,CaptureOwner) or not isinstance(maxima,dict)
                or set(maxima)!=set(NAMES) or any(type(n) is not int or not 0<=n<=LIMIT for n in maxima.values())):
            raise ValueError('Checker reservation requires a bounded owner and exact three byte caps')
        value=cls.__new__(cls)
        value.work_root,value.job_dir=Path(work_root),Path(job_dir)
        value.owner,value.policy,value.cancelled=owner,policy,cancelled
        value.maxima=dict(maxima)
        value._lock,value._contexts=RLock(),set()
        value._reservation,value._case_identity=None,None
        value._created=value._unsafe=value._closed=value._failed=False
        value._written,value._sealed_signatures={},{}
        value._setup_fds=_FDs()
        try:
            value._prepare_directories()
            value._reservation=DiskReservationSet.reserve_checker_case(
                value.work_root/'.taskfs',value.job_dir,owner,maxima,workspace_root=value.work_root,
                order=order,cancelled=cancelled)
            return value
        except (CancelledError,DiskReservationCapacity,DiskReservationUnsupported):
            value.close()
            raise
        except OSError as error:
            if error.errno in (errno.ENOSPC,errno.EDQUOT):
                value.close()
                raise DiskReservationCapacity('Checker pre-actor disk capacity is unavailable') from error
            value._fail('Checker reservation setup is unconfirmed',error)
        except Exception as error:
            value._fail('Checker reservation setup is unconfirmed',error)

    @property
    def case_dir(self):
        return self.job_dir/'checker'/'checker-cases'/self.policy.case_name

    @property
    def metadata(self):
        root=self.job_dir/'checker'
        paths=tuple(PurePosixPath('checker-cases')/self.policy.case_name/(name+'.txt') for name in NAMES)
        return CheckerStageMetadata(self.policy.order,root,tuple(str(root/path) for path in paths),paths)

    @property
    def cleanup_confirmed(self):
        return self._closed and not self._unsafe

    def _fail(self,reason,cause=None):
        self._unsafe=True
        error=CheckerStagingIntegrity(reason)
        error.staging_owner=self
        if cause is None: raise error
        raise error from cause

    def _live(self):
        _need(not self._closed and not self._unsafe and not self._failed,'Checker file owner is not usable')

    def _prepare_directories(self):
        _need(self.job_dir.is_absolute() and self.job_dir.resolve(strict=True)==self.job_dir
              and self.job_dir.parent==self.work_root,'Checker workspace anchor is invalid')
        with self._setup_fds as fds:
            job=fds.open(self.job_dir,os.O_RDONLY|os.O_DIRECTORY)
            info=os.fstat(job)
            _need(stat.S_ISDIR(info.st_mode) and info.st_uid==os.geteuid() and not info.st_mode&0o022,
                  'Checker job workspace is not trusted')
            checker=fds.open('checker',os.O_RDONLY|os.O_DIRECTORY,dir_fd=job)
            _directory(os.fstat(checker))
            try: os.mkdir('checker-cases',mode=0o755,dir_fd=checker)
            except FileExistsError: pass
            cases=fds.open('checker-cases',os.O_RDONLY|os.O_DIRECTORY,dir_fd=checker)
            _directory(os.fstat(cases))
            os.mkdir(self.policy.case_name,mode=0o700,dir_fd=cases)
            self._created=True
            self._case_identity=_inode(os.stat(self.policy.case_name,dir_fd=cases,follow_symlinks=False))
            final=fds.open(self.policy.case_name,os.O_RDONLY|os.O_DIRECTORY,dir_fd=cases)
            _directory(os.fstat(final),True)
            _need(_inode(os.fstat(final))==self._case_identity,'Checker case directory changed during creation')
            os.fsync(cases)

    def _path(self,name):
        if name not in NAMES: raise ValueError('Unknown checker file role')
        return self.policy.paths[name]

    def reservation_ready(self, *, require_empty=False):
        """Before participant launch: three actual inodes/aliases, no content claim."""
        with self._lock:
            self._live()
            if require_empty:
                _need(not self._written and not self._contexts, 'Checker staging was consumed')
                return self._reservation.actor_ready(require_empty=True)
            return self._reservation.actor_ready()

    def _write(self,name,blocks,total):
        with self._lock:
            self._live()
            if self._contexts or name in self._written: raise CheckerStagingBusy('Checker file is already sealed or staged')
            relative=self._path(name)
            if not 0<=total<=self.maxima[name]: raise ValueError('Checker content exceeds its pre-reserved byte cap')
            try:
                result=self._reservation.write_sealed(relative,blocks,total,cancelled=self.cancelled)
                sealed=(self.job_dir/relative).lstat()
                _need(stat.S_IMODE(sealed.st_mode)==0o400 and sealed.st_size==total,
                      'Checker host seal metadata changed')
                self._written[name]=result
                self._sealed_signatures[name]=_signature(sealed)
                return result
            except BaseException:
                self._failed=True  # No reuse of a partial or otherwise failed write.
                raise

    def write_snapshot(self,name,source):
        if not isinstance(source,FileSnapshot): raise TypeError('A caller-owned snapshot is required')
        def blocks():
            position=0
            while position<source.size_bytes:
                body=source.read_at(position,min(CHUNK_BYTES,source.size_bytes-position),cancelled=self.cancelled)
                position+=len(body);yield body
        try:
            with source.operation():
                return self._write(name,blocks(),source.size_bytes)
        except BaseException:
            self._failed=True
            raise

    def write_text(self,name,text):
        self._path(name)
        if not isinstance(text,str): raise TypeError('Already decoded checker text is required')
        def blocks():
            for start in range(0,len(text),CHUNK_BYTES//4):
                _cancel(self.cancelled)
                yield text[start:start+CHUNK_BYTES//4].encode('utf-8',errors='surrogateescape')
        total=0
        for body in blocks():
            total+=len(body)
            if total>self.maxima[name]: raise ValueError('Checker text exceeds its pre-reserved byte cap')
        return self._write(name,blocks(),total)

    def stage_context(self):
        with self._lock:
            self._live()
            if self._contexts: raise CheckerStagingBusy('A checker invocation already owns these files')
            _need(set(self._written)==set(NAMES),'All three checker files must be completed and sealed')
            try:self._reservation.actor_ready()
            except DiskReservationBusy as error:
                raise CheckerStagingBusy('Checker source preparation alias is still active') from error
            except Exception as error:
                self._fail('Checker source reservation identity changed',error)
            context=CheckerStageContext(self)
            self._contexts.add(context)
        try:
            context._open_sources()
            return context
        except Exception as error:
            try: context.close()
            finally: self._fail('Checker source snapshot setup is unconfirmed',error)

    def close(self):
        with self._lock:
            if self._closed: return
            if self._unsafe:
                error=CheckerStagingCleanup('Checker owner needs quarantine recovery')
                error.staging_owner=self
                raise error
            if self._contexts: raise CheckerStagingBusy('Checker invocation context is still active')
            try:
                if self._created:
                    info=self.case_dir.lstat();_directory(info,True)
                    _need(_inode(info)==self._case_identity,'Checker case cleanup identity changed')
                    expected={name+'.txt' for name in NAMES} if self._reservation is not None else set()
                    _need(set(os.listdir(self.case_dir))==expected,'Unknown checker case entry; preserve it')
                if self._reservation is not None: self._reservation.close()
                if self._created: self.case_dir.rmdir()
                self._setup_fds.close()
                self._closed=True
            except Exception as error:
                self._unsafe=True
                failure=CheckerStagingCleanup('Checker case cleanup is unconfirmed')
                failure.staging_owner=self
                raise failure from error

    def __enter__(self): return self
    def __exit__(self,*_): self.close()


class CheckerStageContext:
    def __init__(self,owner):
        self.owner,self.metadata=owner,owner.metadata
        self._lock,self._leases=RLock(),{}
        self._active=self._closed=self._closing=self._unsafe=self._applied=False
        self._arena_fds=None

    def _open_sources(self):
        for name in NAMES:
            lease=self.owner._reservation.snapshot_lease(self.owner._path(name))
            self._leases[name]=lease
            _need(lease.snapshot.size_bytes==self.owner._written[name].size_bytes,
                  'Sealed checker source size changed')
            _need(_signature(os.fstat(lease._descriptor))==self.owner._sealed_signatures[name],
                  'Checker host source changed after private read-only sealing')

    def _close_sources(self):
        errors=[]
        for name,lease in tuple(self._leases.items()):
            try: lease.close()
            except BaseException as error: errors.append(error)
            else: del self._leases[name]
        if errors:
            if all(isinstance(error,SnapshotBusy) for error in errors):
                raise CheckerStagingBusy('Checker snapshot operation is still active')
            self._unsafe=self.owner._unsafe=True
            failure=CheckerStagingCleanup('Checker source descriptor close is unconfirmed')
            failure.staging_context=self
            raise failure from errors[0]

    def apply_after_stage(self,arena_work,*,source_root,command,arena_device):
        """Only after canonical stage_tree, only before this checker actor.

        All new arena AND host snapshot aliases close before successful return.
        The context token still blocks host-file cleanup until invocation exit.
        """
        with self._lock:
            if self._closed or self._closing or self._unsafe or self._active or self._applied:
                raise CheckerStagingBusy('Checker staging context is not available')
            self._active=True
        try:
            self.owner._live()
            self.owner._reservation.assert_reserved()
            _need(Path(source_root)==self.metadata.source_root,'Checker source-root binding changed')
            _need(isinstance(command,list) and len(command)>=4 and tuple(command[-3:])==self.metadata.arguments,
                  'Checker argv must retain its exact input, actual, expected paths')
            prefix=str(self.metadata.source_root/'checker-cases')+'/'
            _need(not any(isinstance(arg,str) and arg.startswith(prefix) for arg in command[:-3]),
                  'Checker argv contains another selected-case path')
            arena=Path(arena_work)
            _need(arena.is_absolute() and arena.resolve(strict=True)==arena,'Checker arena root is not canonical')
            self._arena_fds=_FDs()
            with ExitStack() as operations:
                for lease in self._leases.values(): operations.enter_context(lease.snapshot.operation())
                with self._arena_fds as fds:
                    root=fds.open(arena,os.O_RDONLY|os.O_DIRECTORY);_directory(os.fstat(root))
                    _need(type(arena_device) is int and os.fstat(root).st_dev==arena_device
                          and arena_device!=self.owner._case_identity[0],
                          'Checker copies must belong to the separately verified finite arena')
                    cases=fds.open('checker-cases',os.O_RDONLY|os.O_DIRECTORY,dir_fd=root);_directory(os.fstat(cases))
                    case=fds.open(self.owner.policy.case_name,os.O_RDONLY|os.O_DIRECTORY,dir_fd=cases)
                    _directory(os.fstat(case),True)
                    _need(os.fstat(cases).st_dev==os.fstat(case).st_dev==arena_device,
                          'Checker arena directory crosses a filesystem')
                    _need(set(os.listdir(cases))=={self.owner.policy.case_name},'Another checker case was staged')
                    _need(set(os.listdir(case))=={name+'.txt' for name in NAMES},'Unexpected checker arena case entry')
                    files=[]
                    for name in NAMES:
                        fd=fds.open(name+'.txt',os.O_RDONLY|os.O_NONBLOCK,dir_fd=case)
                        info=os.fstat(fd)
                        _need(stat.S_ISREG(info.st_mode) and info.st_uid==os.geteuid() and info.st_nlink==1
                              and stat.S_IMODE(info.st_mode)==0o400 and info.st_dev==arena_device
                              and info.st_size==self.owner._written[name].size_bytes,
                              'Checker arena copy identity, permissions or size changed')
                        before=_signature(info);source=self._leases[name].snapshot
                        position=0
                        while position<source.size_bytes:
                            _cancel(self.owner.cancelled)
                            expected=source.read_at(position,min(CHUNK_BYTES,source.size_bytes-position),cancelled=self.owner.cancelled)
                            offset=0
                            while offset<len(expected):
                                _cancel(self.owner.cancelled)
                                actual=os.pread(fd,len(expected)-offset,position+offset)
                                _need(actual and actual==expected[offset:offset+len(actual)],'Checker arena bytes differ from the sealed source')
                                offset+=len(actual)
                            position+=len(expected)
                        _need(_signature(os.fstat(fd))==before,'Checker arena copy changed while verified')
                        files.append((fd,before))
                    _cancel(self.owner.cancelled)
                    self.owner._reservation.assert_reserved()
                    def verify_paths():
                        _need(_inode(arena.lstat())==_inode(os.fstat(root)), 'Checker arena root path changed')
                        _need(_inode(os.stat('checker-cases',dir_fd=root,follow_symlinks=False))==_inode(os.fstat(cases))
                              and _inode(os.stat(self.owner.policy.case_name,dir_fd=cases,follow_symlinks=False))==_inode(os.fstat(case)),
                              'Checker arena directory path changed')
                        for name,(fd,_) in zip(NAMES,files):
                            listed=os.stat(name+'.txt',dir_fd=case,follow_symlinks=False)
                            _need(stat.S_ISREG(listed.st_mode) and _inode(listed)==_inode(os.fstat(fd)),
                                  'Checker arena file path changed')
                    verify_paths()
                    # Nothing has been made readable until all three copies
                    # have passed bounded byte-exact verification.
                    for fd,before in files:
                        os.fchmod(fd,0o444)
                        final=os.fstat(fd)
                        _need(_inode(final)==before[0] and stat.S_IMODE(final.st_mode)==0o444
                              and final.st_size==before[4] and final.st_mtime_ns==before[5],
                              'Checker arena read-only sealing changed content')
                    # No new permission-only fsync barriers: canonical
                    # post-invocation TaskFS sync/cache flush stays unchanged.
                    for fd in (case,cases,root): os.fchmod(fd,0o755)
                    verify_paths()
            self._close_sources()
            _cancel(self.owner.cancelled)
            self._applied=True
            return self.metadata
        except CancelledError:
            self._closing=True
            self._close_sources()
            raise
        except Exception as error:
            self._unsafe=self.owner._unsafe=True
            failure=CheckerStagingIntegrity('Checker post-stage verification is unconfirmed; quarantine required')
            failure.staging_context=self
            failure.staging_owner=self.owner
            raise failure from error
        finally:
            with self._lock: self._active=False

    def close(self):
        with self._lock:
            if self._closed: return
            if self._active: raise CheckerStagingBusy('Checker staging operation is active')
            if self._unsafe:
                # Still attempt known host close once. An already-uncertain
                # SnapshotLease refuses retry itself and retains its token.
                if self._leases: self._close_sources()
                failure=CheckerStagingCleanup('Checker staging context requires quarantine recovery')
                failure.staging_context=self
                raise failure
            self._closing=True
            self._close_sources()
            with self.owner._lock:
                _need(self in self.owner._contexts,'Checker context token changed')
                self.owner._contexts.remove(self)
            self._closed=True

    def __enter__(self): return self
    def __exit__(self,*_): self.close()
