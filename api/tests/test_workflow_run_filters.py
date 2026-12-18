"""Tests for workflow run filters."""

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from api.db.filters import apply_workflow_run_filters
from api.db.models import (
    CampaignModel,
    OrganizationModel,
    UserModel,
    WorkflowModel,
    WorkflowRunModel,
)
from api.enums import WORKFLOW_RUN_MODES_BY_CHANNEL, WorkflowRunMode


def _where(filters) -> str:
    query = apply_workflow_run_filters(select(WorkflowRunModel.id), filters)
    sql = str(
        query.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    ).replace("\n", " ")
    return sql[sql.index("WHERE") :] if "WHERE" in sql else ""


def _radio(attribute: str, status: str) -> list[dict]:
    return [{"attribute": attribute, "type": "radio", "value": {"status": status}}]


def test_every_run_mode_belongs_to_exactly_one_channel():
    """An unmapped mode would silently disappear from every channel filter."""
    mapped = [
        mode for modes in WORKFLOW_RUN_MODES_BY_CHANNEL.values() for mode in modes
    ]

    assert {mode.value for mode in WorkflowRunMode} == set(mapped)
    assert len(mapped) == len(set(mapped))


def test_direction_filter_matches_call_type():
    assert _where(_radio("callDirection", "inbound")) == (
        "WHERE workflow_runs.call_type = 'inbound'"
    )
    assert _where(_radio("callDirection", "outbound")) == (
        "WHERE workflow_runs.call_type = 'outbound'"
    )


def test_channel_filter_expands_to_that_channels_modes():
    where = _where(_radio("callChannel", "telephony"))

    assert "workflow_runs.mode IN" in where
    assert "'twilio'" in where
    assert "'smallwebrtc'" not in where
    assert "'textchat'" not in where


def test_channel_and_direction_combine():
    where = _where(
        _radio("callChannel", "telephony") + _radio("callDirection", "outbound")
    )

    assert "workflow_runs.mode IN" in where
    assert "workflow_runs.call_type = 'outbound'" in where


def test_unrecognized_values_do_not_constrain_the_query():
    """'all' means no filter; anything unexpected must not reach the SQL."""
    assert _where(_radio("callDirection", "all")) == ""
    assert _where(_radio("callChannel", "all")) == ""
    assert _where(_radio("callDirection", "'; DROP TABLE workflow_runs;--")) == ""
    assert _where(_radio("callChannel", "voip")) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["workflow", "campaign"])
async def test_token_usage_filter_uses_tokens(db_session, async_session, source):
    organization = OrganizationModel(provider_id="token-usage-filter-test-org")
    async_session.add(organization)
    await async_session.flush()
    user = UserModel(
        provider_id="token-usage-filter-test-user",
        selected_organization_id=organization.id,
    )
    async_session.add(user)
    await async_session.flush()
    workflow = WorkflowModel(
        name="Token usage filter", user_id=user.id, organization_id=organization.id
    )
    async_session.add(workflow)
    await async_session.flush()
    campaign = CampaignModel(
        name="Token usage filter",
        organization_id=organization.id,
        workflow_id=workflow.id,
        created_by=user.id,
        source_type="csv",
        source_id="test",
        state="completed",
        rate_limit_per_second=1,
    )
    async_session.add(campaign)
    await async_session.flush()

    costs = {
        "explicit tokens": {"dograh_token_usage": 100.25},
        "legacy USD": {"total_cost_usd": 1.0025},
        "legacy USD rounded to exact bound": {"total_cost_usd": 1.002499},
        "legacy USD at midpoint": {"total_cost_usd": 0.01125},
        "legacy USD below midpoint": {"total_cost_usd": 0.0112499},
        "explicit tokens below exact bound": {"dograh_token_usage": 100.2499},
        "explicit tokens take precedence": {
            "dograh_token_usage": 10,
            "total_cost_usd": 1.0025,
        },
        "explicit zero": {"dograh_token_usage": 0, "total_cost_usd": 1.0025},
        "explicit null": {"dograh_token_usage": None, "total_cost_usd": 1.0025},
        "unpriced": {},
    }
    async_session.add_all(
        WorkflowRunModel(
            name=name,
            mode=WorkflowRunMode.TWILIO.value,
            workflow_id=workflow.id,
            campaign_id=campaign.id,
            is_completed=True,
            cost_info=cost,
            usage_info={"call_duration_seconds": 12},
        )
        for name, cost in costs.items()
    )
    await async_session.flush()

    if source == "workflow":
        get_runs, source_id = db_session.get_workflow_runs_by_workflow_id, workflow.id
    else:
        get_runs, source_id = db_session.get_campaign_runs_paginated, campaign.id

    for bounds, expected in (
        (
            {"min": 100.25, "max": 100.25},
            {
                "explicit tokens": 100.25,
                "legacy USD": 100.25,
                "legacy USD rounded to exact bound": 100.25,
            },
        ),
        (
            {"min": 100},
            {
                "explicit tokens": 100.25,
                "legacy USD": 100.25,
                "legacy USD rounded to exact bound": 100.25,
                "explicit tokens below exact bound": 100.2499,
            },
        ),
        ({"min": 1.13, "max": 1.13}, {"legacy USD at midpoint": 1.13}),
        (
            {"max": 1.12},
            {"legacy USD below midpoint": 1.12, "explicit zero": 0, "explicit null": 0},
        ),
        ({"max": 0}, {"explicit zero": 0, "explicit null": 0}),
    ):
        filters = [{"attribute": "tokenUsage", "type": "numberRange", "value": bounds}]
        rows, total = await get_runs(
            source_id, organization_id=organization.id, filters=filters
        )

        assert {
            row.name: row.cost_info["dograh_token_usage"] for row in rows
        } == expected
        assert total == len(expected)
