"""Generated-file limits produce valid resource results, never supervisor exits."""
import ast
import base64
import errno
import os
from pathlib import Path
import stat

import pytest

from app.editor_protocol import compiler_artifact_allowed, compiler_artifact_budget, validate_result


def functions():
    tree = ast.parse((Path(__file__).resolve().parents[1] / 'editor-runtime/execute.py').read_text())
    names = {'ArtifactBudgetError', 'execution_directory', 'artifact_directory', 'artifact_root',
             'artifact_parts', 'artifact_bytes', 'artifact_candidates', 'set_execution_ownership',
             'collect_artifacts', 'retain_artifacts', 'encoded'}
    body = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names]
    namespace = {'base64': base64, 'stat': stat, 'os': os, 'errno': errno, 'Path': Path,
                 'compiler_artifact_allowed': compiler_artifact_allowed,
                 'compiler_artifact_budget': compiler_artifact_budget}
    exec(compile(ast.Module(body=body, type_ignores=[]), '<actual-supervisor-functions>', 'exec'), namespace)
    return namespace


def result():
    return {'status': 'ok', 'exit_code': 0, 'stderr': '', 'output_base64': ''}


def limits(language='cpp17', export_files=None):
    return {'compile_language': language, 'export_files': export_files or [], 'output_bytes': 128 * 1024**2}


class OSProxy:
    def __getattr__(self, name):
        return getattr(os, name)


def test_exact_32m_compiler_file_is_returned_without_truncation(tmp_path):
    with (tmp_path / 'program').open('wb') as output:
        output.truncate(32 * 1024**2)
    value = functions()['retain_artifacts'](result(), tmp_path, limits())
    assert value['status'] == 'ok'
    assert len(base64.b64decode(value['artifacts']['program'])) == 32 * 1024**2
    validate_result(value, limits())


def test_oversized_compiler_file_is_a_valid_output_limit_result(tmp_path):
    with (tmp_path / 'program').open('wb') as output:
        output.truncate(32 * 1024**2 + 1)
    namespace = functions()
    class NoReads(OSProxy):
        def read(self, *_):
            raise AssertionError('Oversize artifact read')
    namespace['os'] = NoReads()
    value = namespace['retain_artifacts'](result(), tmp_path, limits())
    assert value['status'] == 'output-limit' and value['exit_code'] != 0 and value['artifacts'] == {}
    validate_result(value, limits())


def test_many_small_java_classes_reject_cleanly_before_protocol_failure(tmp_path):
    for number in range(2001):
        (tmp_path / ('A' + str(number) + '.class')).touch()
    value = functions()['retain_artifacts'](result(), tmp_path, limits('java21'))
    assert value['status'] == 'output-limit' and value['artifacts'] == {}
    validate_result(value, limits('java21'))


def test_directory_aggregate_limit_and_export_budget_are_enforced(tmp_path):
    published = tmp_path / 'published'
    published.mkdir()
    for number in range(5):
        with (published / ('A' + str(number) + '.dll')).open('wb') as output:
            output.truncate(32 * 1024**2)
    namespace = functions()
    value = namespace['retain_artifacts'](result(), tmp_path, limits('csharp'))
    assert value['status'] == 'output-limit' and value['artifacts'] == {}
    validate_result(value, limits('csharp'))


def test_export_file_is_not_silently_truncated(tmp_path):
    with (tmp_path / 'report.pdf').open('wb') as output:
        output.truncate(16 * 1024**2 + 1)
    config = limits(None, ['report.pdf'])
    value = functions()['retain_artifacts'](result(), tmp_path, config)
    assert value['status'] == 'output-limit' and value['artifacts'] == {}
    validate_result(value, config)


def test_compiler_symlink_is_rejected_without_exporting_its_target(tmp_path):
    (tmp_path / 'private').write_text('owned synthetic secret')
    (tmp_path / 'program').symlink_to(tmp_path / 'private')
    value = functions()['retain_artifacts'](result(), tmp_path, limits())
    assert value['status'] == 'output-limit' and value['artifacts'] == {}
    validate_result(value, limits())


def test_interactive_exports_keep_actor_input_private(tmp_path):
    solution = tmp_path / 'solution'
    actor = tmp_path / 'interactor'
    solution.mkdir()
    actor.mkdir()
    (solution / 'report.txt').write_bytes(b'solution output')
    (actor / 'report.txt').write_bytes(b'private actor output')
    (actor / 'input').write_bytes(b'private testcase')
    config = {**limits(None, ['report.txt', 'input']), 'interactive': True}
    namespace = functions()
    directory = namespace['execution_directory'](tmp_path, config)
    value = namespace['retain_artifacts'](result(), directory, config)
    assert value['status'] == 'ok'
    assert value['artifacts'] == {'report.txt': base64.b64encode(b'solution output').decode()}
    validate_result(value, config)


def test_normal_exports_keep_the_existing_run_directory(tmp_path):
    run = tmp_path / 'run'
    run.mkdir()
    (run / 'report.txt').write_bytes(b'normal output')
    config = limits(None, ['report.txt'])
    namespace = functions()
    value = namespace['retain_artifacts'](result(), namespace['execution_directory'](tmp_path, config), config)
    assert value['artifacts'] == {'report.txt': base64.b64encode(b'normal output').decode()}
    validate_result(value, config)


def test_interactive_export_rejects_private_actor_ancestor_symlink(tmp_path):
    solution = tmp_path / 'solution'
    actor = tmp_path / 'interactor'
    solution.mkdir()
    actor.mkdir()
    (actor / 'input').write_bytes(b'private actor testcase must not be exported')
    (solution / 'bridge').symlink_to(actor, target_is_directory=True)
    config = {**limits(None, ['bridge/input']), 'interactive': True}
    value = functions()['retain_artifacts'](result(), solution, config)
    assert value['status'] == 'output-limit' and value['artifacts'] == {}
    validate_result(value, config)


def test_regular_nested_solution_export_and_missing_optional_file(tmp_path):
    (tmp_path / 'reports').mkdir()
    (tmp_path / 'reports' / 'result.txt').write_bytes(b'public solution output')
    config = limits(None, ['reports/result.txt', 'reports/missing.txt'])
    value = functions()['retain_artifacts'](result(), tmp_path, config)
    assert value['artifacts'] == {'reports/result.txt': base64.b64encode(b'public solution output').decode()}
    validate_result(value, config)


@pytest.mark.parametrize('root_link', [True, False])
def test_artifact_root_and_its_ancestors_cannot_be_symlinks(tmp_path, root_link):
    real = tmp_path / 'real'
    (real / 'solution').mkdir(parents=True)
    (real / 'solution' / 'report.txt').write_bytes(b'outside root')
    alias = tmp_path / 'alias'
    alias.symlink_to(real / 'solution' if root_link else real, target_is_directory=True)
    directory = alias if root_link else alias / 'solution'
    config = limits(None, ['report.txt'])
    value = functions()['retain_artifacts'](result(), directory, config)
    assert value['status'] == 'output-limit' and value['artifacts'] == {}
    validate_result(value, config)


def test_directory_swap_cannot_redirect_open_handle_to_actor(tmp_path):
    solution = tmp_path / 'solution'
    bridge = solution / 'bridge'
    actor = tmp_path / 'interactor'
    bridge.mkdir(parents=True)
    actor.mkdir()
    (bridge / 'input').write_bytes(b'public output')
    (actor / 'input').write_bytes(b'private actor input')
    class DirectorySwap(OSProxy):
        swapped = False
        def open(self, name, flags, *args, **kwargs):
            if name == 'input' and not self.swapped:
                bridge.rename(solution / 'old-public-directory')
                bridge.symlink_to(actor, target_is_directory=True)
                self.swapped = True
            return os.open(name, flags, *args, **kwargs)
    namespace = functions()
    proxy = DirectorySwap()
    namespace['os'] = proxy
    config = limits(None, ['bridge/input'])
    value = namespace['retain_artifacts'](result(), solution, config)
    assert proxy.swapped
    assert value['status'] == 'ok'
    assert base64.b64decode(value['artifacts']['bridge/input']) == b'public output'
    validate_result(value, config)


def test_leaf_swap_to_actor_is_rejected_without_reading_actor(tmp_path):
    solution = tmp_path / 'solution'
    actor = tmp_path / 'interactor'
    solution.mkdir()
    actor.mkdir()
    report = solution / 'report.txt'
    report.write_bytes(b'public output')
    (actor / 'input').write_bytes(b'private actor input')
    class LeafSwap(OSProxy):
        def open(self, name, flags, *args, **kwargs):
            if name == 'report.txt':
                report.unlink()
                report.symlink_to(actor / 'input')
            return os.open(name, flags, *args, **kwargs)
        def read(self, *_):
            raise AssertionError('Private actor bytes must not be read')
    namespace = functions()
    namespace['os'] = LeafSwap()
    config = limits(None, ['report.txt'])
    value = namespace['retain_artifacts'](result(), solution, config)
    assert value['status'] == 'output-limit' and value['artifacts'] == {}
    validate_result(value, config)


def test_growth_after_fstat_is_bounded_by_limit_plus_one(tmp_path):
    target = tmp_path / 'report.txt'
    target.write_bytes(b'12345678')
    inode = target.stat().st_ino
    class GrowingFile(OSProxy):
        grown = False
        requested_bytes = []
        def fstat(self, descriptor):
            info = os.fstat(descriptor)
            if info.st_ino == inode and not self.grown:
                with target.open('ab') as output:
                    output.write(b'overflow')
                self.grown = True
            return info
        def read(self, descriptor, size):
            self.requested_bytes.append(size)
            return os.read(descriptor, size)
    namespace = functions()
    proxy = GrowingFile()
    namespace['os'] = proxy
    root = namespace['artifact_root'](tmp_path)
    try:
        with pytest.raises(namespace['ArtifactBudgetError']):
            namespace['artifact_bytes'](root, 'report.txt', 8, 8)
    finally:
        os.close(root)
    assert proxy.grown and proxy.requested_bytes == [9]


def test_aggregate_budget_counts_actual_bytes_after_concurrent_growth(tmp_path):
    first = tmp_path / 'A.class'
    first.write_bytes(b'1234')
    (tmp_path / 'B.class').write_bytes(b'12345678')
    inode = first.stat().st_ino
    class GrowingFile(OSProxy):
        grown = False
        def fstat(self, descriptor):
            info = os.fstat(descriptor)
            if info.st_ino == inode and not self.grown:
                with first.open('ab') as output:
                    output.write(b'5678')
                self.grown = True
            return info
    namespace = functions()
    namespace['os'] = GrowingFile()
    namespace['compiler_artifact_budget'] = lambda _: 12
    value = namespace['retain_artifacts'](result(), tmp_path, limits('java21'))
    assert value['status'] == 'output-limit' and value['artifacts'] == {}
    validate_result(value, limits('java21'))


def test_exact_file_count_still_omits_missing_optional_export(tmp_path):
    for number in range(2000):
        (tmp_path / ('A' + str(number) + '.class')).touch()
    config = limits('java21', ['missing.txt'])
    value = functions()['retain_artifacts'](result(), tmp_path, config)
    assert value['status'] == 'ok' and len(value['artifacts']) == 2000
    validate_result(value, config)


def test_fifo_compiler_artifact_is_rejected_without_blocking(tmp_path):
    os.mkfifo(tmp_path / 'program')
    value = functions()['retain_artifacts'](result(), tmp_path, limits())
    assert value['status'] == 'output-limit' and value['artifacts'] == {}
    validate_result(value, limits())


def test_interactive_typescript_link_ownership_never_follows_toolchain(tmp_path):
    solution = tmp_path / 'solution'
    modules = tmp_path / 'immutable-toolchain' / 'node_modules'
    solution.mkdir()
    modules.mkdir(parents=True)
    (modules / 'index.d.ts').write_text('trusted declaration')
    (solution / 'Main.ts').write_text('console.log(42)')
    (solution / 'node_modules').symlink_to(modules, target_is_directory=True)
    class Ownership(OSProxy):
        calls = []
        def chown(self, path, uid, gid, *, follow_symlinks=True):
            assert follow_symlinks is False
            self.calls.append((Path(path), uid, gid))
    namespace = functions()
    proxy = Ownership()
    namespace['os'] = proxy
    namespace['set_execution_ownership'](solution, 1000)
    assert {path for path, _, _ in proxy.calls} == {solution, solution / 'Main.ts', solution / 'node_modules'}
    assert all(uid == gid == 1000 for _, uid, gid in proxy.calls)
    assert (modules / 'index.d.ts').read_text() == 'trusted declaration'


@pytest.mark.parametrize(('language', 'name'), [('java21', 'pkg/Main.class'), ('typescript', 'Main.js')])
def test_interactive_compiler_artifacts_exclude_actor_and_module_links(tmp_path, language, name):
    solution = tmp_path / 'solution'
    actor = tmp_path / 'interactor'
    modules = tmp_path / 'immutable-modules'
    (solution / name).parent.mkdir(parents=True)
    (actor / name).parent.mkdir(parents=True)
    modules.mkdir()
    (solution / name).write_bytes(b'public compiled artifact')
    (actor / name).write_bytes(b'private actor artifact')
    (modules / 'private.js').write_bytes(b'trusted module must not be exported')
    (solution / 'node_modules').symlink_to(modules, target_is_directory=True)
    namespace = functions()
    config = {**limits(language), 'interactive': True}
    directory = namespace['execution_directory'](tmp_path, config)
    value = namespace['retain_artifacts'](result(), directory, config)
    assert value['status'] == 'ok'
    assert value['artifacts'] == {name: base64.b64encode(b'public compiled artifact').decode()}
    validate_result(value, config)


def test_unexportable_deep_directory_is_rejected_before_queueing(tmp_path):
    directory = tmp_path
    components = ['level_' + str(number) + '_' + 'x' * 120 for number in range(8)]
    for component in components:
        directory = directory / component
        directory.mkdir()
    (directory / 'Main.class').write_bytes(b'unexportable generated class')
    assert len('/'.join(components[:-1])) <= 1024 < len('/'.join(components))
    class OpenPaths(OSProxy):
        opened = []
        def open(self, name, *args, **kwargs):
            self.opened.append(name)
            return os.open(name, *args, **kwargs)
    namespace = functions()
    proxy = OpenPaths()
    namespace['os'] = proxy
    descriptors_before = set(os.listdir('/proc/self/fd'))
    value = namespace['retain_artifacts'](result(), tmp_path, limits('java21'))
    assert value['status'] == 'output-limit' and value['artifacts'] == {}
    assert components[-1] not in proxy.opened
    assert set(os.listdir('/proc/self/fd')) == descriptors_before
    validate_result(value, limits('java21'))
