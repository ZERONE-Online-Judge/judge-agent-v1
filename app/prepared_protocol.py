"""Versioned identities for compiled checkers and disk-backed judge bundles.

Only file identities enter these manifests, never decoded test contents.
The agent carries the same protocol helpers (with its catalog import).
"""
import hashlib
import json
import re

from .judge_catalog import CATALOG_DIGEST, CATALOG_ID, profile_for_language, runtime_profile_id

CHECKER_PROTOCOL = "judge-checker-build-v1"
BUNDLE_PROTOCOL = "judge-disk-bundle-v1"
CHECKER_FORMAT = "zoj-compiled-checker-v1"
BUNDLE_FORMAT = "zoj-judge-disk-bundle-v1"
MAX_MEMBER = 128 * 1024**2
MAX_CHECKER_BYTES = 640 * 1024**2
MAX_BUNDLE_BYTES = 8 * 1024**3
MAX_ENTRIES = 25000
MAX_MANIFEST = 8 * 1024**2
HASH = re.compile(r"^[a-f0-9]{64}$")


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def identity(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def safe_name(value):
    return (isinstance(value, str) and 0 < len(value) <= 255
            and value not in {".", ".."} and not any(c in value for c in "/\\\x00")
            and not any(ord(c) < 32 for c in value))


def artifact_hash(value):
    if not isinstance(value, str):
        return None
    # During execution URLs are replaced by a job/lease-scoped Core download.
    checksum = value.removeprefix("artifact://") if value.startswith("artifact://") else value.split("?", 1)[0].rsplit("/", 1)[-1]
    return checksum if HASH.fullmatch(checksum) else None


def checker_spec(assignment):
    if assignment.get("reference_output"):
        return None
    files = assignment.get("package_files") or []
    checkers = [f for f in files if f.get("role") == "checker"]
    if not checkers:
        return None
    checker = checkers[-1]
    language = checker.get("source_language")
    profile = profile_for_language(language)
    if checker.get("runtime_profile_id") != runtime_profile_id(language):
        raise ValueError("checker runtime differs")
    inputs = []
    for item in [f for f in files if f.get("role") == "package-resource"] + [checker]:
        name = item.get("original_filename") or item.get("name")
        checksum = item.get("sha256") or artifact_hash(item.get("url"))
        if not safe_name(name) or not isinstance(checksum, str) or not HASH.fullmatch(checksum):
            return None
        inputs.append({"name": name, "sha256": checksum, "role": item["role"]})
    return {"format": CHECKER_FORMAT, "catalog_id": CATALOG_ID, "catalog_digest": CATALOG_DIGEST,
            "build_abi": "linux-x86_64-compiler-v1", "runtime_profile_id": runtime_profile_id(language),
            "language": language, "source_name": inputs[-1]["name"], "inputs": inputs,
            "compiler_profile_hash": identity(profile)}


def file_hashes(assignment):
    values = set()
    for case in assignment.get("testcases") or []:
        for field in ("input", "output"):
            if case.get(field + "_url"):
                checksum = artifact_hash(case[field + "_url"])
                if checksum:
                    if case.get(field + "_sha256") not in (None, checksum):
                        raise ValueError("testcase checksum differs")
                    values.add(checksum)
    for item in assignment.get("package_files") or []:
        if item.get("url"):
            checksum = artifact_hash(item["url"])
            if checksum:
                if item.get("sha256") not in (None, checksum):
                    raise ValueError("resource checksum differs")
                values.add(checksum)
    compiled = assignment.get("compiled_checker")
    if compiled:
        values.add(compiled["sha256"])
    return sorted(values)


def bundle_spec(assignment, checker_key=None):
    return {"format": BUNDLE_FORMAT, "catalog_digest": CATALOG_DIGEST,
            "files": file_hashes(assignment), "checker_key": checker_key}


def checker_manifest(path, spec):
    import stat
    import zipfile
    from pathlib import PurePosixPath
    from .zip_safety import preflight_zip
    with open(path,'rb') as source:
        preflight_zip(source,max_entries=MAX_ENTRIES+1,max_directory_bytes=(MAX_ENTRIES+1)*1024)
    with zipfile.ZipFile(path) as archive:
        if archive.getinfo('manifest.json').file_size>MAX_MANIFEST:raise ValueError('checker manifest exceeds limit')
        value=json.loads(archive.read('manifest.json'))
        if value.get('format')!=CHECKER_FORMAT or value.get('spec')!=spec or value.get('key')!=identity(spec):
            raise ValueError('checker identity differs')
        files=value.get('files',[])
        if type(files) is not list or len(files)>MAX_ENTRIES:raise ValueError('checker file count exceeds limit')
        if len({f['path'] for f in files})!=len(files):raise ValueError('duplicate checker file')
        infos={f.filename:f for f in archive.infolist()}
        if set(infos)!={'manifest.json',*('files/'+f['path']for f in files)}:raise ValueError('checker file list differs')
        total=0
        for f in files:
            name=PurePosixPath(f['path']);info=infos['files/'+f['path']]
            if name.is_absolute() or str(name)!=f['path'] or any(p in {'.','..'}or'\\'in p or'\x00'in p for p in name.parts):raise ValueError('unsafe checker path')
            if (stat.S_IFMT(info.external_attr>>16)not in{0,stat.S_IFREG}or info.flag_bits&1
                or info.compress_type not in {zipfile.ZIP_STORED,zipfile.ZIP_DEFLATED}
                or type(f['size'])is not int or not 0<=f['size']<=MAX_MEMBER or f['size']!=info.file_size
                or type(f['executable'])is not bool or not HASH.fullmatch(f['sha256'])):raise ValueError('invalid checker file')
            total+=f['size']
        if total>MAX_CHECKER_BYTES:raise ValueError('checker package exceeds limit')
        if value.get('source_name')!=spec['source_name'] and not spec['language'].startswith('java'):
            raise ValueError('checker source name differs')
        if not safe_name(value.get('source_name'))or not re.fullmatch(r'[A-Za-z0-9_.-]+',value.get('entrypoint','')):raise ValueError('invalid checker launcher')
        return value


def extract_checker(path, destination, spec, cancelled=lambda:None):
    import zipfile
    from pathlib import Path
    value=checker_manifest(path,spec)
    # Match compiler output permissions: Isolate executes as a different UID.
    # The outer job/cache remains private and the staged input is read-only.
    destination=Path(destination);destination.mkdir(mode=0o755,exist_ok=True)
    with zipfile.ZipFile(path)as archive:
        for f in value['files']:
            target=destination/f['path'];target.parent.mkdir(mode=0o755,parents=True,exist_ok=True)
            digest=hashlib.sha256()
            with archive.open('files/'+f['path'])as incoming,target.open('xb')as out:
                while block:=incoming.read(1024**2):cancelled();digest.update(block);out.write(block)
            if digest.hexdigest()!=f['sha256']or target.stat().st_size!=f['size']:raise ValueError('checker file checksum differs')
            target.chmod(0o755 if f['executable']else 0o644)
    return value
