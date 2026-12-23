"""Opt-in, per-case native output ownership; no resource policy reductions.

The owner never executes an actor or obtains CPU/arena leases. The only
pooled items are empty, verified reservations local to one submission.
"""
from concurrent.futures import CancelledError
from contextlib import ExitStack
import errno
import io
import os
from pathlib import Path
import stat
from uuid import uuid4
from threading import Lock

from .case_file_text import snapshot_snippet
from . import performance, standard_tokens
from .output_files import FileSnapshot
from .checker_file_staging import CheckerCaseStaging
from .disk_spool import (DiskReservationSet, DiskReservationCapacity,
                         DiskReservationUnsupported, DiskReservationError)
from .file_failure_text import scan_failure_files
from .memory_pool import WorkerUnhealthyError, quarantine
from .output_files import CHUNK_BYTES, ExpectedOrigin, outputs_match_files
from .owned_capture import CaptureOwner, PrivateSpool, STREAM_LIMIT_BYTES
from .taskfs import TaskFSCapacityError


KINDS = frozenset({'participant', 'mock_judging', 'participant_preview',
                   'verification_trial', 'operator_test', 'editor_verification'})


def eligible(executor, job, checker, enabled, *, job_dir=None):
    if enabled is not True:return False
    checker_ok=(checker is None or (job_dir is not None
        and getattr(executor,'checker_sandbox_mode',None)=='isolate'
        and getattr(checker,'cwd',None)==Path(job_dir)/'checker'))
    return (enabled is True and checker_ok and executor.sandbox_mode == 'isolate'
            and getattr(executor,'cpu_pool',None) is not None
            and job.get('submission', {}).get('submission_kind') in KINDS
            and job.get('task_type', 'judge') == 'judge' and job.get('protocol') is None
            and not job.get('reference_output') and getattr(executor, '_compiler_plan', None) is None
            and getattr(executor, 'text_capture_limit_bytes', None) is None
            and not getattr(executor, 'text_capture_tail', False)
            and 0 < executor.output_limit_bytes <= STREAM_LIMIT_BYTES)


class _Unsupported(Exception):
    pass


def _encoded_chunks(text, cancelled):
    # A scalar needs <=4 UTF-8 bytes; surrogateescape retains original invalid
    # bytes. Lone non-surrogateescape surrogates are a pre-actor fallback.
    for start in range(0, len(text), CHUNK_BYTES // 4):
        if cancelled is not None and cancelled():
            raise CancelledError('Native file preparation was cancelled')
        try:
            yield text[start:start+CHUNK_BYTES//4].encode('utf-8', errors='surrogateescape')
        except UnicodeEncodeError as error:
            raise _Unsupported('Expected text cannot use a bounded UTF-8 file') from error


class TrackedCloseFile(io.IOBase):
    """An explicit once-only close attempt, including ambiguous OS closes."""
    def __init__(self, stream):
        self._stream = stream
        self.attempted = self.confirmed = False

    @property
    def closed(self):
        return self.confirmed

    def close(self):
        if self.confirmed:
            return
        if self.attempted:
            raise WorkerUnhealthyError('Native stream close requires quarantine recovery')
        self.attempted = True
        self._stream.close()
        if not self._stream.closed:
            raise WorkerUnhealthyError('Native stream close is unconfirmed')
        self.confirmed = True

    def fileno(self): return self._stream.fileno()
    def flush(self): return self._stream.flush()
    def read(self, *args): return self._stream.read(*args)
    def write(self, *args): return self._stream.write(*args)
    def seek(self, *args): return self._stream.seek(*args)
    def tell(self): return self._stream.tell()
    def readable(self): return self._stream.readable()
    def writable(self): return self._stream.writable()
    def seekable(self): return self._stream.seekable()
    def __del__(self):
        pass  # No guessed retry from IOBase destruction after an unknown close.


class _CheckerResource:
    """Observe the existing resource context, never acquire another lease."""
    def __init__(self,invocation,context,name):
        self.invocation,self.context,self.name=invocation,context,name
    def __enter__(self):
        value=self.context.__enter__()
        self.invocation.acquired.add(self.name)
        return value
    def __exit__(self,*failure):
        try:result=self.context.__exit__(*failure)
        except BaseException:
            self.invocation.cleanup_unknown=True
            raise
        self.invocation.released.add(self.name)
        return result


class CheckerInvocation:
    """Explicit checker-only bridge; never enable participant capture here."""
    def __init__(self,parent,context):
        self.parent,self.context=parent,context
        self.acquired,self.released=set(),set()
        self.cleanup_unknown=False
    @property
    def metadata(self):return self.context.metadata
    def resource(self,context,name):return _CheckerResource(self,context,name)
    def track(self,stream):return self.parent.track(stream)
    def apply(self,arena,source_root,command):
        try:
            self.context.apply_after_stage(arena.work,source_root=source_root,command=command,
                                          arena_device=arena.work.stat().st_dev)
            self.context.owner.reservation_ready()
        except CancelledError:raise
        except Exception as error:self.parent.unhealthy('native_checker_staging_unconfirmed',error)
    def assert_ready(self):
        try:self.context.owner.reservation_ready()
        except Exception as error:self.parent.unhealthy('native_checker_staging_unconfirmed',error)
    def finish_invocation(self,**kwargs):
        self.parent.finish_invocation(ready=False,**kwargs)
    def known_cleanup(self):
        return (not self.cleanup_unknown and self.acquired<=self.released
                and not self.parent._unsafe and not self.context._unsafe
                and all(stream.closed for stream in self.parent.streams))


class BlankReservations:
    """Job-local, never recycle an inode that held case data.

    Fallback paths consume their own slot. Slot paths are disjoint from
    testcase numbers so case cleanup cannot remove another worker's files.
    """
    def __init__(self, cases):
        self.lock = Lock()
        self.last = max((int(t.get('display_order', 0)) for t in cases), default=0)
        self.free = []

    def acquire(self):
        with self.lock:
            if self.free:
                return self.free.pop(), None
            if self.last >= 2147483647:
                return None, None
            self.last += 1
            return None, self.last

    def recycle(self, blank):
        with self.lock:
            self.free.append(blank)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        # All worker threads have joined. Attempt every close on failure.
        with ExitStack() as stack:
            while self.free:
                stack.callback(self.free.pop().close)


class NativeCaseFiles:
    """Own every new resource until the case's memory stage exits.

    The existing job WorkspaceRegistry lease must enclose this owner. Unknown
    cleanup keeps the owner on the exception for quarantine/workspace recovery.
    """
    def __init__(self, work_root, job_dir, job_id, order, *, cancelled=None,checker=None):
        self.work_root, self.job_dir = Path(work_root), Path(job_dir)
        self.owner = CaptureOwner(str(job_id), 'case-' + str(order) + '-' + uuid4().hex)
        self.cancelled = cancelled
        self.directory = self.identity = None
        self.spool = self.reservation = self.capture = None
        self.streams = []
        self._unsafe = self._closed = False
        self.expected_relative = None
        self.order,self.checker=order,checker
        self.tokens = self.deferred_text = self.blanks = None
        self.can_compare = self.matched = False
        self.checker_files=self.checker_context=self.checker_invocation=None

    def unhealthy(self, reason, cause=None):
        self._unsafe = True
        quarantine(reason)
        error = WorkerUnhealthyError(reason)
        error.native_case_owner = self
        if cause is None:
            raise error
        raise error from cause

    def prepare(self, expected_text, *, normalized_input=None):
        try:
            size = 0
            for block in _encoded_chunks(expected_text, self.cancelled):
                size += len(block)
                if size > STREAM_LIMIT_BYTES:
                    raise _Unsupported('Expected file exceeds the unchanged byte cap')
            input_size=0
            if self.checker is not None:
                if not isinstance(normalized_input,str):raise _Unsupported('Checker input requires decoded text')
                for block in _encoded_chunks(normalized_input,self.cancelled):
                    input_size+=len(block)
                    if input_size>STREAM_LIMIT_BYTES:raise _Unsupported('Checker input exceeds the unchanged byte cap')
            slot = self.order
            if self.blanks is not None and self.tokens and input_size <= standard_tokens.MAX_BYTES:
                blank, number = self.blanks.acquire()
                if blank is not None:
                    self._transfer_from(blank)
                    self.deferred_text = normalized_input, expected_text
                    self.reservation.actor_ready(require_empty=True)
                    self.checker_files.reservation_ready(require_empty=True)
                    return True
                if number is not None:
                    slot = number
                    input_size = size = standard_tokens.MAX_BYTES
                else:
                    self.blanks = None
            else:
                self.blanks = None
            base = self.job_dir/'.case-file-io'
            base.mkdir(mode=0o700, exist_ok=True)
            info = base.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o700 or base.resolve(strict=True) != base):
                self.unhealthy('native_file_io_private_parent_changed')
            self.directory = base/('case-' + uuid4().hex)
            self.directory.mkdir(mode=0o700)
            info = self.directory.lstat()
            self.identity = info.st_dev, info.st_ino
            self.spool = PrivateSpool(self.directory, self.owner)
            relative = self.spool.directory.relative_to(self.job_dir)
            paths = {name:(relative/name).as_posix() for name in ('stdout','stderr')}
            destinations = {path:STREAM_LIMIT_BYTES for path in paths.values()}
            if self.checker is None:
                self.expected_relative = (self.directory.relative_to(self.job_dir)/'expected').as_posix()
                destinations[self.expected_relative] = size
            self.reservation = DiskReservationSet.reserve(self.work_root/'.taskfs',self.job_dir,self.owner,
                destinations,workspace_root=self.work_root,cancelled=self.cancelled)
            self.spool.use_reserved_outputs(self.reservation,paths)
            if self.checker is not None:
                self.checker_files=CheckerCaseStaging.reserve(self.work_root,self.job_dir,self.owner,slot,
                    {'input':input_size,'actual':STREAM_LIMIT_BYTES,'expected':size},cancelled=self.cancelled)
                if self.tokens:
                    self.deferred_text = normalized_input, expected_text
                else:
                    self.checker_files.write_text('input',normalized_input)
                    self.checker_files.write_text('expected',expected_text)
                self.reservation.actor_ready();self.checker_files.reservation_ready()
                return True
            with self.reservation.writer(self.expected_relative) as writer:
                offset = 0
                for block in _encoded_chunks(expected_text,self.cancelled):
                    view = memoryview(block)
                    while view:
                        if self.cancelled is not None and self.cancelled():
                            raise CancelledError('Native file preparation was cancelled')
                        written = os.pwrite(writer.fileno(),view,offset)
                        if not 0 < written <= len(view):
                            raise OSError(errno.EIO,'Expected file write made no progress')
                        offset += written; view = view[written:]
                if offset != size:
                    self.unhealthy('native_file_io_expected_size_changed')
                os.fsync(writer.fileno())
            self.reservation.actor_ready()
            return True
        except (_Unsupported, DiskReservationUnsupported):
            self.close()
            return False  # Only pre-actor capability fallback, never replay.
        except (CancelledError, WorkerUnhealthyError):
            raise
        except DiskReservationCapacity as error:
            self.close()
            raise TaskFSCapacityError('Native private output disk capacity is unavailable') from error
        except OSError as error:
            if error.errno in (errno.ENOSPC,errno.EDQUOT):
                self.close()
                raise TaskFSCapacityError('Native private output preparation capacity is unavailable') from error
            self.unhealthy('native_file_io_prepare_unconfirmed',error)
        except Exception as error:
            self.unhealthy('native_file_io_prepare_unconfirmed',error)

    def track(self, stream):
        self.streams.append(stream)  # Own even a wrapper-construction failure.
        wrapped = TrackedCloseFile(stream)
        self.streams[-1] = wrapped
        return wrapped

    def finish_invocation(self, *, cleanup, attempted, ready, arena, stdout, stderr, stdin, meta_dir):
        """Box cleanup -> full copy -> original FD close -> arena-ready.

        Known cancellation/capacity must pass through ALL stream closes and the
        arena-ready flag before rethrow, so the original reset still runs.
        """
        deferred = None
        try:
            if ready and not attempted:
                self.unhealthy('native_file_io_capture_without_actor_cleanup')
            if attempted:
                cleanup()
            if ready:
                try:
                    if self.can_compare and self.tokens:
                        performance.mark('checker')
                        try:
                            self.matched = self._compare_stopped(arena, stdout, stderr)
                        finally:
                            performance.mark('cleanup')
                    if not self.matched:
                        pending = self.spool.capture(stdout,stderr,
                            arena_device=arena.streams.stat().st_dev,
                            actor_cleanup_confirmed=True,cancelled=self.cancelled)
                        self.capture = pending.close_sources_and_adopt()
                except CancelledError as error:
                    deferred = error
                except OSError as error:
                    if error.errno in (errno.ENOSPC,errno.EDQUOT) and self.spool.cleanup_confirmed:
                        deferred = TaskFSCapacityError('Native output capture disk capacity is unavailable')
                    else:
                        self.unhealthy('native_file_io_capture_unconfirmed',error)
                except Exception as error:
                    self.unhealthy('native_file_io_capture_unconfirmed',error)
        finally:
            try:
                with ExitStack() as resources:
                    if meta_dir is not None:
                        resources.callback(meta_dir.cleanup)
                    streams = []
                    for stream in (stdin,stdout,stderr,*self.streams):
                        if stream is not None and all(stream is not other for other in streams):
                            streams.append(stream)
                    for stream in reversed(streams):
                        resources.callback(stream.close)
            except BaseException as error:
                self.unhealthy('native_file_io_stream_cleanup_unconfirmed',error)
        if any(not stream.closed for stream in streams):
            self.unhealthy('native_file_io_stream_cleanup_unconfirmed')
        if hasattr(arena,'actor_cleanup_confirmed'):
            arena.actor_cleanup_confirmed = True
        if deferred is not None:
            raise deferred

    def _compare_stopped(self, arena, stdout, stderr):
        # The box is gone. Borrow both stopped streams only inside this
        # invocation, never across the reset/release of a TaskFS slot.
        device = arena.streams.stat().st_dev
        if device == self.identity[0]:
            self.unhealthy('native_file_io_arena_device_changed')
        inodes = set()
        for stream in (stdout, stderr):
            stream.flush()
            info = os.fstat(stream.fileno())
            if (info.st_dev != device or not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.geteuid() or info.st_nlink not in (0, 1)
                    or info.st_size > STREAM_LIMIT_BYTES or info.st_ino in inodes):
                self.unhealthy('native_file_io_stream_identity_changed')
            inodes.add(info.st_ino)
        with FileSnapshot(stdout.fileno()) as actual:
            return standard_tokens.matches(self.tokens, actual, self.cancelled)

    def compare(self):
        if self.capture is None:
            self.unhealthy('native_file_io_capture_missing')
        try:
            with self.reservation.snapshot_lease(self.expected_relative) as expected:
                with self.capture.snapshot_lease('stdout') as actual:
                    matched = outputs_match_files(expected,actual,expected_origin=ExpectedOrigin.INLINE_UTF8,
                                                  cancelled=self.cancelled)
                    snippet = None if matched else snapshot_snippet(actual,origin=ExpectedOrigin.INLINE_UTF8,
                                                                    cancelled=self.cancelled)
            return matched,snippet
        except CancelledError:
            raise
        except Exception as error:
            self.unhealthy('native_file_io_compare_unconfirmed',error)

    def failure_summary(self, completed, *, console_limit=0):
        if self.capture is None:
            self.unhealthy('native_file_io_capture_missing')
        try:
            with self.capture.snapshot_lease('stdout') as stdout:
                with self.capture.snapshot_lease('stderr') as stderr:
                    return scan_failure_files(stdout,stderr,command=completed.args,
                        returncode=completed.returncode,
                        isolate_oom_killed=getattr(completed,'isolate_oom_killed',None),
                        fallback_stderr=completed.stderr or '',cancelled=self.cancelled, console_limit=console_limit)
        except CancelledError:
            raise
        except Exception as error:
            self.unhealthy('native_file_io_failure_scan_unconfirmed',error)

    def begin_checker(self):
        if (self.checker_files is None or self.capture is None or self.checker_context is not None
                or any(not stream.closed for stream in self.streams)):
            self.unhealthy('native_checker_participant_handoff_unconfirmed')
        try:
            if self.deferred_text is not None:
                normalized, expected = self.deferred_text
                self.checker_files.write_text('input', normalized)
                self.checker_files.write_text('expected', expected)
                self.deferred_text = None
            with self.capture.snapshot_lease('stdout') as actual:
                self.checker_files.write_snapshot('actual',actual)
            self.checker_context=self.checker_files.stage_context()
            self.checker_invocation=CheckerInvocation(self,self.checker_context)
            return self.checker_invocation
        except CancelledError:raise
        except OSError as error:
            if error.errno in (errno.ENOSPC,errno.EDQUOT):
                self.close()
                raise TaskFSCapacityError('Native checker staging capacity is unavailable') from error
            self.unhealthy('native_checker_handoff_unconfirmed',error)
        except Exception as error:self.unhealthy('native_checker_handoff_unconfirmed',error)

    def end_checker(self):
        if self._unsafe or (self.checker_invocation is not None and not self.checker_invocation.known_cleanup()):
            self.unhealthy('native_checker_cleanup_unconfirmed')
        try:
            if self.checker_context is not None:self.checker_context.close()
            self.checker_context=self.checker_invocation=None
        except Exception as error:self.unhealthy('native_checker_context_close_unconfirmed',error)

    def actual_snippet(self):
        try:
            with self.capture.snapshot_lease('stdout') as actual:
                return snapshot_snippet(actual,origin=ExpectedOrigin.INLINE_UTF8,cancelled=self.cancelled)
        except CancelledError:raise
        except Exception as error:self.unhealthy('native_checker_actual_snippet_unconfirmed',error)

    def _transfer_from(self, other):
        self.owner = other.owner
        self.directory, self.identity = other.directory, other.identity
        self.reservation, self.spool = other.reservation, other.spool
        self.checker_files = other.checker_files
        other.reservation = other.spool = other.directory = other.checker_files = None
        other._closed = True

    def close(self):
        if self._closed:
            return
        if self._unsafe:
            self.unhealthy('native_file_io_cleanup_requires_quarantine')
        try:
            if self.matched and self.blanks is not None and self.capture is None:
                if self.checker_context is not None or any(not stream.closed for stream in self.streams):
                    self.unhealthy('native_file_io_blank_still_busy')
                blank = NativeCaseFiles(self.work_root, self.job_dir, self.owner.job_id, self.order)
                blank._transfer_from(self)
                self.blanks.recycle(blank)
                return
            if self.checker_context is not None:self.end_checker()
            if self.checker_files is not None:self.checker_files.close()
            if self.capture is not None:
                self.capture.close()
            elif self.spool is not None:
                self.spool.close()
            if self.reservation is not None:
                self.reservation.close()
            if self.directory is not None:
                info = self.directory.lstat()
                if ((info.st_dev,info.st_ino) != self.identity or not stat.S_ISDIR(info.st_mode)
                        or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700):
                    self.unhealthy('native_file_io_case_directory_changed')
                self.directory.rmdir()
            self._closed = True
        except WorkerUnhealthyError:
            raise
        except Exception as error:
            self.unhealthy('native_file_io_cleanup_unconfirmed',error)

    def __enter__(self):
        return self

    def __exit__(self, error_type, *_):
        if error_type is not None:
            self.blanks = None
        self.close()
