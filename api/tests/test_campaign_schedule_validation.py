from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from api.routes import campaign
from api.services.auth.depends import get_user


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "fields", "start", "end", "field"),
    [
        (
            "POST",
            "/campaign/create",
            {
                "name": "Test",
                "workflow_id": 1,
                "source_type": "csv",
                "source_id": "file",
            },
            "25:00",
            "26:00",
            "start_time",
        ),
        ("PATCH", "/campaign/1", {}, "09:00", "10:99", "end_time"),
    ],
)
async def test_campaign_rejects_invalid_clock_times(
    monkeypatch, method, path, fields, start, end, field
):
    app = FastAPI()
    app.include_router(campaign.router)
    app.dependency_overrides[get_user] = lambda: SimpleNamespace(
        selected_organization_id=1
    )
    get_workflow = AsyncMock(return_value=None)
    get_campaign = AsyncMock(return_value=None)
    monkeypatch.setattr(campaign.db_client, "get_workflow", get_workflow)
    monkeypatch.setattr(campaign.db_client, "get_campaign", get_campaign)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.request(
            method,
            path,
            json={
                **fields,
                "schedule_config": {
                    "slots": [{"day_of_week": 0, "start_time": start, "end_time": end}]
                },
            },
        )

    assert response.status_code == 422
    assert ["body", "schedule_config", "slots", 0, field] in [
        error["loc"] for error in response.json()["detail"]
    ]
    get_workflow.assert_not_awaited()
    get_campaign.assert_not_awaited()


@pytest.mark.parametrize(
    ("start", "end"), [("08:60", "10:00"), ("23:30", "24:01"), ("20:00", "09:00")]
)
def test_campaign_rejects_impossible_or_reversed_schedule_slots(start, end):
    with pytest.raises(ValidationError):
        campaign.TimeSlotRequest(day_of_week=0, start_time=start, end_time=end)


@pytest.mark.parametrize(("start", "end"), [("00:00", "00:01"), ("23:59", "24:00")])
def test_campaign_accepts_clock_boundaries_and_midnight_end(start, end):
    slot = campaign.TimeSlotRequest(day_of_week=0, start_time=start, end_time=end)

    assert (slot.start_time, slot.end_time) == (start, end)
