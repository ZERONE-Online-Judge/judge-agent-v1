"""Bounded native-failure diagnostics; disconnected from the executor.

This mirrors the existing full-text classifier, including concatenation at
the stderr/stdout boundary. It changes no verdict or memory reservation.
"""
from codecs import getincrementaldecoder
from concurrent.futures import CancelledError
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
import re
import signal

from .output_files import CHUNK_BYTES


_PYTHON = {'pypy3', 'python3', 'python3.11', 'python3.13', 'python3.14'}
_NODE = ('FATAL ERROR: Reached heap limit', 'FATAL ERROR: Ineffective mark-compacts',
         'Out of memory.', 'System.OutOfMemoryException')
_JAVA = ('java.lang.OutOfMemoryError', 'Java heap space', 'GC overhead limit exceeded',
         'Could not reserve enough space', 'Native memory allocation (mmap) failed',
         'There is insufficient memory for the Java Runtime Environment')
_RPYTHON = ('Fatal RPython error: out of memory',)


@dataclass(frozen=True)
class FileFailureSummary:
    memory_limit_result: bool
    runtime_error_tail: str


class _Contains:
    def __init__(self, markers):
        self.markers, self.tail, self.found = markers, '', False
        self.maximum = max(map(len, markers))

    def feed(self, text):
        body = self.tail + text
        self.found = self.found or any(marker in body for marker in self.markers)
        self.tail = body[-(self.maximum-1):]


class _MemoryErrorLine:
    """Equivalent to (?m)^MemoryError(?::.*)?$, with only LF as newline."""
    _followed = re.compile(r'(?:^|\n)MemoryError(?=[:\n])')
    _final = re.compile(r'(?:^|\n)MemoryError\Z')

    def __init__(self):
        self.tail, self.seen, self.found = '', 0, False

    def feed(self, text):
        # Keep LF + the 11-character keyword. The next character resolves a
        # bare keyword at a chunk boundary without treating that boundary as
        # the beginning/end of a real line. Scan newline-heavy output in C,
        # rather than executing one Python iteration for each output line.
        body = self.tail + text
        searchable = body if self.seen == len(self.tail) else '\x00' + body
        self.found = self.found or self._followed.search(searchable) is not None
        self.seen += len(text)
        self.tail = body[-12:]

    def finish(self):
        searchable = self.tail if self.seen == len(self.tail) else '\x00' + self.tail
        return self.found or self._final.search(searchable) is not None


def scan_failure_files(stdout, stderr, *, command, returncode,
                       isolate_oom_killed=None, fallback_stderr='', cancelled=None, console_limit=0):
    """Classify MLE and keep the normal RE tail or a sample console prefix.

    Caller owns immutable snapshots until this call completes. Actual output
    keeps its BOM, CRLF, invalid-byte surrogates and every original character.
    This is not the sanitized wrong-answer snippet. An empty stderr snapshot
    uses the same trusted Isolate fallback string as the current completion.
    """
    if not isinstance(fallback_stderr, str):
        raise TypeError('The existing fallback diagnostic must be a string')
    executable = Path(str(command[0])).name if isinstance(command, list) and command else ''
    contains = _Contains(_NODE if executable in {'node', 'Main'} else _JAVA if executable == 'java' else _RPYTHON)
    python_line = _MemoryErrorLine()
    stderr_tail = stdout_tail = ''

    def check_cancelled():
        if cancelled is not None and cancelled():
            raise CancelledError('Failure diagnostic was cancelled')

    def chunks(snapshot):
        decoder = getincrementaldecoder('utf-8')('surrogateescape')
        position = 0
        while position < snapshot.size_bytes:
            check_cancelled()
            body = snapshot.read_at(position, min(CHUNK_BYTES, snapshot.size_bytes-position),
                                    cancelled=cancelled)
            yield decoder.decode(body, final=False)
            position += len(body)
        check_cancelled()
        yield decoder.decode(b'', final=True)

    def stderr_chunks():
        if stderr.size_bytes:
            yield from chunks(stderr)
        else:
            for offset in range(0, len(fallback_stderr), CHUNK_BYTES):
                check_cancelled()
                yield fallback_stderr[offset:offset+CHUNK_BYTES]

    with ExitStack() as stack:
        stack.enter_context(stdout.operation())
        stack.enter_context(stderr.operation())
        check_cancelled()
        for text in stderr_chunks():
            if console_limit:
                if len(stderr_tail) < console_limit:
                    stderr_tail += text[:console_limit - len(stderr_tail)]
            else:
                stderr_tail = (stderr_tail + text)[-4000:]
            contains.feed(text)
            if executable in _PYTHON:
                python_line.feed(text)
        python_memory = python_line.finish()
        if executable == 'java':
            contains.feed('\n')  # Java joins streams; Node/Main concatenates them.
        for text in chunks(stdout):
            stdout_tail = (stdout_tail + text)[-4000:]
            if executable not in _PYTHON:
                contains.feed(text)
        check_cancelled()
    if returncode in {137, -signal.SIGKILL} and isolate_oom_killed is not False:
        memory = True
    elif executable in _PYTHON:
        memory = python_memory or contains.found
    elif executable in {'node', 'Main', 'java'}:
        memory = contains.found
    else:
        memory = False
    return FileFailureSummary(memory, stderr_tail if console_limit else stderr_tail or stdout_tail)
