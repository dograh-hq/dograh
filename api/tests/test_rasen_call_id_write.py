"""Rasen call id: the write onto the Dograh run tries 3 times and never raises."""

from unittest.mock import AsyncMock, MagicMock

import pytest

import api.services.pipecat.run_pipeline as run_pipeline_module
from api.services.pipecat.run_pipeline import save_rasen_call_id

RUN_ID = 42
CALL_ID = "call_01abc"


@pytest.fixture
def db(monkeypatch):
    update = AsyncMock()
    monkeypatch.setattr(run_pipeline_module.db_client, "update_workflow_run", update)
    return update


@pytest.fixture
def sleeps(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(run_pipeline_module.asyncio, "sleep", sleep)
    return sleep


@pytest.fixture
def log(monkeypatch):
    logger = MagicMock()
    monkeypatch.setattr(run_pipeline_module, "logger", logger)
    return logger


async def test_first_write_succeeds_with_one_call(db, sleeps, log):
    await save_rasen_call_id(RUN_ID, CALL_ID)

    db.assert_awaited_once_with(RUN_ID, annotations={"rasen_call_id": CALL_ID})
    sleeps.assert_not_awaited()
    log.error.assert_not_called()


async def test_two_failures_then_success_writes_three_times_without_error(
    db, sleeps, log
):
    db.side_effect = [RuntimeError("db down"), RuntimeError("db down"), None]

    await save_rasen_call_id(RUN_ID, CALL_ID)

    assert db.await_count == 3
    for call in db.await_args_list:
        assert call.args == (RUN_ID,)
        assert call.kwargs == {"annotations": {"rasen_call_id": CALL_ID}}
    assert [c.args for c in sleeps.await_args_list] == [(1,), (2,)]
    assert log.warning.call_count == 2
    log.error.assert_not_called()


async def test_three_failures_log_an_error_and_do_not_raise(db, sleeps, log):
    db.side_effect = RuntimeError("db down")

    await save_rasen_call_id(RUN_ID, CALL_ID)

    assert db.await_count == 3
    assert sleeps.await_count == 2, "no wait after the last try"
    assert log.warning.call_count == 3
    log.error.assert_called_once()
    assert CALL_ID in log.error.call_args.args[0]


def test_realtime_call_tags_name_the_workflow_and_version():
    from types import SimpleNamespace

    from api.services.pipecat.run_pipeline import realtime_call_tags

    workflow = SimpleNamespace(workflow_uuid="wf-uuid")
    published = SimpleNamespace(id=12, version_number=3)
    assert realtime_call_tags(workflow, published) == {
        "dograh_workflow_id": "wf-uuid",
        "dograh_workflow_definition_id": "12",
        "dograh_workflow_version": "3",
    }
    assert "dograh_workflow_version" not in realtime_call_tags(
        workflow, SimpleNamespace(id=12, version_number=None)
    )
