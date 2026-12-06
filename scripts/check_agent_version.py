"""Require a newer agent release for runtime changes, without importing code.

Reads the current worktree and an explicit Git base commit. This also supports
the first migration from the old literal Settings.agent_version field.
"""
import argparse
import ast
import json
from pathlib import Path
import re
import subprocess
import sys


RUNTIME_DIRECTORIES = ("app/", "runtime-build/", "editor-runtime/", "deploy/")
DOCUMENT_SUFFIXES = {".md", ".rst"}
SEMVER = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
)


class VersionCheckError(ValueError):
    pass


def version_precedence(value):
    """Return SemVer 2.0 precedence; build metadata cannot count as a bump."""
    match = SEMVER.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise VersionCheckError("Agent version must be a valid semantic version")
    prerelease = match.group(4)
    identifiers = prerelease.split(".") if prerelease is not None else []
    if any(part.isdigit() and len(part) > 1 and part.startswith("0") for part in identifiers):
        raise VersionCheckError("Numeric prerelease identifiers must not have leading zeroes")
    return (*map(int, match.group(1, 2, 3)), prerelease is None,
            tuple((0, int(part)) if part.isdigit() else (1, part) for part in identifiers))


def parse_tree(source):
    try:
        return ast.parse(source)
    except (SyntaxError, UnicodeError) as error:
        raise VersionCheckError("Agent version source is not valid Python") from error


def assignments(nodes, name):
    values = []
    for node in nodes:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
            values.append(node.value)
        elif isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == name for target in node.targets):
            values.append(node.value)
    if len(values) != 1:
        raise VersionCheckError("Agent version must have exactly one assignment")
    return values[0]


def canonical_version(source):
    value = assignments(parse_tree(source).body, "AGENT_VERSION")
    if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
        raise VersionCheckError("AGENT_VERSION must be a literal semantic version")
    version_precedence(value.value)
    return value.value


def settings_version_value(source):
    tree = parse_tree(source)
    classes = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Settings"]
    if len(classes) != 1:
        raise VersionCheckError("Settings class must be unambiguous")
    return tree, assignments(classes[0].body, "agent_version")


def legacy_version(source):
    _, value = settings_version_value(source)
    if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
        raise VersionCheckError("Base Settings.agent_version must be a literal semantic version")
    version_precedence(value.value)
    return value.value


def validate_settings_binding(source):
    tree, value = settings_version_value(source)
    imported = any(isinstance(node, ast.ImportFrom) and node.module == "app.version" and node.level == 0
                   and any(alias.name == "AGENT_VERSION" and alias.asname is None for alias in node.names)
                   for node in tree.body)
    reassigned = any(isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
                     and node.id == "AGENT_VERSION" for node in ast.walk(tree))
    if not imported or reassigned or not isinstance(value, ast.Name) or value.id != "AGENT_VERSION":
        raise VersionCheckError("Settings.agent_version must use app.version.AGENT_VERSION")


def is_runtime_path(path):
    item = Path(path)
    if (item.suffix.lower() in DOCUMENT_SUFFIXES
            or any(part in {"tests", "__tests__"} for part in item.parts)
            or item.name.startswith("test_") and item.suffix == ".py"):
        return False
    root_dependency = (len(item.parts) == 1 and (
        item.name in {"pyproject.toml", "poetry.lock", "uv.lock", "Pipfile", "Pipfile.lock"}
        or item.name.startswith("requirements") and item.suffix in {".txt", ".in"}
    ))
    return (path in {"Dockerfile", ".dockerignore"} or path.startswith(RUNTIME_DIRECTORIES)
            or item.name.endswith(".Dockerfile") or root_dependency)


def git(root, *args, check=True):
    process = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    if check and process.returncode:
        raise VersionCheckError("Cannot resolve the Git base or inspect release changes")
    return process


def base_file(root, commit, path):
    if git(root, "cat-file", "-e", commit + ":" + path, check=False).returncode:
        return None
    return git(root, "show", commit + ":" + path).stdout


def current_version(root):
    root = Path(root)
    value = canonical_version((root / "app/version.py").read_bytes())
    validate_settings_binding((root / "app/settings.py").read_bytes())
    return value


def check_release(root, base_ref):
    root = Path(root).resolve()
    commit = git(root, "rev-parse", "--verify", "--end-of-options", base_ref + "^{commit}").stdout.decode().strip()
    current = current_version(root)
    source = base_file(root, commit, "app/version.py")
    if source is not None:
        previous = canonical_version(source)
    else:
        source = base_file(root, commit, "app/settings.py")
        if source is None:
            raise VersionCheckError("Base commit has no known agent version source")
        previous = legacy_version(source)
    changed = git(root, "diff", "--name-only", "--no-renames", "-z", commit, "--").stdout
    changed += git(root, "ls-files", "--others", "--exclude-standard", "-z").stdout
    runtime_paths = sorted({path.decode("utf-8", "surrogateescape") for path in changed.split(b"\0")
                            if path and is_runtime_path(path.decode("utf-8", "surrogateescape"))})
    if runtime_paths and version_precedence(current) <= version_precedence(previous):
        raise VersionCheckError(
            f"Runtime changes require an agent version newer than {previous}; found {current}"
        )
    return {"base_commit": commit, "base_version": previous, "agent_version": current,
            "runtime_changed": bool(runtime_paths), "runtime_paths": runtime_paths}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--base-ref", help="Previous push or pull-request base commit")
    mode.add_argument("--validate-only", action="store_true", help="Validate an initial install without a prior release")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    try:
        result = ({"agent_version": current_version(args.root), "format_validated": True}
                  if args.validate_only else check_release(args.root, args.base_ref))
    except (VersionCheckError, OSError) as error:
        parser.exit(1, f"Agent release version check failed: {error}\n")
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
