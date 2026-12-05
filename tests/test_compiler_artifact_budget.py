"""Generated-file limits produce valid resource results, never supervisor exits."""
import ast
import base64
from pathlib import Path
import stat

from app.editor_protocol import compiler_artifact_allowed, compiler_artifact_budget, validate_result


def functions():
    tree = ast.parse((Path(__file__).resolve().parents[1] / 'editor-runtime/execute.py').read_text())
    names = {'ArtifactBudgetError', 'collect_artifacts', 'retain_artifacts', 'encoded'}
    body = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names]
    namespace = {'base64': base64, 'stat': stat, 'compiler_artifact_allowed': compiler_artifact_allowed,
                 'compiler_artifact_budget': compiler_artifact_budget}
    exec(compile(ast.Module(body=body, type_ignores=[]), '<actual-supervisor-functions>', 'exec'), namespace)
    return namespace


def result():
    return {'status': 'ok', 'exit_code': 0, 'stderr': '', 'output_base64': ''}


def limits(language='cpp17', export_files=None):
    return {'compile_language': language, 'export_files': export_files or [], 'output_bytes': 128 * 1024**2}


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
    namespace['encoded'] = lambda *_: (_ for _ in ()).throw(AssertionError('Oversize artifact read'))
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
    namespace['encoded'] = lambda *_: ''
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
