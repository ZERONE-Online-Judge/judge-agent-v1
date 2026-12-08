"""Disconnected bounded, seekable FD helpers for private immutable snapshots.

File-backed expected output strips only its first UTF-8 BOM; an already
decoded inline expected value must use INLINE_UTF8 to preserve U+FEFF.
These helpers change no verdict, resource, arena or admission policy.
"""
from codecs import getincrementaldecoder
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from concurrent.futures import CancelledError
import errno
import fcntl
import hashlib
import os
import stat
from threading import RLock


FILE_LIMIT_BYTES = 128 * 1024**2
CHUNK_BYTES = 64 * 1024
_BOM = b'\xef\xbb\xbf'


class SnapshotError(RuntimeError):
    pass


class SnapshotBusy(SnapshotError):
    pass


class ExpectedOrigin(Enum):
    FILE_BACKED = 'file-backed-utf8-sig'
    INLINE_UTF8 = 'already-decoded-inline-utf8'


def _need(value, reason):
    if not value:
        raise SnapshotError(reason)


def _cancel(cancelled):
    if cancelled is not None and cancelled():
        raise CancelledError('File operation was cancelled')


def _identity(info):
    return (info.st_dev, info.st_ino, info.st_uid, info.st_nlink, stat.S_IMODE(info.st_mode))


def _signature(info):
    return (*_identity(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _regular(info):
    _need(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
          and info.st_nlink in (0, 1), 'Snapshot must be a caller-owned regular file')


class FileSnapshot:
    """Own one CLOEXEC duplicate of a flushed, stopped writer's private FD.

    pread never changes the source offset. Caller remains responsible for
    external writers/aliases and must use this on private spools, not retain
    an arena FD across arena reset. close() refuses active operations.
    """
    def __init__(self, descriptor):
        if type(descriptor) is not int or descriptor < 0:
            raise ValueError('A valid file descriptor is required')
        self._lock, self._active, self._fd = RLock(), 0, None
        self._close_uncertain = False
        before = os.fstat(descriptor)
        _regular(before)
        _need(before.st_size <= FILE_LIMIT_BYTES, 'Snapshot exceeds the unchanged file byte limit')
        _need(fcntl.fcntl(descriptor, fcntl.F_GETFL) & os.O_ACCMODE != os.O_WRONLY,
              'Snapshot descriptor is not readable')
        duplicate = fcntl.fcntl(descriptor, fcntl.F_DUPFD_CLOEXEC, 0)
        self._fd = duplicate  # Retain the alias even if verification/close fails.
        try:
            opened = os.fstat(duplicate)
            _need(_signature(opened) == _signature(before), 'Snapshot identity changed while duplicated')
            self._signature, self._size_bytes = _signature(opened), opened.st_size
        except BaseException:
            self.close(); raise

    def _verify(self):
        _need(not self._close_uncertain and self._fd is not None
              and _signature(os.fstat(self._fd)) == self._signature,
              'Snapshot file was closed or changed')

    @property
    def size_bytes(self):
        return self._size_bytes

    @contextmanager
    def operation(self):
        with self._lock:
            self._verify(); self._active += 1
        try:
            yield self
        finally:
            with self._lock:
                try:
                    self._verify()
                finally:
                    self._active -= 1

    def read_at(self, offset, count, *, cancelled=None):
        if type(offset) is not int or type(count) is not int or not 0 <= offset <= self.size_bytes or not 0 <= count <= CHUNK_BYTES:
            raise ValueError('Read requires a bounded byte range within the snapshot')
        with self.operation():
            _cancel(cancelled)
            left, position, blocks = min(count, self.size_bytes-offset), offset, []
            while left:
                _cancel(cancelled)
                body = os.pread(self._fd, left, position)
                _need(0 < len(body) <= left, 'Snapshot ended before its fixed size')
                blocks.append(body); position += len(body); left -= len(body)
            _cancel(cancelled)
            return b''.join(blocks)

    def close(self):
        with self._lock:
            if self._active:
                raise SnapshotBusy('Snapshot operation is still active')
            if self._close_uncertain:
                error = SnapshotError('Snapshot descriptor close requires quarantine recovery')
                error.snapshot_owner = self
                raise error
            if self._fd is not None:
                try:
                    os.close(self._fd)
                except BaseException as cause:
                    self._close_uncertain = True
                    error = SnapshotError('Snapshot descriptor close is unconfirmed')
                    error.snapshot_owner = self
                    raise error from cause
                self._fd = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def _origin_start(snapshot, origin, cancelled=None):
    if not isinstance(origin, ExpectedOrigin):
        raise ValueError('Explicit expected/input origin is required')
    if origin is ExpectedOrigin.FILE_BACKED and snapshot.size_bytes >= 3:
        position, prefix = 0, b''
        while position < 3:
            body = snapshot.read_at(position,min(CHUNK_BYTES,3-position),cancelled=cancelled)
            prefix += body; position += len(body)
        if prefix == _BOM:
            return 3
    return 0


def _byte_length(value):
    return len(value) if value.isascii() else len(value.encode('utf-8', errors='surrogateescape'))


def _decoded_chunks(snapshot, start, end, cancelled):
    decoder = getincrementaldecoder('utf-8')(errors='surrogateescape')
    position, decoded_position = start, start
    while position < end:
        _cancel(cancelled)
        body = snapshot.read_at(position, min(CHUNK_BYTES, end-position), cancelled=cancelled)
        pending = len(decoder.getstate()[0])
        text = decoder.decode(body, final=False)
        consumed = pending + len(body) - len(decoder.getstate()[0])
        yield decoded_position, text
        position += len(body); decoded_position += consumed
    _cancel(cancelled)
    tail = decoder.decode(b'', final=True)
    if tail:
        yield decoded_position, tail


@dataclass(frozen=True)
class _OuterSpan:
    start: int
    end: int
    line_feeds: int


def _outer_span(snapshot, start, cancelled):
    first, last, linefeeds, first_lf, last_lf = None, start, 0, 0, 0
    for byte_start, text in _decoded_chunks(snapshot, start, snapshot.size_bytes, cancelled):
        stripped_left = text.lstrip()
        if stripped_left:
            leading = len(text)-len(stripped_left)
            if first is None:
                first = byte_start + _byte_length(text[:leading])
                first_lf = linefeeds + text[:leading].count('\n')
            right = text.rstrip()
            last = byte_start + _byte_length(right)
            last_lf = linefeeds + right.count('\n')
        linefeeds += text.count('\n')
    if first is None:
        return _OuterSpan(start, start, 0)
    return _OuterSpan(first, last, last_lf-first_lf)


def _line_spans(snapshot, outer, cancelled):
    # Keep one unfinished line's offsets, never that entire line's contents.
    line_start, last_nonspace = outer.start, outer.start
    for byte_start, text in _decoded_chunks(snapshot, outer.start, outer.end, cancelled):
        char_start, byte_cursor = 0, byte_start
        while (newline := text.find('\n', char_start)) != -1:
            _cancel(cancelled)
            part = text[char_start:newline]
            trimmed = part.rstrip()
            if trimmed:
                last_nonspace = byte_cursor + _byte_length(trimmed)
            yield line_start, last_nonspace
            byte_cursor += _byte_length(part)+1
            line_start = last_nonspace = byte_cursor
            char_start = newline+1
        part = text[char_start:]
        trimmed = part.rstrip()
        if trimmed:
            last_nonspace = byte_cursor + _byte_length(trimmed)
    # Empty/whitespace-only outputs retain one empty logical line, matching
    # the existing generator's final yield even when value.strip() == ''.
    yield line_start, last_nonspace


def _equal_ranges(left, left_start, left_end, right, right_start, right_end, cancelled):
    if left_end-left_start != right_end-right_start:
        return False
    position = 0
    while position < left_end-left_start:
        _cancel(cancelled)
        count = min(CHUNK_BYTES, left_end-left_start-position)
        a = left.read_at(left_start+position,count,cancelled=cancelled)
        b = right.read_at(right_start+position,count,cancelled=cancelled)
        _cancel(cancelled)
        if a != b:
            return False
        position += count
    _cancel(cancelled)
    return True


def outputs_match_files(expected, actual, *, expected_origin, cancelled=None):
    """Exact oracle-equivalent comparison; no hash-only acceptance.

    Direct equal bytes are a safe fast path after the explicit expected BOM
    policy. Otherwise scan outer Unicode strip bounds, then compare each
    LF-only/rstripped line's byte spans. UTF-8/surrogateescape round-trips
    every retained byte, so byte equality is Unicode-string equality here.
    """
    if not isinstance(expected, FileSnapshot) or not isinstance(actual, FileSnapshot):
        raise TypeError('Two FileSnapshot owners are required')
    with expected.operation(), actual.operation():
        _cancel(cancelled)
        start = _origin_start(expected,expected_origin,cancelled)
        if _equal_ranges(expected,start,expected.size_bytes,actual,0,actual.size_bytes,cancelled):
            return True
        left, right = _outer_span(expected,start,cancelled), _outer_span(actual,0,cancelled)
        if left.line_feeds != right.line_feeds:
            return False
        a, b = _line_spans(expected,left,cancelled), _line_spans(actual,right,cancelled)
        sentinel = object()
        try:
            while True:
                _cancel(cancelled)
                x, y = next(a,sentinel), next(b,sentinel)
                if x is sentinel or y is sentinel:
                    return x is sentinel and y is sentinel
                if not _equal_ranges(expected,*x,actual,*y,cancelled):
                    return False
        finally:
            a.close(); b.close()


@dataclass(frozen=True)
class NormalizedInput:
    size_bytes: int
    sha256: str


class NormalizationDuplicate:
    """Explicit internal alias, retained by a destination lease or exception.

    An ambiguous close is never retried. A raw-int standalone caller must
    retain error.destination_alias for quarantine; a reservation-backed caller
    passes destination_lease so its owner retains this token automatically.
    """
    def __init__(self, descriptor, release=None, uncertain=None):
        self.descriptor, self._release, self._on_uncertain = descriptor, release, uncertain
        self.closed = self.quarantined = False
        self._lock, self._active = RLock(), True

    def close(self):
        with self._lock:
            if self._active:
                raise SnapshotBusy('Normalization operation is still active')
            return self._close_finished()

    def _finish(self):
        with self._lock:
            self._active = False
            return self._close_finished()

    def _close_finished(self):
        if self.closed:
            return
        if self.quarantined:
            error = SnapshotError('Normalization alias close requires quarantine recovery')
            error.destination_alias = self
            raise error
        try:
            os.close(self.descriptor)
            if self._release is not None:
                self._release(self)
        except BaseException as cause:
            self.quarantined = True
            if self._on_uncertain is not None:
                self._on_uncertain(self)
            error = SnapshotError('Normalization destination alias close is unconfirmed')
            error.destination_alias = self
            raise error from cause
        self.closed = True


def normalize_input_file(source, destination_fd, *, origin, cancelled=None, destination_lease=None):
    """Write exact FEFF removal/NBSP replacement to an empty private raw FD.

    Caller owns/reserves the destination and must not use buffered aliases or
    concurrent writers. On failure, truncate only this unchanged owned inode;
    unknown cleanup is an infrastructure failure, never a partial success.
    Source/destination offsets and caller handles remain untouched/open.
    Reserved destinations MUST pass their explicit destination_lease (or use
    DiskWriterLease.normalize), which tracks this helper's extra FD alias.
    """
    if not isinstance(source, FileSnapshot) or type(destination_fd) is not int or destination_fd < 0:
        raise TypeError('A snapshot and an owned destination descriptor are required')
    target = os.fstat(destination_fd)
    _regular(target)
    _need(target.st_size == 0 and not target.st_mode & 0o077, 'Destination must be an empty private regular file')
    _need(_identity(target)[:2] != source._signature[:2], 'Input normalization cannot overwrite its source')
    flags = fcntl.fcntl(destination_fd,fcntl.F_GETFL)
    _need(flags & os.O_ACCMODE != os.O_RDONLY and not flags & os.O_APPEND, 'Destination requires non-append raw write access')
    duplicate = (NormalizationDuplicate(fcntl.fcntl(destination_fd,fcntl.F_DUPFD_CLOEXEC,0))
                 if destination_lease is None else destination_lease._normalization_duplicate(destination_fd))
    owned_fd = duplicate.descriptor
    try:
        _need(_signature(os.fstat(owned_fd)) == _signature(target), 'Input destination changed while duplicated')
        return _normalize_into_owned_fd(source,destination_fd,owned_fd,target,origin,cancelled)
    finally:
        duplicate._finish()


def _normalize_into_owned_fd(source,caller_fd,destination_fd,target,origin,cancelled):
    identity = _identity(target)
    try:
        with source.operation():
            start = _origin_start(source,origin,cancelled)
            digest, total = hashlib.sha256(), 0
            for _, text in _decoded_chunks(source,start,source.size_bytes,cancelled):
                body = text.replace('\ufeff','').replace('\u00a0',' ').encode('utf-8',errors='surrogateescape')
                # Decode can complete at most three carried UTF-8 bytes. Split
                # the bounded result so every pwrite remains <= CHUNK_BYTES.
                for offset in range(0,len(body),CHUNK_BYTES):
                    block = memoryview(body)[offset:offset+CHUNK_BYTES]
                    while block:
                        _cancel(cancelled)
                        written = os.pwrite(destination_fd,block,total)
                        if not 0 < written <= len(block):
                            raise OSError(errno.EIO,'Input spool write made no progress')
                        digest.update(block[:written]); total += written; block = block[written:]
                _need(total <= source.size_bytes <= FILE_LIMIT_BYTES, 'Normalized input exceeded its unchanged byte bound')
            _cancel(cancelled)
            final = os.fstat(destination_fd)
            _need(_identity(final) == identity and final.st_size == total, 'Input destination identity changed')
            os.fsync(destination_fd)
            _need(_identity(os.fstat(destination_fd)) == identity
                  and os.fstat(destination_fd).st_size == total, 'Input destination changed while synced')
            _need(_signature(os.fstat(caller_fd)) == _signature(os.fstat(destination_fd)),
                  'Caller input descriptor was closed or replaced')
            _cancel(cancelled)
            return NormalizedInput(total,digest.hexdigest())
    except BaseException as error:
        try:
            _need(_identity(os.fstat(destination_fd)) == identity, 'Cannot clean a changed input destination')
            os.ftruncate(destination_fd,0); os.fsync(destination_fd)
        except BaseException as cleanup_error:
            raise SnapshotError('Partial input cleanup is unconfirmed') from cleanup_error
        raise error
