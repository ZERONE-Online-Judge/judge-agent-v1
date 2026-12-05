"""Private Go GOCACHEPROG storage without cross-sandbox inode locks.

Go 1.25's official JSON cache protocol; compiler/run argv stay unchanged.
Each helper owns a new directory below the job's already-private GOCACHE.
No shared cache, network, locks or Isolate syscall exceptions are needed.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

MAX_BODY_BYTES = 128 * 1024**2


def message(stream, limit):
    while True:
        line = stream.readline(limit + 1)
        if not line:
            return None
        if len(line) > limit:
            raise ValueError("Go cache message exceeds its limit")
        if line.strip():
            return json.loads(line)


def identifier(value):
    if not isinstance(value, str):
        raise ValueError("Invalid Go cache identity")
    decoded = base64.b64decode(value, validate=True)
    if len(decoded) != 32:
        raise ValueError("Invalid Go cache identity")
    return decoded


def serve(source, target, root):
    root = Path(root)
    if not root.is_absolute():
        raise ValueError("Go cache must be an absolute private job path")
    root.mkdir(parents=True, exist_ok=True)
    # Separate compiler invocations never share writable inode state.
    directory = Path(tempfile.mkdtemp(prefix="zoj-cache-prog-", dir=root))
    entries = {}
    def respond(value):
        target.write(json.dumps(value, separators=(",", ":")) + "\n")
        target.flush()
    respond({"ID": 0, "KnownCommands": ["get", "put", "close"]})
    while (request := message(source, 8192)) is not None:
        if not isinstance(request, dict) or type(request.get("ID")) is not int:
            raise ValueError("Invalid Go cache request")
        number, command = request["ID"], request.get("Command")
        try:
            if command == "close":
                respond({"ID": number})
                break
            action = identifier(request.get("ActionID"))
            if command == "get":
                value = entries.get(action)
                respond({"ID": number, **(value or {"Miss": True})})
                continue
            if command != "put":
                raise ValueError("Unknown Go cache command")
            output = identifier(request.get("OutputID"))
            size = request.get("BodySize", 0)
            if type(size) is not int or not 0 <= size <= MAX_BODY_BYTES:
                raise ValueError("Invalid Go cache body size")
            encoded = message(source, ((size + 2)//3)*4 + 16) if size else ""
            if not isinstance(encoded, str):
                raise ValueError("Invalid Go cache body")
            content = base64.b64decode(encoded, validate=True)
            if len(content) != size or hashlib.sha256(content).digest() != output:
                raise ValueError("Go cache content checksum mismatch")
            path = directory/output.hex()
            temporary = directory/(output.hex()+".tmp")
            temporary.write_bytes(content)
            temporary.replace(path)
            entries[action] = {"OutputID": request["OutputID"], "Size": size, "DiskPath": str(path)}
            respond({"ID": number, "DiskPath": str(path)})
        except (ValueError, OSError) as error:
            # Never turn a failed cache write into a false successful hit.
            respond({"ID": number, "Err": str(error)})


if __name__ == "__main__":
    serve(sys.stdin.buffer, sys.stdout, os.environ["GOCACHE"])
