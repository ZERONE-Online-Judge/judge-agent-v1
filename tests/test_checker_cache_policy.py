import fcntl
import os
from pathlib import Path
from app.checker_cache import CheckerCache


def entry(root, n, size=10, age=0):
    folder = root/f'{n:064x}'
    folder.mkdir(parents=True)
    (folder/'checker').write_bytes(b'x'*size)
    (folder/'.compile.lock').touch()
    os.utime(folder, (age, age))
    return folder


def test_prune_enforces_bytes_count_idle_and_preserves_unowned_paths(tmp_path):
    old = entry(tmp_path,1,age=50)
    second = entry(tmp_path,2,age=95)
    newest = entry(tmp_path,3,age=99)
    unowned = tmp_path/'not-a-cache-key';unowned.mkdir()
    target = tmp_path.parent/'private-target';target.mkdir(exist_ok=True)
    symlink = tmp_path/f'{4:064x}';symlink.symlink_to(target,target_is_directory=True)
    CheckerCache(tmp_path,max_bytes=10,max_entries=1,idle_seconds=20).prune(now=100)
    assert not old.exists() and not second.exists() and newest.exists()
    assert unowned.exists() and symlink.is_symlink() and target.exists()


def test_shared_copy_lease_prevents_gc_unlink_race(tmp_path):
    folder = entry(tmp_path,1)
    cache = CheckerCache(tmp_path,idle_seconds=1)
    with cache.lease():
        cache.prune(now=100)
        assert (folder/'checker').read_bytes() == b'x'*10
    cache.prune(now=100)
    assert not folder.exists()


def test_prune_skips_locked_build_and_refreshes_hit_age(tmp_path):
    building = entry(tmp_path,1)
    hit = entry(tmp_path,2)
    cache = CheckerCache(tmp_path,idle_seconds=1)
    cache.touch(hit)
    with (building/'.compile.lock').open('a+b') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        cache.prune()
        assert building.exists() and hit.exists()
    cache.prune()
    assert not building.exists() and hit.exists()


def test_abandoned_build_is_owned_and_bounded_but_external_symlink_is_untouched(tmp_path):
    folder = tmp_path/f'{9:064x}';folder.mkdir()
    (folder/'.compile.lock').touch()
    build = folder/'.build-crash';build.mkdir()
    (build/'partial').write_bytes(b'x'*100)
    outside = tmp_path.parent/'outside-cache-build';outside.mkdir(exist_ok=True)
    (outside/'keep').write_text('keep')
    (build/'escape').symlink_to(outside,target_is_directory=True)
    os.utime(folder,(0,0))
    CheckerCache(tmp_path,max_bytes=10).prune(now=100)
    assert not folder.exists()
    assert (outside/'keep').read_text() == 'keep'
