#!/usr/bin/env python3
"""Compare historical kernels inside a disposable, offline agent container.

Run only after the operator has drained the selected guest. This program does
not access the production queue, credentials, data volumes or host CPU policy.
"""
import argparse
from collections import deque
import hashlib
import json
import math
from pathlib import Path
import random
import signal
import statistics
import subprocess
import sys
import time
from uuid import uuid4

EXPECTED_IMAGE = "sha256:958d412b88728d0afc3d6ff2cf6cf4ed90fb97d67062f19cf96940b279680528"
PREFIX = "CLOCK_RESULT "
BOOT = """
set -eu
mkdir /sys/fs/cgroup/runner /sys/fs/cgroup/boxes
echo $$ > /sys/fs/cgroup/runner/cgroup.procs
echo '+cpu +cpuset +memory +pids' > /sys/fs/cgroup/cgroup.subtree_control
echo '+cpu +cpuset +memory +pids' > /sys/fs/cgroup/boxes/cgroup.subtree_control
echo /sys/fs/cgroup/boxes > /run/isolate/cgroup
exec python -u -c "$1"
"""
WORKER = r'''
from collections import deque
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import traceback
from app.executor import JudgeExecutor
from app.settings import settings
from app.runtime_policy import JAVA

def emit(data):
    print("CLOCK_RESULT " + json.dumps(data), flush=True)

def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()

def cg(name):
    return Path("/sys/fs/cgroup", name).read_text().strip()

executor = JudgeExecutor()
assert executor.sandbox_mode == "isolate"
assert executor.cpu_pool is not None and executor.cpu_pool.cpus == [1, 2]
assert sorted(os.sched_getaffinity(0)) == [0, 1, 2]
assert settings.total_slots == 1 and executor.testcase_parallelism == 2
assert int(cg("memory.max")) == 6 * 1024**3
quota, period = cg("cpu.max").split()
assert quota != "max" and int(quota) == 3 * int(period)
gcc = subprocess.check_output(["/usr/bin/g++", "-dumpfullversion"], text=True).strip()
assert gcc == "14.2.0", gcc
versions = {"g++": gcc}
for name, command in [("python313", ["/usr/local/bin/python3.13", "--version"]),
                      ("java", [JAVA, "-version"])]:
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, timeout=8, check=False)
    versions[name] = result.stdout[:300].strip()
    assert result.returncode == 0, (name, versions[name])
box_cpu = {executor.cpu_pool.base + i: cpu
           for i, cpu in enumerate(executor.cpu_pool.cpus)}
isolate_config = Path("/etc/isolate").read_text().splitlines()
for box, cpu in box_cpu.items():
    assert f"box{box}.cpus = {cpu}" in isolate_config
emit(dict(kind="ready", inherited=[0, 1, 2], pinned=[1, 2], box_cpu=box_cpu,
          memory_max=int(cg("memory.max")), cpu_max=cg("cpu.max"),
          versions=versions, executor_sha256=sha(Path("/app/app/executor.py").read_text())))

# Keep one compile per language/source for all cases and repetitions. All files
# live in this disposable container, outside each judge job's cleanup directory.
prepare = executor._prepare_command
compiled = {}
def cached_prepare(job_dir, language, source):
    key = sha(language + "\0" + source)
    if key not in compiled:
        directory = Path("/var/lib/zoj-clock-compiled") / key
        directory.mkdir(parents=True)
        command = prepare(directory, language, source)
        if not isinstance(command, list):
            raise RuntimeError("Benchmark compilation failed: " +
                               str(getattr(command, "message", command))[-1200:])
        compiled[key] = directory, command
    directory, command = compiled[key]
    for item in directory.iterdir():
        target = job_dir / item.name
        if item.is_dir():
            shutil.copytree(item, target, dirs_exist_ok=True)
        else:
            shutil.copy2(item, target)
    prefix = str(directory)
    return [str(job_dir) + part[len(prefix):] if part.startswith(prefix) else part
            for part in command]
executor._prepare_command = cached_prepare

# Preserve the historical source byte-for-byte. Observe the allocated Isolate
# box and its checked CPU mask instead of adding sched_getcpu() to the kernel.
run_box = executor._run_isolate_box
trace_lock = threading.Lock()
traces = []
def traced(command, cwd, timeout_seconds, stdin, mount_root, memory_limit_mb, box_id):
    is_case = "/cases/" in str(cwd)
    begin = time.monotonic()
    result = run_box(command, cwd, timeout_seconds, stdin, mount_root, memory_limit_mb, box_id)
    end = time.monotonic()
    if is_case:
        assert box_id in box_cpu
        row = dict(index=int(Path(cwd).name), box_id=box_id, lease_cpu=box_cpu[box_id],
                   started=begin, finished=end, stdout_sha256=sha(result.stdout or ""),
                   returncode=result.returncode,
                   execution_error=getattr(result, "execution_error", None))
        with trace_lock:
            traces.append(row)
    return result
executor._run_isolate_box = traced

for raw in sys.stdin:
    try:
        request = json.loads(raw)
        traces = []
        observations = []
        start = time.monotonic()
        result = executor.judge(request["job"],
                                case_progress=lambda row, *_: observations.append(row))
        rows = result.testcase_results or observations
        count = request["count"]
        assert result.status == "accepted", (result.status, result.message)
        assert len(rows) == count and len(traces) == count, (len(rows), len(traces))
        assert all(row["final_status"] == "accepted" for row in rows), rows
        assert all(row.get("attempts", 1) == 1 for row in rows), rows
        assert all(row["stdout_sha256"] == request["output_sha256"]
                   and row["returncode"] == 0 and not row["execution_error"]
                   for row in traces), traces
        times = [row.get("cpu_runtime_ms") for row in rows]
        assert all(isinstance(value, (int, float)) and value > 0 for value in times), rows
        if count == 2:
            assert {row["lease_cpu"] for row in traces} == {1, 2}, traces
            assert min(row["finished"] for row in traces) > max(row["started"] for row in traces), traces
        emit(dict(kind="result", status=result.status, cpu_ms=times,
                  rss_kb=result.memory_kb, cases=rows, traces=traces,
                  elapsed=time.monotonic()-start, memory_peak=int(cg("memory.peak")),
                  memory_events=cg("memory.events")))
    except BaseException as error:
        emit(dict(kind="fatal", error_type=type(error).__name__,
                  error=str(error)[-1600:], traceback=traceback.format_exc()[-1600:]))
        break
'''


def emit(event, **data):
    data["kind"] = event
    print(json.dumps(data, ensure_ascii=False), flush=True)


class Worker:
    def __init__(self, image):
        self.name = "zoj-clock-benchmark-" + uuid4().hex[:12]
        self.logs = deque(maxlen=12)
        self.proc = None
        environment = dict(JUDGE_WORK_ROOT="/var/lib/zoj-clock-jobs", JUDGE_TOTAL_SLOTS="1",
                           JUDGE_TESTCASE_PARALLELISM="2", JUDGE_CPU_PINNING="true",
                           JUDGE_SANDBOX_MODE="isolate", JUDGE_CHECKER_SANDBOX_MODE="isolate",
                           JUDGE_SANDBOX_MEMORY_MB="1024", JUDGE_ISOLATE_BOX_ID_BASE="100",
                           JUDGE_ISOLATE_BOX_ID_COUNT="2")
        env_args = [item for key, value in environment.items() for item in ("-e", key + "=" + value)]
        command = ["docker", "run", "--rm", "--pull", "never", "-i", "--name", self.name,
                   "--network", "none", "--privileged", "--cgroupns", "private",
                   "--cpuset-cpus", "0-2", "--cpus", "3", "--memory", "6g",
                   "--memory-swap", "6g", "--pids-limit", "1024", "--tmpfs", "/run/isolate",
                   *env_args, "--entrypoint", "sh", image, "-c", BOOT, "zoj-clock", WORKER]
        try:
            self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, text=True, bufsize=1)
            self.info = self.read()
            if self.info.get("kind") != "ready":
                raise RuntimeError("Worker did not finish its CPU/runtime checks")
        except BaseException:
            self.close()
            raise

    def read(self):
        for line in self.proc.stdout:
            if line.startswith(PREFIX):
                row = json.loads(line[len(PREFIX):])
                if row.get("kind") == "fatal":
                    raise RuntimeError(json.dumps(row) + "; worker_tail=" + repr(list(self.logs)))
                return row
            self.logs.append(line.rstrip()[-800:])
        raise RuntimeError("Benchmark worker exited; tail=" + repr(list(self.logs)))

    def judge(self, request):
        self.logs.clear()
        self.proc.stdin.write(json.dumps(request) + "\n")
        self.proc.stdin.flush()
        return self.read()

    def close(self):
        if self.proc is not None and self.proc.stdin and not self.proc.stdin.closed:
            try:
                self.proc.stdin.close()
            except BrokenPipeError:
                pass
        # Do not leave an offline privileged test container behind on errors or
        # a watchdog timeout. Its unique name cannot match a production worker.
        result = subprocess.run(["docker", "rm", "-f", self.name],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=8)
        if result.returncode != 0 and "No such container" not in result.stderr:
            raise RuntimeError("Benchmark container cleanup failed: " + result.stderr[-600:])
        if self.proc is not None:
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2)
        emit("cleanup", container=self.name, removed=True)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def validate_cases(path):
    data = json.loads(path.read_text())
    cases = data["cases"]
    if len(cases) != 8 or sum(bool(row["primary"]) for row in cases) != 6:
        raise ValueError("Expected six primary C++ kernels and two auxiliary language cases")
    if len({row["id"] for row in cases}) != 8:
        raise ValueError("Duplicate case IDs")
    for row in cases:
        for field in ("source", "input", "output"):
            if hashlib.sha256(row[field].encode()).hexdigest() != row[field + "_sha256"]:
                raise ValueError("Historical " + field + " hash mismatch for " + row["id"])
        if row["baseline_mean_cpu_ms"] <= 0 or (row["primary"] and row["language"] != "cpp17"):
            raise ValueError("Invalid baseline metadata")
    return data


def request(case, count=1):
    job_id = "clock-" + uuid4().hex
    job = {"judge_job_id": job_id, "collect_all_results": True,
           "submission": {"submission_id": job_id, "submission_kind": "operator_test",
                          "language": case["language"], "source_code": case["source"]},
           "problem": {"time_limit_ms": 10000, "memory_limit_mb": 1024,
                       "language_limits": {case["language"]: {"time_limit_ms": 10000,
                                                            "memory_limit_mb": 1024}}},
           "testcases": [{"display_order": index, "input_text": case["input"],
                          "output_text": case["output"], "input_storage_key": "inline-input",
                          "output_storage_key": "inline-output", "time_limit_ms_override": 10000,
                          "memory_limit_mb_override": 1024}
                         for index in range(1, count + 1)]}
    return {"job": job, "count": count, "output_sha256": case["output_sha256"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=Path(__file__).with_name("benchmark-cases.json"))
    parser.add_argument("--agent-container", default="deploy-judge-agent-1")
    parser.add_argument("--repetitions", type=int, choices=(3, 5), default=3)
    parser.add_argument("--label", default="unlabelled-frequency")
    parser.add_argument("--parallel-check", action="store_true")
    args = parser.parse_args()
    cases_data = validate_cases(args.cases)
    cases = cases_data["cases"]
    image = subprocess.check_output(["docker", "inspect", "--format", "{{.Image}}",
                                     args.agent_container], text=True, timeout=8).strip()
    if image != EXPECTED_IMAGE:
        raise RuntimeError("Agent image differs from the reviewed benchmark image")
    emit("start", label=args.label, image=image, repetitions=args.repetitions, warmups_per_case=1,
         metric="isolate_cpu_time_ms", case_count=len(cases), primary_count=6,
         cases_sha256=hashlib.sha256(args.cases.read_bytes()).hexdigest(),
         timeout_seconds=350, work_budget_seconds=330,
         warning="Historical measured performance, not proof of an old fixed CPU frequency; auxiliary cases use a separate November baseline")
    samples = {row["id"]: [] for row in cases}
    started = time.monotonic()
    with Worker(image) as worker:
        emit("worker", **worker.info)
        for row in cases:
            result = worker.judge(request(row))
            emit("warmup", case_id=row["id"], **result)
        for repetition in range(1, args.repetitions + 1):
            ordered = cases[:]
            random.Random(20261204 + repetition).shuffle(ordered)
            for row in ordered:
                result = worker.judge(request(row))
                cpu_ms = result["cpu_ms"][0]
                samples[row["id"]].append(cpu_ms)
                emit("measurement", case_id=row["id"], repetition=repetition,
                     baseline_mean_cpu_ms=row["baseline_mean_cpu_ms"],
                     ratio=cpu_ms / row["baseline_mean_cpu_ms"], **result)
        if args.parallel_check:
            row = next(row for row in cases if row["language"] == "cpp17" and row["profile"] == "dependent")
            result = worker.judge(request(row, count=2))
            emit("parallel_check", case_id=row["id"],
                 note="Two unchanged historical kernels; distinct leased CPU masks 1 and 2 with overlapping Isolate execution intervals", **result)
    summaries = []
    for row in cases:
        values = samples[row["id"]]
        mean = statistics.fmean(values)
        ratio = mean / row["baseline_mean_cpu_ms"]
        summaries.append(dict(id=row["id"], language=row["language"], profile=row["profile"],
                              primary=row["primary"], samples_cpu_ms=values, mean_cpu_ms=mean,
                              sample_sd_cpu_ms=statistics.stdev(values), median_cpu_ms=statistics.median(values),
                              baseline_date=row["baseline_date"], baseline_mean_cpu_ms=row["baseline_mean_cpu_ms"],
                              ratio=ratio, difference_percent=(ratio-1)*100,
                              absolute_log_ratio=abs(math.log(ratio))))
    primary = [row for row in summaries if row["primary"]]
    emit("summary", label=args.label, elapsed_seconds=time.monotonic()-started, cases=summaries,
         primary_mean_absolute_log_ratio=statistics.fmean(row["absolute_log_ratio"] for row in primary),
         primary_mean_absolute_percent_error=statistics.fmean(abs(row["difference_percent"]) for row in primary),
         primary_geometric_mean_ratio=math.exp(statistics.fmean(math.log(row["ratio"]) for row in primary)),
         primary_case_count=6, all_outputs_exact=True, all_single_cases_attempts_one=True)


def timeout(_signal, _frame):
    raise TimeoutError("330-second work deadline reached; reserve 20 seconds for container cleanup")


if __name__ == "__main__":
    signal.signal(signal.SIGALRM, timeout)
    signal.alarm(330)
    try:
        main()
    except Exception as error:
        emit("failed", error_type=type(error).__name__, error=str(error)[-4000:])
        raise SystemExit(1)
    finally:
        signal.alarm(0)
