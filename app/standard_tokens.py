"""Positive-only shortcut for one pinned testlib wcmp build input pair."""
from hashlib import sha256
import re

WCMP = "81b8c97b755ff7e6331c212a054ab7d1a2378cc65786a0439f78e379c60e9fec"
TESTLIB = "bb323e3c89285214966076e0d23d5a295c5f6126da7ff198c1276ddb95ecb1a0"
MAX_BYTES = 64 * 1024
TEXT = re.compile(rb"[\x20-\x7e\t\r\n]+")


def trusted(language, name, inputs):
    if language not in ("cpp17", "cpp20", "cpp23") or name not in ("std-wcmp.cpp", "wcmp.cpp"):
        return False
    files = dict(inputs)
    return (len(files) == len(inputs) and files.get(name) == WCMP and files.get("testlib.h") == TESTLIB
            and all(path in (name, "testlib.h") or re.fullmatch(r"[-\w.]+\.(?:in|out|json|ans|txt)", path)
                    for path in files))


def local_build(language, name, content, resources):
    if len(content) > MAX_BYTES or sha256(content).hexdigest() != WCMP:
        return False
    return trusted(language, name, [(name, WCMP)] + [
        (key, sha256(data).hexdigest() if key == "testlib.h" else None) for key, data in resources])


def prepared_build(spec, manifest):
    # extract_checker already verified every archive entry against the manifest.
    inputs = [(item["name"], item["sha256"]) for item in spec["inputs"]]
    original = [(item["path"], item["sha256"]) for item in manifest["files"] if item["path"] != "checker"]
    return (any(item["path"] == "checker" and item["executable"] and item["size"] > 0
                for item in manifest["files"])
            and trusted(spec["language"], spec["source_name"], inputs)
            and sorted(original) == sorted(inputs))


def tokens(text):
    if not text or len(text) > MAX_BYTES or not text.isascii():
        return None
    data = text.encode("ascii")
    return (data.split() or None) if TEXT.fullmatch(data) else None


def matches(expected, snapshot, cancelled):
    if not expected or not 0 < snapshot.size_bytes <= MAX_BYTES:
        return False
    data = snapshot.read_at(0, snapshot.size_bytes, cancelled=cancelled)
    return bool(len(data) == snapshot.size_bytes and TEXT.fullmatch(data) and data.split() == expected)
