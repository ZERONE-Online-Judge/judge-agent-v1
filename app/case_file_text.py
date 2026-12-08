"""Bounded diagnostic text for immutable case files; no execution policy.

The source origin is explicit because file-backed UTF-8-sig decoding and an
already decoded inline string have different BOM semantics. The actual
participant stream always uses INLINE_UTF8, retaining its leading BOM.
"""
from codecs import getincrementaldecoder
from concurrent.futures import CancelledError
import re

from .output_files import CHUNK_BYTES, ExpectedOrigin


def snapshot_snippet(snapshot, *, origin, limit=2000, cancelled=None):
    """Match JudgeExecutor._snippet without materializing the whole file.

    Hold the snapshot operation for the entire scan so final identity checks
    and busy-close protection cover both decoding and the character count.
    Only the bounded prefix survives; offsets on the source are unchanged.
    """
    if not isinstance(origin, ExpectedOrigin):
        raise ValueError('An explicit case text origin is required')
    if type(limit) is not int or not 0 <= limit <= 65536:
        raise ValueError('Diagnostic character limit must be bounded')

    def check_cancelled():
        if cancelled is not None and cancelled():
            raise CancelledError('Case diagnostic was cancelled')

    decoder = getincrementaldecoder('utf-8')('surrogateescape')
    prefix, kept, total, pending_cr = [], 0, 0, False

    def consume(text, *, final=False):
        nonlocal kept, total, pending_cr
        if pending_cr:
            text = '\r' + text
            pending_cr = False
        if not final and text.endswith('\r'):
            text = text[:-1]
            pending_cr = True
        normalized = text.replace('\r\n', '\n')
        total += len(normalized)
        if kept < limit:
            body = normalized[:limit-kept]
            prefix.append(body)
            kept += len(body)

    with snapshot.operation():
        check_cancelled()
        position = 0
        if origin is ExpectedOrigin.FILE_BACKED and snapshot.size_bytes >= 3:
            if snapshot.read_at(0, 3, cancelled=cancelled) == b'\xef\xbb\xbf':
                position = 3
        while position < snapshot.size_bytes:
            check_cancelled()
            body = snapshot.read_at(position, min(CHUNK_BYTES, snapshot.size_bytes-position),
                                    cancelled=cancelled)
            consume(decoder.decode(body, final=False))
            position += len(body)
        consume(decoder.decode(b'', final=True), final=True)
        check_cancelled()
    result = re.sub(r'[\ud800-\udfff]', '\ufffd', ''.join(prefix))
    if total > limit:
        return f'{result}\n...(truncated {total-limit} chars)'
    return result
