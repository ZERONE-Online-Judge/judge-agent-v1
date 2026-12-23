"""Per-assignment monotonic timings. Only bounded numeric fields leave the agent."""
from collections import Counter, defaultdict
from contextvars import ContextVar
from contextlib import contextmanager
from functools import wraps
from threading import Lock
from time import monotonic_ns as clock


_current = ContextVar("case_measurement", default=None)


def ms(ns):
    return max(0, round(ns / 1_000_000))


class Performance:
    def __init__(self):
        self.start = self.suite = clock()
        self.guard = Lock()
        self.totals = Counter()
        self.fields = Counter()
        self.busy = 0
        self.cpus = defaultdict(Counter)
        self.spans = []

    @contextmanager
    def measure(self, key):
        start = clock()
        if key == "suite":
            self.suite = start
        try:
            yield
        finally:
            self.totals[key] += clock() - start

    def result(self):
        data = {key + '_ms': ms(self.totals[key]) for key in (
            'hydrate', 'compile', 'checker_prepare', 'suite', 'memory_wait', 'active',
            'prepare', 'isolation', 'cpu', 'wall', 'checker', 'cleanup')}
        for key in ('workers', 'peak', 'attempts', 'memory_stalls', 'reservation_mib',
                    'budget_mib', 'fast_checks', 'isolated_checks', 'reused_templates'):
            data[key] = self.fields[key]
        data.update(elapsed_ms=ms(clock() - self.start),
                    lanes=[[cpu, c['count'], ms(c['cpu'])] for cpu, c in sorted(self.cpus.items())[:64]],
                    spans=sorted(self.spans, key=lambda x: x[2]))
        return data


class Case:
    def __init__(self, owner):
        self.owner = owner
        self.phase = 'prepare'
        self.last = clock()
        self.times = Counter()
        self.running = self.finished = None
        self.stalled = False

    def mark(self, name):
        now = clock()
        self.times[self.phase] += now - self.last
        self.phase = name
        self.last = now
        return now

    def commit(self, result, order):
        self.mark('end')
        timing = getattr(result, 'timing', None)
        cpu = getattr(result, 'guest_cpu', None)
        wall = int((getattr(timing, 'wall_seconds', 0) or 0) * 1e9)
        usage = int((getattr(timing, 'cpu_seconds', 0) or 0) * 1e9)
        self.times['cpu'] += usage
        self.times['wall'] += wall
        self.times['isolation'] = max(0, self.times['isolation'] - wall)
        owner = self.owner
        with owner.guard:
            owner.totals.update(self.times)
            owner.fields['attempts'] += 1
            owner.fields['memory_stalls'] += int(self.stalled)
            if type(cpu) is int and self.running is not None and self.finished is not None:
                owner.cpus[cpu].update(count=1, cpu=usage)
                if len(owner.spans) < 192:
                    owner.spans.append([cpu, order, ms(self.running - owner.suite),
                                        ms(self.finished - self.running), ms(usage)])


def measured_case(func):
    @wraps(func)
    def execute(self, command, job_dir, job, testcase, *args, **kwargs):
        owner = getattr(self, '_performance', None)
        if owner is None:
            return func(self, command, job_dir, job, testcase, *args, **kwargs)
        case = Case(owner)
        token = _current.set(case)
        result = None
        try:
            result = func(self, command, job_dir, job, testcase, *args, **kwargs)
            return result
        finally:
            _current.reset(token)
            case.commit(result, int(testcase['display_order']))
    return execute


def mark(phase):
    case = _current.get()
    if case:
        case.mark('cleanup' if phase == 'post' else phase)


def acquired():
    case = _current.get()
    if case and case.phase == 'isolation':
        case.running = clock()


def releasing():
    case = _current.get()
    if case and case.running is not None and case.finished is None:
        case.finished = clock()


def cleanup():
    case = _current.get()
    if case and case.phase == 'isolation':
        case.mark('cleanup')


def count(field):
    case = _current.get()
    if case:
        with case.owner.guard:
            case.owner.fields[field] += 1


@contextmanager
def admission(lease, required, capacity):
    case = _current.get()
    if not case:
        with lease:
            yield
        return
    owner = case.owner
    case.mark('memory_wait')
    with lease:
        start = case.mark('prepare')
        case.stalled = case.times['memory_wait'] >= 50_000_000
        with owner.guard:
            owner.busy += 1
            owner.fields['peak'] = max(owner.fields['peak'], owner.busy)
            owner.fields['reservation_mib'] = max(required, owner.fields['reservation_mib'])
            owner.fields['budget_mib'] = capacity
        try:
            yield
        finally:
            with owner.guard:
                owner.busy -= 1
                owner.totals['active'] += clock() - start
