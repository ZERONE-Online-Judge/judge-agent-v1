"""Bound only the agent-owned, content-addressed checker binary cache."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import re
import shutil
import stat
import time


class CheckerCache:
    def __init__(self, root, *, max_bytes=2*1024**3, max_entries=256, idle_seconds=7*86400):
        self.root = Path(root)
        self.max_bytes = max(1, int(max_bytes))
        self.max_entries = max(1, int(max_entries))
        self.idle_seconds = max(1, int(idle_seconds))
        self.root.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def lease(self):
        # A shared lease covers both lookup/build and copying the binary into
        # its job. GC cannot unlink a path between lookup and copy.
        with (self.root/'.gc.lock').open('a+b') as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def prune(self, now=None, *, reserve_bytes=0):
        now = time.time() if now is None else now
        with (self.root/'.gc.lock').open('a+b') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            candidates = []
            for folder in self.root.iterdir():
                if not re.fullmatch('[0-9a-f]{64}', folder.name) or folder.is_symlink() or not folder.is_dir():
                    continue
                try:
                    size = 0
                    # Include abandoned private build directories after a hard
                    # agent shutdown, without following any compiler symlinks.
                    for directory, folders, files in os.walk(folder):
                        parent = Path(directory)
                        folders[:] = [name for name in folders if not (parent/name).is_symlink()]
                        for name in files:
                            info = (parent/name).lstat()
                            if stat.S_ISREG(info.st_mode):
                                size += info.st_size
                    candidates.append((folder.stat().st_mtime, size, folder))
                except FileNotFoundError:
                    continue
            count, size = len(candidates), sum(row[1] for row in candidates)
            for last_used, entry_size, folder in sorted(candidates):
                if now - last_used < self.idle_seconds and count <= self.max_entries and size + reserve_bytes <= self.max_bytes:
                    continue
                with (folder/'.compile.lock').open('a+b') as entry_lock:
                    try:
                        fcntl.flock(entry_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    shutil.rmtree(folder)
                    count -= 1
                    size -= entry_size

    @staticmethod
    def touch(folder):
        os.utime(folder, None)
