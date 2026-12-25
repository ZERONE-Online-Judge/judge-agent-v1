"""Bounded, final-attempt-only samples for the private operations channel."""

import base64

LIMIT = 64 * 1024


class Stream:
    def __init__(self):
        self.prefix = bytearray()
        self.size = 0

    def write(self, data):
        self.prefix.extend(data[: LIMIT - len(self.prefix)])
        self.size += len(data)


def record_streams(case, process, dialogue=None):
    if dialogue is not None:
        outgoing, incoming = dialogue
        case["_operator_io"] = {"out": outgoing, "in": incoming}
    else:
        data = getattr(process, "stdout_prefix", None)
        if data is None:
            data = (process.stdout or "").encode("utf-8", "surrogateescape")
        output = Stream()
        output.write(data)
        output.size = getattr(process, "stdout_size", None) or len(data)
        case["_operator_io"] = {"out": output}


class CaseLog:
    def __init__(self, total):
        self.total = total
        self.remaining = 512 * 1024
        self.cases = []

    def finalize(self, case, run, milliseconds):
        result = run.result
        streams = case.pop("_operator_io", {})
        if result.status == "accepted":
            return
        row = {
            "index": run.order,
            "verdict": result.status,
            "runtime_ms": result.runtime_ms,
            "memory_kb": result.memory_kb,
            "attempts": run.attempts,
        }
        if result.message:
            row["detail"] = result.message.split("\n[input_storage_key]", 1)[0].split(
                "\n[source_sha256]", 1
            )[0][:512]
        if run.timing:
            row.update(
                timeout_origin=run.timing.timeout_origin,
                cpu_runtime_ms=milliseconds(run.timing.cpu_seconds),
                wall_runtime_ms=milliseconds(run.timing.wall_seconds),
                cpu_limit_ms=milliseconds(run.timing.cpu_limit_seconds),
                wall_limit_ms=milliseconds(run.timing.wall_limit_seconds),
            )
        # Keep a small preview for later cases and for both sides of a dialogue.
        reserve = min(512, (128 * 1024) // self.total)
        for index, (key, stream) in enumerate(streams.items()):
            left = (self.total - len(self.cases) - 1) * 2 + len(streams) - index - 1
            available = max(0, self.remaining - left * reserve)
            data = stream.prefix[:available]
            self.remaining -= len(data)
            row[key] = {"size": stream.size, "data": base64.b64encode(data).decode("ascii")}
        self.cases.append(row)
