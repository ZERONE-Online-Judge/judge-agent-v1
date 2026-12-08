"""Explicit snapshot close barrier; never release an owner token in finally."""
import os
from threading import RLock

from .output_files import FileSnapshot, SnapshotBusy, SnapshotError


class SnapshotLease:
    """The owner registers this object before initialize can fail.

    Busy close is retryable. Any uncertain FD close or owner release is sticky
    and retains the owner's token for quarantine, never an automatic retry.
    """
    @classmethod
    def _pending(cls, descriptor, release):
        value = cls.__new__(cls)
        value._lock = RLock()
        value._descriptor, value._release, value._snapshot = descriptor, release, None
        value._closed = value._uncertain = False
        return value

    def _initialize(self):
        with self._lock:
            if self._closed or self._uncertain or self._snapshot is not None:
                raise SnapshotError('Snapshot lease initialization is invalid')
            # Register the partially initialized owner before it allocates its
            # duplicate, so initialization + ambiguous close cannot lose it.
            self._snapshot = FileSnapshot.__new__(FileSnapshot)
            self._snapshot.__init__(self._descriptor)

    @property
    def closed(self):
        return self._closed

    @property
    def quarantined(self):
        return self._uncertain

    @property
    def snapshot(self):
        with self._lock:
            if self._closed or self._uncertain or self._snapshot is None:
                raise SnapshotError('Snapshot lease is not usable')
            return self._snapshot

    def close(self):
        with self._lock:
            if self._closed:
                return
            if self._uncertain:
                raise SnapshotError('Snapshot close needs explicit quarantine recovery')
            try:
                if self._snapshot is not None:
                    self._snapshot.close()
            except SnapshotBusy:
                raise  # Both FD aliases and the token remain owned: retry explicitly.
            except BaseException as error:
                self._uncertain = True
                raise SnapshotError('Snapshot duplicate close is unconfirmed') from error
            try:
                os.close(self._descriptor)
                self._descriptor = None
                self._release(self)
            except BaseException as error:
                self._uncertain = True
                raise SnapshotError('Snapshot source/token close is unconfirmed') from error
            self._closed = True

    def __enter__(self):
        return self.snapshot

    def __exit__(self, *_):
        self.close()
