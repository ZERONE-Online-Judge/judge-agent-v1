"""Cross-process, all-or-nothing host memory reservations for judge stages.

Child Isolate and Docker cgroups need not be children of the agent cgroup.
Reservations therefore cover their hard limit and bounded supervisor buffers.
"""
from contextlib import contextmanager
from concurrent.futures import CancelledError
from contextvars import ContextVar
import fcntl
import math
from pathlib import Path
import time
from threading import Event

_active_reservation = ContextVar('zoj_memory_reservation', default=None)
_unhealthy = Event()
_unhealthy_reason = ""


class WorkerUnhealthyError(RuntimeError):
    pass


def quarantine(reason):
    global _unhealthy_reason
    _unhealthy_reason = reason
    _unhealthy.set()


def check_healthy():
    if _unhealthy.is_set():
        raise WorkerUnhealthyError(_unhealthy_reason or 'worker resource cleanup is unconfirmed')


class ResourceCapacityError(RuntimeError):
    pass


def physical_budget_mib(override=None, meminfo='/proc/meminfo'):
    total = next(int(line.split()[1])//1024 for line in Path(meminfo).read_text().splitlines()
                 if line.startswith('MemTotal:'))
    available = total - 2048
    if available <= 0:
        raise ResourceCapacityError('guest memory cannot reserve the 2048MiB supervisor/OS margin')
    if override is not None:
        if int(override) <= 0 or int(override) > available:
            raise ResourceCapacityError('memory reservation override exceeds guest memory minus 2048MiB')
        available = int(override)
    return available


class MemoryPool:
    quantum_mib = 64

    def __init__(self, root, capacity_mib):
        self.root = Path(root)
        self.capacity_mib = int(capacity_mib)
        self.units = self.capacity_mib//self.quantum_mib
        if self.units < 1:
            raise ResourceCapacityError('guest memory reservation pool is too small')
        self.root.mkdir(parents=True,exist_ok=True)

    @contextmanager
    def stage(self, required_mib, cancelled=None):
        active = _active_reservation.get()
        identity = str(self.root.resolve())
        if active is not None and active[0] == identity:
            if required_mib > active[1]:
                raise ResourceCapacityError('nested stage exceeds its whole-stage memory reservation')
            yield
            return
        with self.lease(required_mib, cancelled):
            token = _active_reservation.set((identity, required_mib))
            try:
                yield
            finally:
                _active_reservation.reset(token)

    @contextmanager
    def lease(self, required_mib, cancelled=None):
        check_healthy()
        need = math.ceil(required_mib/self.quantum_mib)
        if need < 1 or need > self.units:
            raise ResourceCapacityError(
                f'resource_capacity_unavailable: requested {required_mib}MiB, '
                f'worker budget {self.units*self.quantum_mib}MiB')
        held = []
        try:
            while True:
                check_healthy()
                if cancelled is not None and cancelled():
                    raise CancelledError('memory reservation wait was cancelled')
                # Never keep a subset while waiting for another stage: this
                # order prevents weighted semaphore hold-and-wait deadlocks.
                with (self.root/'allocator.lock').open('a+b') as allocator:
                    fcntl.flock(allocator,fcntl.LOCK_EX)
                    for index in range(self.units):
                        token = (self.root/f'unit-{index:04d}.lock').open('a+b')
                        try:
                            fcntl.flock(token,fcntl.LOCK_EX|fcntl.LOCK_NB)
                            held.append(token)
                        except BlockingIOError:
                            token.close()
                        if len(held) == need:
                            break
                    if len(held) == need:
                        check_healthy()
                        break
                    for token in held:
                        token.close()
                    held.clear()
                time.sleep(.05)
            yield
        finally:
            for token in held:
                token.close()
