"""Host reservation failures must not become a participant verdict."""
from threading import Thread
from unittest.mock import Mock

import pytest

from app import main, memory_pool
from app.editor_protocol import PROTOCOL
from app.memory_pool import ResourceCapacityError
from app.taskfs import TaskFSCapacityError


@pytest.mark.parametrize('opaque', [False, True])
@pytest.mark.parametrize('error_type', [ResourceCapacityError, TaskFSCapacityError])
def test_admission_capacity_preserves_result_and_releases_keeper(monkeypatch, opaque, error_type):
    started = []

    def keeper(*args, **kwargs):
        thread = Thread(*args, **kwargs)
        started.append(thread)
        return thread

    monkeypatch.setattr(main, 'Thread', keeper)
    client = Mock()
    executor, editor = Mock(), Mock()
    error = error_type('synthetic host reservation is unavailable')
    (editor.execute if opaque else executor.judge).side_effect = error
    job = {'judge_job_id': 'owned-admission', 'lease_token': 'synthetic'}
    if opaque:
        job['task_type'] = PROTOCOL
    main.judge_one(client, executor, job, editor_executor=editor)
    client.report_result.assert_not_called()
    client.report_editor_result.assert_not_called()
    assert started and all(not thread.is_alive() for thread in started)
    memory_pool.check_healthy()
