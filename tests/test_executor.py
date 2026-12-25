from catalog_test_fixtures import versioned
from pathlib import Path
import subprocess
import time
import pytest


from app.executor import ExecutionResult, ExecutionTiming, JudgeExecutor, TestcaseRunResult as _TestcaseRunResult


def test_python_submission_accepts(tmp_path: Path):
    executor = JudgeExecutor(tmp_path, sandbox_mode="local")
    result = executor.judge(
        versioned({
            "judge_job_id": "job-python",
            "submission": {
                "submission_id": "submission-python",
                "language": "python313",
                "source_code": "print(42)",
            },
        })
    )

    assert result.status == "accepted"
    assert result.runtime_ms is not None


def test_python_runtime_error(tmp_path: Path):
    executor = JudgeExecutor(tmp_path, sandbox_mode="local")
    result = executor.judge(
        versioned({
            "judge_job_id": "job-runtime",
            "submission": {
                "submission_id": "submission-runtime",
                "language": "python313",
                "source_code": "raise RuntimeError('fail')",
            },
        })
    )

    assert result.status == "runtime_error"


def test_python_testcase_accepts(tmp_path: Path):
    input_path = tmp_path / "input.txt"
    output_path = tmp_path / "output.txt"
    input_path.write_text("40 2\n", encoding="utf-8")
    output_path.write_text("42\n", encoding="utf-8")

    executor = JudgeExecutor(tmp_path, sandbox_mode="local")
    result = executor.judge(
        versioned({
            "judge_job_id": "job-testcase-accepted",
            "submission": {
                "submission_id": "submission-testcase-accepted",
                "language": "python313",
                "source_code": "a,b=map(int,input().split()); print(a+b)",
            },
            "testcases": [
                {
                    "display_order": 1,
                    "input_storage_key": str(input_path),
                    "output_storage_key": str(output_path),
                }
            ],
        })
    )

    assert result.status == "accepted"
    assert result.runtime_ms is not None


def test_python_testcase_wrong_answer(tmp_path: Path):
    input_path = tmp_path / "input.txt"
    output_path = tmp_path / "output.txt"
    input_path.write_text("40 2\n", encoding="utf-8")
    output_path.write_text("42\n", encoding="utf-8")

    executor = JudgeExecutor(tmp_path, sandbox_mode="local")
    result = executor.judge(
        versioned({
            "judge_job_id": "job-testcase-wrong-answer",
            "submission": {
                "submission_id": "submission-testcase-wrong-answer",
                "language": "python313",
                "source_code": "print(41)",
            },
            "testcases": [
                {
                    "display_order": 1,
                    "input_storage_key": str(input_path),
                    "output_storage_key": str(output_path),
                }
            ],
        })
    )

    assert result.status == "wrong_answer"


def test_python_testcase_reads_file_url(tmp_path: Path):
    input_path = tmp_path / "input.txt"
    output_path = tmp_path / "output.txt"
    input_path.write_text("21\n", encoding="utf-8")
    output_path.write_text("42\n", encoding="utf-8")

    executor = JudgeExecutor(tmp_path, sandbox_mode="local")
    result = executor.judge(
        versioned({
            "judge_job_id": "job-testcase-file-url",
            "submission": {
                "submission_id": "submission-testcase-file-url",
                "language": "python313",
                "source_code": "print(int(input()) * 2)",
            },
            "testcases": [
                {
                    "display_order": 1,
                    "input_storage_key": "unused-input",
                    "output_storage_key": "unused-output",
                    "input_url": input_path.as_uri(),
                    "output_url": output_path.as_uri(),
                }
            ],
        })
    )

    assert result.status == "accepted"


def test_testcase_uses_problem_time_limit(tmp_path: Path):
    input_path = tmp_path / "input.txt"
    output_path = tmp_path / "output.txt"
    input_path.write_text("", encoding="utf-8")
    output_path.write_text("", encoding="utf-8")

    executor = JudgeExecutor(tmp_path, sandbox_mode="local")
    result = executor.judge(
        versioned({
            "judge_job_id": "job-timeout",
            "problem": {"time_limit_ms": 100},
            "submission": {
                "submission_id": "submission-timeout",
                "language": "python313",
                "source_code": "while True:\n    pass\n",
            },
            "testcases": [
                {
                    "display_order": 1,
                    "input_storage_key": str(input_path),
                    "output_storage_key": str(output_path),
                }
            ],
        })
    )

    assert result.status == "time_limit_exceeded"


def test_testcase_progress_callback_reports_completed_cases(tmp_path: Path):
    input_one = tmp_path / "input1.txt"
    output_one = tmp_path / "output1.txt"
    input_two = tmp_path / "input2.txt"
    output_two = tmp_path / "output2.txt"
    input_one.write_text("20 22\n", encoding="utf-8")
    output_one.write_text("42\n", encoding="utf-8")
    input_two.write_text("19 23\n", encoding="utf-8")
    output_two.write_text("42\n", encoding="utf-8")

    progress_events: list[tuple[str, int | None, int | None]] = []
    executor = JudgeExecutor(tmp_path, sandbox_mode="local")
    result = executor.judge(
        versioned({
            "judge_job_id": "job-progress",
            "problem": {"time_limit_ms": 1000},
            "submission": {
                "submission_id": "submission-progress",
                "language": "python313",
                "source_code": "a,b=map(int,input().split()); print(a+b)",
            },
            "testcases": [
                {
                    "display_order": 1,
                    "input_storage_key": str(input_one),
                    "output_storage_key": str(output_one),
                },
                {
                    "display_order": 2,
                    "input_storage_key": str(input_two),
                    "output_storage_key": str(output_two),
                },
            ],
        }),
        progress=lambda status, current, total: progress_events.append((status, current, total)),
    )

    assert result.status == "accepted"
    assert progress_events == [
        ("preparing", 0, 2),
        ("judging", 0, 2),
        ("judging", 1, 2),
        ("judging", 2, 2),
    ]


def test_parallel_testcases_report_progress_by_completed_count(tmp_path: Path):
    input_paths = []
    output_paths = []
    for index, value in enumerate(["10 32\n", "20 22\n", "30 12\n"], start=1):
        input_path = tmp_path / f"input{index}.txt"
        output_path = tmp_path / f"output{index}.txt"
        input_path.write_text(value, encoding="utf-8")
        output_path.write_text("42\n", encoding="utf-8")
        input_paths.append(input_path)
        output_paths.append(output_path)

    progress_events: list[tuple[str, int | None, int | None]] = []
    executor = JudgeExecutor(tmp_path, sandbox_mode="local", testcase_parallelism=2)
    result = executor.judge(
        versioned({
            "judge_job_id": "job-parallel-progress",
            "problem": {"time_limit_ms": 1000},
            "submission": {
                "submission_id": "submission-parallel-progress",
                "language": "python313",
                "source_code": "a,b=map(int,input().split()); print(a+b)",
            },
            "testcases": [
                {
                    "display_order": index,
                    "input_storage_key": str(input_path),
                    "output_storage_key": str(output_path),
                }
                for index, (input_path, output_path) in enumerate(zip(input_paths, output_paths), start=1)
            ],
        }),
        progress=lambda status, current, total: progress_events.append((status, current, total)),
    )

    assert result.status == "accepted"
    assert progress_events[0:2] == [
        ("preparing", 0, 3),
        ("judging", 0, 3),
    ]
    assert sorted(progress_events[2:]) == [
        ("judging", 1, 3),
        ("judging", 2, 3),
        ("judging", 3, 3),
    ]


def test_parallel_testcases_return_first_failing_display_order(tmp_path: Path):
    testcases = []
    expected_values = ["42\n", "42\n", "42\n"]
    input_values = ["42\n", "41\n", "40\n"]
    for index, (input_value, expected_value) in enumerate(zip(input_values, expected_values), start=1):
        input_path = tmp_path / f"input{index}.txt"
        output_path = tmp_path / f"output{index}.txt"
        input_path.write_text(input_value, encoding="utf-8")
        output_path.write_text(expected_value, encoding="utf-8")
        testcases.append(
            {
                "display_order": index,
                "input_storage_key": str(input_path),
                "output_storage_key": str(output_path),
            }
        )

    executor = JudgeExecutor(tmp_path, sandbox_mode="local", testcase_parallelism=3)
    result = executor.judge(
        versioned({
            "judge_job_id": "job-parallel-first-failure",
            "problem": {"time_limit_ms": 1000},
            "submission": {
                "submission_id": "submission-parallel-first-failure",
                "language": "python313",
                "source_code": "print(input().strip())",
            },
            "testcases": testcases,
        })
    )

    assert result.status == "wrong_answer"
    assert result.failed_testcase_order == 2


def test_parallel_tle_is_retried_serially_and_can_be_accepted(tmp_path: Path, monkeypatch):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate", testcase_parallelism=3)
    calls: dict[int, int] = {}

    monkeypatch.setattr(executor, "_prepare_checker", lambda *_: None)

    def fake_run(command, job_dir, job, testcase, checker, source_hash, sandbox_container_id):
        order = int(testcase["display_order"])
        calls[order] = calls.get(order, 0) + 1
        if order == 2 and calls[order] == 1:
            return _TestcaseRunResult(
                order,
                ExecutionResult("time_limit_exceeded", failed_testcase_order=order, runtime_ms=1000),
            )
        return _TestcaseRunResult(order, ExecutionResult("accepted", runtime_ms=order * 10))

    monkeypatch.setattr(executor, "_run_single_testcase", fake_run)
    result = executor._run_testcases(
        ["program"],
        tmp_path / "job",
        {"judge_job_id": "job-confirm-tle"},
        [{"display_order": order} for order in (1, 2, 3)],
        "source-hash",
    )

    assert result.status == "accepted"
    assert result.runtime_ms == 30
    assert calls == {1: 1, 2: 2, 3: 1}


def test_parallel_wall_tle_is_final_only_after_serial_confirmation(tmp_path: Path, monkeypatch):
    from app.operator_cases import CaseLog, Stream
    import base64
    capture = CaseLog(2)
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate", testcase_parallelism=2)
    calls: dict[int, int] = {}

    monkeypatch.setattr(executor, "_prepare_checker", lambda *_: None)

    def fake_run(command, job_dir, job, testcase, checker, source_hash, sandbox_container_id):
        order = int(testcase["display_order"])
        calls[order] = calls.get(order, 0) + 1
        if order == 2:
            assert "_operator_io" not in testcase
            stream = Stream()
            stream.write(f"attempt {calls[order]}".encode())
            testcase["_operator_io"] = {"out":stream}
            return _TestcaseRunResult(
                order,
                ExecutionResult("time_limit_exceeded", failed_testcase_order=order, runtime_ms=900),
                timing=ExecutionTiming(.1, 3.0, 1.0, 3.0, "wall", status="TO"),
            )
        return _TestcaseRunResult(order, ExecutionResult("accepted", runtime_ms=10))

    monkeypatch.setattr(executor, "_run_single_testcase", fake_run)
    result = executor._run_testcases(
        ["program"],
        tmp_path / "job",
        {"judge_job_id": "job-confirmed-tle", "_operator_log":capture},
        [{"display_order": order} for order in (1, 2)],
        "source-hash",
    )

    assert result.status == "time_limit_exceeded"
    assert result.failed_testcase_order == 2
    assert result.runtime_ms == 900
    assert calls == {1: 1, 2: 2}
    assert [case["index"] for case in capture.cases] == [2]
    last = capture.cases[-1]
    assert last["wall_runtime_ms"] == last["wall_limit_ms"] == 3000 and last["cpu_runtime_ms"] == 100
    assert last["timeout_origin"] == "wall" and last["attempts"] == 2
    assert base64.b64decode(last["out"]["data"]) == b"attempt 2"


@pytest.mark.parametrize(
    "initial,retried,expected,failed_order,retry_orders",
    [
        (["time_limit_exceeded"] * 4, {}, "time_limit_exceeded", 1, [1]),
        (["wrong_answer"] + ["time_limit_exceeded"] * 3, {}, "wrong_answer", 1, []),
        (["time_limit_exceeded"] * 4, {1: "accepted"}, "time_limit_exceeded", 2, [1, 2]),
        (["time_limit_exceeded"] * 4, {1: "wrong_answer"}, "wrong_answer", 1, [1]),
    ],
)
def test_tle_confirmation_stops_at_first_ordered_failure(
    tmp_path: Path, monkeypatch, initial, retried, expected, failed_order, retry_orders
):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate", testcase_parallelism=4)
    calls = {}
    retries = []
    monkeypatch.setattr(executor, "_prepare_checker", lambda *_: None)

    def fake_run(command, job_dir, job, testcase, checker, source_hash, sandbox_container_id):
        order = int(testcase["display_order"])
        calls[order] = calls.get(order, 0) + 1
        status = initial[order - 1]
        if calls[order] > 1:
            # Confirmation must wait for the whole parallel batch to finish.
            assert all(calls.get(i, 0) >= 1 for i in range(1, 5))
            retries.append(order)
            status = retried.get(order, status)
        return _TestcaseRunResult(order, ExecutionResult(
            status, failed_testcase_order=order if status != "accepted" else None,
            runtime_ms=order * 10,
        ), timing=ExecutionTiming(.1, 3.0, 1.0, 3.0, "wall", status="TO")
            if status == "time_limit_exceeded" else None)

    monkeypatch.setattr(executor, "_run_single_testcase", fake_run)
    result = executor._run_testcases(
        ["program"], tmp_path / "job", {"judge_job_id": "short-circuit"},
        [{"display_order": i} for i in range(1, 9)], "source-hash",
    )
    assert result.status == expected
    assert result.failed_testcase_order == failed_order
    assert result.runtime_ms == failed_order * 10
    assert retries == retry_orders
    assert set(calls) == {1, 2, 3, 4}  # Do not start the next batch.


def test_testcase_accepts_with_custom_checker(tmp_path: Path):
    input_path = tmp_path / "input.txt"
    output_path = tmp_path / "output.txt"
    checker_path = tmp_path / "checker.py"
    input_path.write_text("21\n", encoding="utf-8")
    output_path.write_text("unused official output\n", encoding="utf-8")
    checker_path.write_text(
        "import pathlib, sys\n"
        "actual = pathlib.Path(sys.argv[2]).read_text().strip()\n"
        "raise SystemExit(0 if actual == '42' else 1)\n",
        encoding="utf-8",
    )

    executor = JudgeExecutor(tmp_path, sandbox_mode="local")
    result = executor.judge(
        versioned({
            "judge_job_id": "job-custom-checker",
            "problem": {"time_limit_ms": 1000},
            "submission": {
                "submission_id": "submission-custom-checker",
                "language": "python313",
                "source_code": "print(int(input()) * 2)",
            },
            "testcases": [
                {
                    "display_order": 1,
                    "input_storage_key": str(input_path),
                    "output_storage_key": str(output_path),
                }
            ],
            "package_files": [
                {
                    "role": "checker",
                    "original_filename": "checker.py",
                    "storage_key": str(checker_path),
                }
            ],
        })
    )

    assert result.status == "accepted"


def test_output_limit_exceeded(tmp_path: Path):
    executor = JudgeExecutor(tmp_path, sandbox_mode="local", output_limit_bytes=1024)
    result = executor.judge(
        versioned({
            "judge_job_id": "job-output-limit",
            "submission": {
                "submission_id": "submission-output-limit",
                "language": "python313",
                "source_code": "print('x' * 5000)",
            },
        })
    )

    assert result.status == "output_limit_exceeded"


def test_program_exit_125_is_a_runtime_error_without_output_evidence(tmp_path):
    result = JudgeExecutor(tmp_path, sandbox_mode="local").judge(versioned({
        "judge_job_id": "program-exit-125",
        "submission": {"language": "python313", "source_code": "raise SystemExit(125)"},
    }))
    assert result.status == "runtime_error"


@pytest.mark.parametrize(("size", "status", "exit_field", "limit_hit"), [
    (1024, "OK", "exitcode:0", False),
    (1025, "RE", "exitcode:1", True),
    (1024, "RE", "exitcode:125", False),
    (1024, "SG", "exitsig:25", True),
])
def test_isolate_retains_output_limit_evidence(tmp_path, monkeypatch, size, status, exit_field, limit_hit):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate", output_limit_bytes=1024)

    def isolate(command, **kwargs):
        if "--run" in command:
            assert "--fsize=2" in command
            meta_path = next(part.split("=", 1)[1] for part in command if part.startswith("--meta="))
            Path(meta_path).write_text(f"status:{status}\ntime:0.1\n{exit_field}\n", encoding="utf-8")
            kwargs["stdout"].write(b"x" * size)
            kwargs["stdout"].flush()
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr("app.executor.subprocess.run", isolate)
    completed = executor._run_isolate_box(["fixture"], tmp_path, 1.0, "", tmp_path, 128, 0)
    assert completed.output_limit_exceeded is limit_hit
    assert completed.stdout_size == size


@pytest.mark.parametrize("stderr_size,limit_hit", [
    (0, False), (1023, False), (1024, False), (1025, True),
])
def test_isolate_summary_does_not_count_as_submission_stderr(tmp_path, monkeypatch, stderr_size, limit_hit):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate", output_limit_bytes=1024)
    wrapper_summary = b"OK (0.000 sec real, 0.000 sec wall)\n"
    assert len(wrapper_summary) == 36

    def isolate(command, **kwargs):
        if "--run" in command:
            assert "--fsize=2" in command  # Preserve evidence of the user's byte N+1.
            meta_path = next(part.split("=", 1)[1] for part in command if part.startswith("--meta="))
            Path(meta_path).write_text("status:OK\ntime:0.1\ntime-wall:0.2\nexitcode:0\n", encoding="utf-8")
            kwargs["stdout"].write(b"42\n")
            kwargs["stderr"].write(b"e" * stderr_size)
            # Isolate writes its own normal completion message to the parent's
            # stderr unless silent, sharing the descriptor with the submission.
            if "--silent" not in command:
                kwargs["stderr"].write(wrapper_summary)
            kwargs["stdout"].flush()
            kwargs["stderr"].flush()
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr("app.executor.subprocess.run", isolate)
    completed = executor._run_isolate_box(["fixture"], tmp_path, 1.0, "", tmp_path, 128, 0)
    assert completed.output_limit_exceeded is limit_hit
    assert completed.returncode == (125 if limit_hit else 0)
    assert completed.stdout == "42\n"
    assert completed.stdout_size == 3
    assert completed.stderr == "e" * min(stderr_size, 1024)


def test_silent_isolate_preserves_runtime_exit_124_message(tmp_path, monkeypatch):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate")
    message = "Exited with error status 124"

    def isolate(command, **kwargs):
        if "--run" in command:
            meta_path = next(part.split("=", 1)[1] for part in command if part.startswith("--meta="))
            Path(meta_path).write_text(f"status:RE\ntime:0.1\nexitcode:124\nmessage:{message}\n", encoding="utf-8")
            if "--silent" not in command:
                kwargs["stderr"].write((message + "\n").encode())
                kwargs["stderr"].flush()
            return subprocess.CompletedProcess(command, 1, "", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr("app.executor.subprocess.run", isolate)
    completed = executor._run_isolate_box(["fixture"], tmp_path, 1.0, "", tmp_path, 128, 0)
    assert completed.returncode == 124
    assert completed.execution_timing.status == "RE"
    assert completed.execution_timing.timeout_origin is None
    assert completed.stderr.strip() == message


def test_silent_isolate_keeps_fatal_metadata_as_execution_error(tmp_path, monkeypatch):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate")

    def isolate(command, **kwargs):
        if "--run" in command:
            meta_path = next(part.split("=", 1)[1] for part in command if part.startswith("--meta="))
            Path(meta_path).write_text("status:XX\nmessage:Cannot enter control group\n", encoding="utf-8")
            # Fatal diagnostics and meta:XX are emitted even with --silent.
            kwargs["stderr"].write(b"Cannot enter control group\n")
            kwargs["stderr"].flush()
            return subprocess.CompletedProcess(command, 2, "", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr("app.executor.subprocess.run", isolate)
    completed = executor._run_isolate_box(["fixture"], tmp_path, 1.0, "", tmp_path, 128, 0)
    assert completed.returncode == 127
    assert completed.stderr.strip() == "Cannot enter control group"
    assert completed.execution_error
    assert completed.execution_timing.timeout_origin == "unknown"


@pytest.mark.parametrize(("status", "exit_field", "oom_field", "command", "stderr", "expected", "message"), [
    ("RE", "exitcode:137", "", ["fixture"], "", "runtime_error", "Exited with error status 137"),
    ("SG", "exitsig:9", "", ["fixture"], "", "runtime_error", "Caught fatal signal 9"),
    ("SG", "exitsig:9", "cg-oom-killed:1\n", ["fixture"], "", "memory_limit_exceeded", "memory limit exceeded"),
    ("RE", "exitcode:137", "cg-oom-killed:1\n", ["fixture"], "", "memory_limit_exceeded", "memory limit exceeded"),
    ("RE", "exitcode:1", "", ["python3", "main.py"], "MemoryError\n", "memory_limit_exceeded", "memory limit exceeded"),
    ("RE", "exitcode:1", "", ["java", "Main"], "java.lang.OutOfMemoryError: Java heap space\n", "memory_limit_exceeded", "memory limit exceeded"),
    ("RE", "exitcode:137", "", ["java", "Main"], "java.lang.OutOfMemoryError: Java heap space\n", "memory_limit_exceeded", "memory limit exceeded"),
])
def test_isolate_memory_verdict_uses_oom_evidence_not_exit_137(
    tmp_path, monkeypatch, status, exit_field, oom_field, command, stderr, expected, message,
):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate")
    monkeypatch.setattr(executor, "_prepare_command", lambda *args: command)

    def isolate(args, **kwargs):
        if "--run" in args:
            meta_path = next(part.split("=", 1)[1] for part in args if part.startswith("--meta="))
            meta_message = f"Exited with error status {exit_field.split(':')[1]}" if status == "RE" else "Caught fatal signal 9"
            Path(meta_path).write_text(
                f"status:{status}\ntime:0.1\ntime-wall:0.2\n{exit_field}\n{oom_field}message:{meta_message}\n",
                encoding="utf-8",
            )
            kwargs["stderr"].write(stderr.encode())
            kwargs["stderr"].flush()
            return subprocess.CompletedProcess(args, 1, "", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr("app.executor.subprocess.run", isolate)
    result = executor.judge(versioned({
        "judge_job_id": "oom-evidence",
        "submission": {"language": "cpp17", "source_code": "fixture", "submission_kind": "operator_test"},
        "problem": {"time_limit_ms": 1000, "memory_limit_mb": 128},
        "testcases": [{"display_order": 1, "input_text": "", "output_text": ""}],
        "collect_all_results": True,
    }))
    assert result.status == expected
    assert message in (result.message or "")
    assert result.testcase_results[0]["final_status"] == expected


@pytest.mark.parametrize("returncode", [137, -9])
def test_unmeasured_local_signal_fallback_keeps_existing_memory_mapping(tmp_path, returncode):
    executor = JudgeExecutor(tmp_path, sandbox_mode="local")
    assert executor._is_memory_limit_result(subprocess.CompletedProcess(["fixture"], returncode, "", ""))


@pytest.mark.parametrize(("expected", "actual", "matches"), [
    (" abc \r\n\n def   \n", "abc\n\n def", True),
    ("\u2000\n\r\t", "", True),
    ("a\rb", "a\nb", False),
    ("a\n b", "a\nb", False),
    ("a\nb\n", "a\n\nb", False),
])
def test_output_comparison_preserves_existing_whitespace_rules(tmp_path, expected, actual, matches):
    executor = JudgeExecutor(tmp_path, sandbox_mode="local")
    assert executor._outputs_match(expected, actual) is matches


def test_isolate_meta_maps_timeout_to_tle(tmp_path: Path):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate")

    assert executor._isolate_returncode({"status": "TO"}) == 124
    assert executor._isolate_message({"status": "TO"}, 124) == "time limit exceeded"
    assert executor._isolate_returncode({"cg-oom-killed": "1"}) == 137
    assert executor._isolate_message({"cg-oom-killed": "1"}, 137) == "memory limit exceeded"


def test_isolate_meta_maps_signal_to_runtime_style_code(tmp_path: Path):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate")

    assert executor._isolate_returncode({"status": "SG", "exitsig": "11"}) == -11
    assert executor._isolate_returncode({"status": "SG", "exitsig": "9"}) == 137
    assert executor._isolate_returncode({"status": "SG", "exitsig": "25"}) == 125


def test_isolate_meta_parses_runtime_and_memory(tmp_path: Path):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate")

    assert executor._isolate_runtime_ms({"time": "0.017"}) == 17
    assert executor._isolate_runtime_ms({}) is None
    assert executor._isolate_memory_kb({"max-rss": "2048"}) == 2048
    assert executor._isolate_memory_kb({"cg-mem": "4096", "max-rss": "2048"}) == 4096


def test_isolate_wall_time_allows_scheduler_contention(tmp_path: Path):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate")

    assert executor._isolate_wall_time_seconds(1.0) == 3.0
    assert executor._isolate_wall_time_seconds(0.05) == 2.05


def test_completed_process_reports_wall_runtime(tmp_path: Path):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate")
    stdout_path = tmp_path / "stdout.txt"
    stderr_path = tmp_path / "stderr.txt"
    stdout_path.write_text("", encoding="utf-8")
    stderr_path.write_text("", encoding="utf-8")

    with stdout_path.open("rb") as stdout_file, stderr_path.open("rb") as stderr_file:
        completed = executor._completed_process(
            ["sleep"],
            0,
            stdout_file,
            stderr_file,
            started_at=time.monotonic() - 1.0,
        )

    assert completed.runtime_ms is not None
    assert completed.runtime_ms >= 900
    assert completed.wall_runtime_ms >= 900


def test_completed_process_prefers_isolate_cpu_runtime(tmp_path: Path):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate")
    stdout_path = tmp_path / "stdout.txt"
    stderr_path = tmp_path / "stderr.txt"
    stdout_path.write_text("", encoding="utf-8")
    stderr_path.write_text("", encoding="utf-8")

    with stdout_path.open("rb") as stdout_file, stderr_path.open("rb") as stderr_file:
        completed = executor._completed_process(
            ["busy"],
            0,
            stdout_file,
            stderr_file,
            started_at=time.monotonic() - 1.0,
            measured_runtime_ms=123,
        )

    assert completed.runtime_ms == 123
    assert completed.wall_runtime_ms >= 900


def test_memory_limit_uses_problem_and_testcase_values(tmp_path: Path):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate")
    job = {"problem": {"memory_limit_mb": 1024}}

    assert executor._problem_memory_limit_mb(job) == 1024
    assert executor._testcase_memory_limit_mb(job, {}) == 1024
    assert (
        executor._testcase_memory_limit_mb(
            job,
            {"memory_limit_mb_override": 768},
        )
        == 768
    )


def test_problem_limits_use_language_overrides(tmp_path: Path):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate")
    job = {
        "problem": {
            "time_limit_ms": 1000,
            "memory_limit_mb": 256,
            "language_resource_limits": {
                "python313": {"time_limit_ms": 2500, "memory_limit_mb": 512}
            },
        },
        "submission": {"language": "python313"},
    }

    assert executor._problem_time_limit_seconds(job) == 2.5
    assert executor._problem_memory_limit_mb(job) == 512
    assert executor._testcase_time_limit_seconds(job, {}) == 2.5
    assert executor._testcase_memory_limit_mb(job, {}) == 512
    assert executor._testcase_time_limit_seconds(job, {"time_limit_ms_override": 300}) == 0.3
    assert executor._testcase_memory_limit_mb(job, {"memory_limit_mb_override": 128}) == 128


def test_problem_limits_apply_language_adjustments(tmp_path: Path):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate")

    java_job = {
        "problem": {"time_limit_ms": 1000, "memory_limit_mb": 256},
        "submission": {"language": "java8"},
    }
    python_job = {
        "problem": {"time_limit_ms": 1000, "memory_limit_mb": 256},
        "submission": {"language": "python313"},
    }
    cpp_job = {
        "problem": {"time_limit_ms": 1000, "memory_limit_mb": 256},
        "submission": {"language": "cpp17"},
    }

    assert executor._problem_time_limit_seconds(java_job) == 3.0
    assert executor._problem_memory_limit_mb(java_job) == 528
    assert executor._problem_time_limit_seconds(python_job) == 5.0
    assert executor._problem_memory_limit_mb(python_job) == 544
    assert executor._problem_time_limit_seconds(cpp_job) == 1.0
    assert executor._problem_memory_limit_mb(cpp_job) == 256


def test_language_overrides_win_over_default_adjustments(tmp_path: Path):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate")
    job = {
        "problem": {
            "time_limit_ms": 1000,
            "memory_limit_mb": 256,
            "language_resource_limits": {
                "java8": {"time_limit_ms": 1500},
            },
        },
        "submission": {"language": "java8"},
    }

    assert executor._problem_time_limit_seconds(job) == 1.5
    assert executor._problem_memory_limit_mb(job) == 528


def test_language_time_limit_override_is_used_during_judging(tmp_path: Path):
    input_path = tmp_path / "input.txt"
    output_path = tmp_path / "output.txt"
    input_path.write_text("", encoding="utf-8")
    output_path.write_text("", encoding="utf-8")

    executor = JudgeExecutor(tmp_path, sandbox_mode="local")
    result = executor.judge(
        versioned({
            "judge_job_id": "job-language-timeout",
            "problem": {
                "time_limit_ms": 2000,
                "language_resource_limits": {
                    "python313": {"time_limit_ms": 100},
                },
            },
            "submission": {
                "submission_id": "submission-language-timeout",
                "language": "python313",
                "source_code": "while True:\n    pass\n",
            },
            "testcases": [
                {
                    "display_order": 1,
                    "input_storage_key": str(input_path),
                    "output_storage_key": str(output_path),
                }
            ],
        })
    )

    assert result.status == "time_limit_exceeded"


def test_language_resource_overrides_are_passed_to_testcase_runner(tmp_path: Path):
    input_path = tmp_path / "input.txt"
    output_path = tmp_path / "output.txt"
    input_path.write_text("", encoding="utf-8")
    output_path.write_text("42\n", encoding="utf-8")

    class CapturingExecutor(JudgeExecutor):
        def __init__(self, work_root: Path) -> None:
            super().__init__(work_root, sandbox_mode="local")
            self.run_calls: list[tuple[float, int | None]] = []

        def _prepare_command(self, job_dir, language, source_code):
            return ["test-program"]

        def _run_command(
            self,
            command: list[str],
            cwd: Path,
            timeout_seconds: float,
            stdin: str = "",
            sandbox_mode_override: str | None = None,
            sandbox_container_id: str | None = None,
            sandbox_mount_root: Path | None = None,
            memory_limit_mb: int | None = None,
            **kwargs,
        ) -> subprocess.CompletedProcess[str]:
            self.run_calls.append((timeout_seconds, memory_limit_mb))
            completed = subprocess.CompletedProcess(command, 0, "42\n", "")
            completed.runtime_ms = 1
            completed.memory_kb = 1024
            return completed

    executor = CapturingExecutor(tmp_path)
    result = executor.judge(
        versioned({
            "judge_job_id": "job-language-resource-capture",
            "problem": {
                "time_limit_ms": 2000,
                "memory_limit_mb": 256,
                "language_resource_limits": {
                    "python313": {"time_limit_ms": 750, "memory_limit_mb": 384},
                    "java8": {"time_limit_ms": 3000, "memory_limit_mb": 512},
                },
            },
            "submission": {
                "submission_id": "submission-language-resource-capture",
                "language": "python313",
                "source_code": "print(42)",
            },
            "testcases": [
                {
                    "display_order": 1,
                    "input_storage_key": str(input_path),
                    "output_storage_key": str(output_path),
                }
            ],
        })
    )

    assert result.status == "accepted"
    assert executor.run_calls == [(0.75, 384)]


def test_other_language_overrides_do_not_replace_default_adjustments(tmp_path: Path):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate")
    job = {
        "problem": {
            "time_limit_ms": 1000,
            "memory_limit_mb": 256,
            "language_resource_limits": {
                "java8": {"time_limit_ms": 3000, "memory_limit_mb": 512},
            },
        },
        "submission": {"language": "python313"},
    }

    assert executor._problem_time_limit_seconds(job) == 5.0
    assert executor._problem_memory_limit_mb(job) == 544


@pytest.mark.parametrize("language,seconds,memory", [
    ("cpp17", 1.0, 256), ("c99", 1.0, 256),
    ("python313", 5.0, 544), ("java8", 3.0, 528),
    ("pypy3", 5.0, 640), ("kotlin", 3.0, 528),
])
def test_automatic_limits_reach_the_testcase_sandbox(tmp_path, language, seconds, memory):
    class CapturingExecutor(JudgeExecutor):
        def _prepare_command(self, job_dir, language, source_code):
            return ["test-program"]

        def _run_command(self, command, cwd, timeout_seconds, **kwargs):
            self.captured = (timeout_seconds, kwargs.get("memory_limit_mb"))
            result = subprocess.CompletedProcess(command, 0, "42\n", "")
            result.runtime_ms = 1
            result.memory_kb = 1024
            return result

    expected = tmp_path / "answer.txt"
    expected.write_text("42\n")
    input_file = tmp_path / "input.txt"
    input_file.write_text("")
    executor = CapturingExecutor(tmp_path, sandbox_mode="local")
    job = {
        "judge_job_id": "limit-capture",
        "submission": {"language": language, "source_code": "test"},
        "problem": {"time_limit_ms": 1000, "memory_limit_mb": 256},
        "testcases": [{"display_order": 1, "input_storage_key": str(input_file),
                       "output_storage_key": str(expected)}],
    }
    assert executor.judge(versioned(job)).status == "accepted"
    assert executor.captured == (seconds, memory)


@pytest.mark.parametrize("language,seconds,memory", [
    ("pypy3", 5.0, 640), ("kotlin", 3.0, 528),
])
def test_new_language_overrides_keep_priority(tmp_path, language, seconds, memory):
    executor = JudgeExecutor(tmp_path, sandbox_mode="local")
    problem = {"time_limit_ms": 1000, "memory_limit_mb": 256}
    job = {"problem": problem, "submission": {"language": language}}
    problem["language_resource_limits"] = {language: {"time_limit_ms": 750}}
    assert executor._testcase_time_limit_seconds(job, {}) == 0.75
    assert executor._testcase_memory_limit_mb(job, {}) == memory
    problem["language_resource_limits"][language] = {"memory_limit_mb": 384}
    assert executor._testcase_time_limit_seconds(job, {}) == seconds
    assert executor._testcase_memory_limit_mb(job, {}) == 384
    problem["language_resource_limits"][language]["time_limit_ms"] = 750
    assert executor._testcase_time_limit_seconds(job, {"time_limit_ms_override": 250}) == 0.25
    assert executor._testcase_memory_limit_mb(job, {"memory_limit_mb_override": 128}) == 128


def test_java_command_gets_conservative_heap_limit(tmp_path: Path):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate")
    command = executor._command_with_runtime_limits(
        ["/usr/bin/java", "-cp", "/work/job", "Main"],
        512,
    )

    assert "-Xmx384m" in command
    assert "-Xms32m" in command
    assert "-Xss512m" in command
    assert "-XX:ActiveProcessorCount=1" in command
    assert "-XX:+UseSerialGC" in command


def test_java_heap_oom_maps_to_memory_limit(tmp_path: Path):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate")
    completed = subprocess.CompletedProcess(
        ["/usr/bin/java", "-cp", "/work/job", "Main"],
        1,
        "",
        "Exception in thread \"main\" java.lang.OutOfMemoryError: Java heap space",
    )

    assert executor._is_memory_limit_result(completed)


def test_java_heap_scales_with_problem_memory(tmp_path: Path):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate")

    assert executor._java_heap_mb(128) == 64
    assert executor._java_heap_mb(256) == 192
    assert executor._java_heap_mb(512) == 384
    assert executor._java_heap_mb(1024) == 768
    assert executor._java_heap_mb(2048) == 1536


def test_java_heap_has_no_boundary_jumps_and_keeps_native_headroom(tmp_path: Path):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate")
    previous = executor._java_heap_mb(16)
    for limit in range(17, 8193):
        heap = executor._java_heap_mb(limit)
        assert 0 <= heap - previous <= 1
        assert 0 < heap < limit
        assert limit - heap >= min(limit // 2, 64)
        assert heap * 4 <= limit * 3
        previous = heap


def test_java_heap_uses_effective_language_and_testcase_limits(tmp_path: Path):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate")
    job = {"submission": {"language": "java8"}, "problem": {"memory_limit_mb": 256}}
    limit = executor._testcase_memory_limit_mb(job, {})
    assert limit == 528
    assert "-Xmx396m" in executor._command_with_runtime_limits(["java", "Main"], limit)
    job["problem"]["language_resource_limits"] = {"java8": {"memory_limit_mb": 1024}}
    limit = executor._testcase_memory_limit_mb(job, {})
    assert "-Xmx768m" in executor._command_with_runtime_limits(["java", "Main"], limit)
    limit = executor._testcase_memory_limit_mb(job, {"memory_limit_mb_override": 128})
    assert "-Xmx64m" in executor._command_with_runtime_limits(["java", "Main"], limit)
    assert executor._command_with_runtime_limits(["python3", "main.py"], 1024) == ["python3", "main.py"]


def test_isolate_mounts_java_symlink_chain(tmp_path: Path):
    executor = JudgeExecutor(tmp_path, sandbox_mode="isolate")
    args = executor._isolate_system_dir_args(["/usr/bin/java", "-version"])

    assert "--dir=/usr=/usr" in args
    if Path("/etc/alternatives").exists():
        assert "--dir=/etc/alternatives=/etc/alternatives" in args


@pytest.mark.parametrize('language,filename,compiler,interpreter', [
    ('pypy3','Main.py','pypy3','pypy3'),
    ('kotlin','Main.kt','kotlinc-jvm','java'),
])
def test_zoj_languages_compile_before_running(tmp_path,monkeypatch,language,filename,compiler,interpreter):
    executor=JudgeExecutor(work_root=tmp_path)
    calls=[]
    def compile_command(command,cwd, **kwargs):
        calls.append(command)
        (cwd/"__pycache__").mkdir(exist_ok=True)
        (cwd/"__pycache__/Main.test.pyc").write_bytes(b"test compiler output")
        return subprocess.CompletedProcess(command,0,'','')
    monkeypatch.setattr(executor,'_run_compiler',compile_command)
    command=executor._prepare_command(tmp_path,language,'code')
    assert (tmp_path/filename).read_text()=='code'
    assert Path(calls[0][0]).name==compiler
    assert Path(command[0]).name==interpreter
    if language=='kotlin':
        runtime=executor._command_with_runtime_limits(command,256)
        assert '-jar' in runtime and '-Xss512m' in runtime and '-Xmx192m' in runtime and '-Xms32m' in runtime
        assert executor._language_adjusted_time_limit_ms(language,1000)==3000
        assert executor._language_adjusted_memory_limit_mb(language,256)==528


@pytest.mark.parametrize('interpreter',['/usr/local/bin/pypy3','/usr/local/lib/zoj-jdk/bin/java'])
def test_zoj_runtime_memory_failures_are_mle(tmp_path,interpreter):
    executor=JudgeExecutor(work_root=tmp_path)
    message='MemoryError\n' if interpreter.endswith('pypy3') else 'Could not reserve enough space for object heap'
    assert executor._is_memory_limit_result(subprocess.CompletedProcess([interpreter],1,'',message))
    assert not executor._is_memory_limit_result(subprocess.CompletedProcess([interpreter],1,'','Unrelated exception'))

# The host interpreter/compiler only exercises verdict semantics here.
# Exact catalog toolchains are exercised by the isolated staging harness.
pytestmark = [pytest.mark.usefixtures("host_runtime_for_verdict_semantics"),
              pytest.mark.usefixtures("simulated_taskfs")]



def test_isolate_private_stdio_can_reopen_own_proc_fds_and_cleanup(tmp_path,monkeypatch):
    import os
    import stat
    executor=JudgeExecutor(tmp_path,sandbox_mode="isolate")
    descriptors=[]
    def isolate(command,**kwargs):
        if "--run" in command:
            for stream,mode in [("stdin",0o444),("stdout",0o666),("stderr",0o666)]:
                descriptor=kwargs[stream].fileno();descriptors.append(descriptor)
                metadata=os.fstat(descriptor)
                assert stat.S_ISREG(metadata.st_mode) and metadata.st_nlink==0
                assert stat.S_IMODE(metadata.st_mode)==mode
            # Node/TypeScript BOJ examples reopen /dev/stdin and /dev/stdout,
            # which resolve to these private anonymous descriptors in Isolate.
            with open(f"/proc/self/fd/{kwargs['stdin'].fileno()}","rb") as source:
                assert source.read()==b"19 23\n"
            with open(f"/proc/self/fd/{kwargs['stdout'].fileno()}","wb") as output:
                output.write(b"42\n")
            with open(f"/proc/self/fd/{kwargs['stderr'].fileno()}","wb") as error:
                error.write(b"bounded diagnostic")
            meta_path=next(value.split("=",1)[1] for value in command if value.startswith("--meta="))
            Path(meta_path).write_text("time:0.001\ntime-wall:0.002\nexitcode:0\n")
        return subprocess.CompletedProcess(command,0,"","")
    monkeypatch.setattr("app.executor.subprocess.run",isolate)
    result=executor._run_isolate_box(["fixture"],tmp_path,1.0,"19 23\n",tmp_path,128,0)
    assert result.returncode==0 and result.stdout=="42\n" and result.stderr=="bounded diagnostic"
    for descriptor in descriptors:
        with pytest.raises(OSError):os.fstat(descriptor)


@pytest.mark.parametrize("missing_binary",[False,True])
def test_compiler_sandbox_setup_failure_is_infrastructure_error(tmp_path,monkeypatch,missing_binary):
    executor=JudgeExecutor(tmp_path,sandbox_mode="isolate")
    def isolate(command,**kwargs):
        if "--init" in command:
            if missing_binary:raise FileNotFoundError("synthetic missing isolate")
            return subprocess.CompletedProcess(command,2,"","synthetic init failure")
        return subprocess.CompletedProcess(command,0,"","")
    monkeypatch.setattr("app.executor.subprocess.run",isolate)
    result=executor._prepare_command(tmp_path,"cpp17","int main(){}")
    assert isinstance(result,ExecutionResult)
    assert result.status=="system_error"
    assert "isolate:" in result.message


@pytest.mark.parametrize(("returncode","message"),[(124,"time limit exceeded"),(137,"memory limit exceeded"),(1,"syntax error")])
def test_compiler_resource_and_source_failures_remain_compile_errors(tmp_path,monkeypatch,returncode,message):
    executor=JudgeExecutor(tmp_path,sandbox_mode="isolate")
    monkeypatch.setattr(executor,"_run_compiler",lambda *a,**k:subprocess.CompletedProcess(a[0],returncode,"",message))
    result=executor._prepare_command(tmp_path,"cpp17","int main(){}")
    assert result.status=="compile_error" and message in result.message


@pytest.mark.parametrize("capture", [True, False])
def test_private_case_log_preserves_raw_output_and_early_stop(tmp_path, capture):
    import base64
    executor = JudgeExecutor(tmp_path, sandbox_mode="local")
    result = executor.judge(versioned({
        "judge_job_id": "private-ops",
        "operator_capture": capture,
        "submission": {"submission_id": "one", "language": "python313", "source_code": "print('  '+input())"},
        "testcases": [{"display_order": i, "input_text": str(i)+"\n", "output_text": "  1\n"}
                      for i in range(1, 4)],
    }))
    assert result.status == "wrong_answer" and result.failed_testcase_order == 2
    assert result.testcase_results is None
    if capture:
        assert [(x["index"], x["verdict"]) for x in result.operator_cases] == [(2,"wrong_answer")]
        assert base64.b64decode(result.operator_cases[0]["out"]["data"]) == b"  2\n"
    else:
        assert result.operator_cases is None


def test_full_suite_only_captures_failed_cases(tmp_path):
    executor = JudgeExecutor(tmp_path, sandbox_mode="local", testcase_parallelism=2)
    result = executor.judge(versioned({
        "judge_job_id": "operator-ioi",
        "operator_capture": True, "collect_all_results": True, "scoring_mode":"ioi",
        "submission": {"submission_id": "one", "language": "python313", "source_code": "print(input())"},
        "testcases": [{"display_order": i, "input_text": str(i)+"\n", "output_text": "1\n"}
                      for i in range(1,4)],
    }))
    assert [case["index"] for case in result.testcase_results] == [1, 2, 3]
    assert [case["index"] for case in result.operator_cases] == [2, 3]
