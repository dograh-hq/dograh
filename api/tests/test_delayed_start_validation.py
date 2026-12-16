"""Publish-time validation of the Start node's Delayed Start duration."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from api.schemas.answer_supervisor import resolve_listening_window_ms
from api.services.workflow.dto import ReactFlowDTO
from api.services.workflow.greeting_validation import validate_delayed_start

_FIXTURES_DIR = Path(__file__).parent / "dto_fixtures"


def _with_delayed_start(enabled, duration) -> ReactFlowDTO:
    definition = json.loads((_FIXTURES_DIR / "clean.json").read_text())
    start = next(n for n in definition["nodes"] if n["type"] == "startCall")
    start["data"]["delayed_start"] = enabled
    start["data"]["delayed_start_duration"] = duration
    return ReactFlowDTO.model_validate(definition)


@pytest.mark.parametrize("duration", [15, -1, 10.5])
def test_out_of_range_delayed_start_is_rejected_before_publish(duration):
    """Every call would fail at setup on this duration, so publish must refuse it."""
    dto = _with_delayed_start(True, duration)
    start = next(n for n in dto.nodes if n.type == "startCall")
    with pytest.raises(ValidationError):
        resolve_listening_window_ms(start.data)

    (error,) = validate_delayed_start(dto)
    assert error["id"] == start.id
    assert error["field"] == "data.delayed_start_duration"


@pytest.mark.parametrize(
    ("enabled", "duration"),
    [(True, 0), (True, 10), (True, None), (False, 15)],
)
def test_delayed_start_that_calls_accept_passes(enabled, duration):
    assert validate_delayed_start(_with_delayed_start(enabled, duration)) == []
