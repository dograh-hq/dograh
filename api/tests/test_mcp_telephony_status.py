"""get_telephony_status against the test database.

Covers configuration readiness, the setup checklist, inbound routing, the
per-agent verdicts, organisation isolation, and that no credential leaves the
tool.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from fastmcp import Client

from api.db.models import (
    OrganizationModel,
    TelephonyConfigurationModel,
    TelephonyPhoneNumberModel,
    UserModel,
)
from api.mcp_server.auth import builder_mcp_user
from api.mcp_server.server import mcp
from api.mcp_server.tools.telephony_status import get_telephony_status

GRAPH = {
    "nodes": [
        {"id": "1", "type": "startCall", "data": {"name": "Start", "prompt": "Hi"}},
        {"id": "2", "type": "endCall", "data": {"name": "End", "prompt": "Bye"}},
    ],
    "edges": [{"id": "e1", "source": "1", "target": "2", "data": {"label": "End"}}],
}
SECRETS = ("tw-auth-token-secret", "AC-account-sid", "wa-access-token-secret")


@pytest.fixture
async def world(db_session, async_session):
    organizations = []
    for name in ("telephony-one", "telephony-two"):
        organization = OrganizationModel(provider_id=f"org-{name}")
        async_session.add(organization)
        await async_session.flush()
        user = UserModel(
            provider_id=f"user-{name}", selected_organization_id=organization.id
        )
        async_session.add(user)
        await async_session.flush()
        organizations.append((organization, user))
    (org, user), (other_org, other_user) = organizations

    async def workflow_for(owner, organization, name):
        return await db_session.create_workflow(
            name=name,
            workflow_definition=GRAPH,
            user_id=owner.id,
            organization_id=organization.id,
        )

    async def configuration(organization, name, provider="twilio", **fields):
        row = TelephonyConfigurationModel(
            organization_id=organization.id,
            name=name,
            provider=provider,
            credentials={
                "account_sid": "AC-account-sid",
                "auth_token": "tw-auth-token-secret",
                "access_token": "wa-access-token-secret",
            },
            **fields,
        )
        async_session.add(row)
        await async_session.flush()
        return row

    async def number(organization, config, address, **fields):
        row = TelephonyPhoneNumberModel(
            organization_id=organization.id,
            telephony_configuration_id=config.id,
            address=address,
            address_normalized=address,
            address_type="pstn",
            **fields,
        )
        async_session.add(row)
        await async_session.flush()
        return row

    return SimpleNamespace(
        org=org,
        user=user,
        other_org=other_org,
        other_user=other_user,
        workflow_for=workflow_for,
        configuration=configuration,
        number=number,
        inbound_agent=await workflow_for(user, org, "Inbound agent"),
        idle_agent=await workflow_for(user, org, "Idle agent"),
        foreign_agent=await workflow_for(other_user, other_org, "Foreign agent"),
    )


@pytest.fixture
def as_user(monkeypatch):
    def authenticate(user):
        monkeypatch.setattr(
            "api.mcp_server.tools.telephony_status.authenticate_mcp_request",
            AsyncMock(return_value=user),
        )

    return authenticate


async def test_an_organisation_without_telephony_says_what_is_missing(world, as_user):
    as_user(world.user)

    status = await get_telephony_status(workflow_id=world.idle_agent.id)

    assert status["configurations"] == []
    assert status["phone_numbers"] == []
    assert any("No telephony configuration" in note for note in status["notes"])
    assert status["agent"] == {
        "workflow_id": world.idle_agent.id,
        "name": "Idle agent",
        "can_receive_inbound": False,
        "receive_inbound_reason": (
            "No phone number routes inbound calls to this agent. Assign this "
            "agent to a number on the Telephony page."
        ),
        "inbound_numbers": [],
        "can_place_outbound": False,
        "place_outbound_reason": (
            "No active telephony configuration exists for this organization. "
            "Add one on the Telephony page."
        ),
        "outbound_configuration_id": None,
    }


async def test_ready_configuration_routes_inbound_and_places_outbound(world, as_user):
    as_user(world.user)
    config = await world.configuration(world.org, "Main line", is_default_outbound=True)
    routed = await world.number(
        world.org,
        config,
        "+14155550100",
        label="Support",
        inbound_workflow_id=world.inbound_agent.id,
        is_default_caller_id=True,
    )
    spare = await world.number(world.org, config, "+14155550101")

    status = await get_telephony_status(workflow_id=world.inbound_agent.id)

    [entry] = status["configurations"]
    assert entry["id"] == config.id
    assert entry["name"] == "Main line"
    assert entry["provider"] == "twilio"
    assert entry["active"] is True
    assert entry["is_default"] is True
    assert entry["ready_for_outbound"] is True
    assert entry["blocking_reason"] is None
    assert [(step["key"], step["state"]) for step in entry["setup_steps"]] == [
        ("caller_id", "done")
    ]
    assert status["phone_numbers"] == [
        {
            "id": routed.id,
            "number": "+14155550100",
            "type": "pstn",
            "label": "Support",
            "configuration_id": config.id,
            "active": True,
            "is_default_caller_id": True,
            "inbound_agent": {
                "workflow_id": world.inbound_agent.id,
                "name": "Inbound agent",
            },
        },
        {
            "id": spare.id,
            "number": "+14155550101",
            "type": "pstn",
            "label": None,
            "configuration_id": config.id,
            "active": True,
            "is_default_caller_id": False,
            "inbound_agent": None,
        },
    ]
    assert status["agent"] == {
        "workflow_id": world.inbound_agent.id,
        "name": "Inbound agent",
        "can_receive_inbound": True,
        "receive_inbound_reason": None,
        "inbound_numbers": ["+14155550100"],
        "can_place_outbound": True,
        "place_outbound_reason": None,
        "outbound_configuration_id": config.id,
    }

    other_agent = (await get_telephony_status(workflow_id=world.idle_agent.id))["agent"]
    assert other_agent["can_receive_inbound"] is False
    assert other_agent["can_place_outbound"] is True


async def test_configuration_without_a_caller_id_is_blocked_with_the_pending_step(
    world, as_user
):
    as_user(world.user)
    config = await world.configuration(world.org, "No numbers yet")

    status = await get_telephony_status(workflow_id=world.idle_agent.id)

    [entry] = status["configurations"]
    assert entry["ready_for_outbound"] is False
    assert "Outbound calls need a number to dial from" in entry["blocking_reason"]
    [step] = entry["setup_steps"]
    assert step["key"] == "caller_id"
    assert step["state"] == "pending"
    assert step["blocks_outbound"] is True
    agent = status["agent"]
    assert agent["can_place_outbound"] is False
    assert agent["place_outbound_reason"].startswith(
        "'No numbers yet' is not ready for outbound calls."
    )
    assert agent["outbound_configuration_id"] is None
    assert config.id == entry["id"]


async def test_inactive_configuration_and_number_explain_why_inbound_is_down(
    world, as_user
):
    as_user(world.user)
    parked = await world.configuration(
        world.org,
        "Parked PBX",
        inactive=True,
        inactive_reason="ari-auth-failed: Check the ARI credentials.",
    )
    await world.number(
        world.org, parked, "+14155550110", inbound_workflow_id=world.inbound_agent.id
    )

    status = await get_telephony_status(workflow_id=world.inbound_agent.id)

    [entry] = status["configurations"]
    assert entry["active"] is False
    assert entry["ready_for_outbound"] is False
    assert entry["inactive_reason"] == "ari-auth-failed: Check the ARI credentials."
    assert entry["blocking_reason"] == (
        "This configuration is inactive: ari-auth-failed: Check the ARI credentials."
    )
    agent = status["agent"]
    assert agent["can_receive_inbound"] is False
    assert "inactive telephony configuration" in agent["receive_inbound_reason"]
    assert agent["can_place_outbound"] is False

    live = await world.configuration(world.org, "Live line")
    await world.number(
        world.org,
        live,
        "+14155550111",
        inbound_workflow_id=world.idle_agent.id,
        is_active=False,
    )
    idle = (await get_telephony_status(workflow_id=world.idle_agent.id))["agent"]
    assert idle["can_receive_inbound"] is False
    assert idle["receive_inbound_reason"] == (
        "The number(s) routed to this agent are inactive: +14155550111."
    )


async def test_inbound_only_provider_cannot_place_calls(world, as_user):
    as_user(world.user)
    config = await world.configuration(world.org, "WhatsApp", provider="whatsapp")
    await world.number(
        world.org, config, "+14155550120", inbound_workflow_id=world.inbound_agent.id
    )

    status = await get_telephony_status(workflow_id=world.inbound_agent.id)

    [entry] = status["configurations"]
    assert entry["supports_outbound"] is False
    assert entry["blocking_reason"] == (
        "This provider receives calls only and cannot place them."
    )
    assert status["agent"]["can_receive_inbound"] is True
    assert status["agent"]["can_place_outbound"] is False
    assert "receives calls only" in status["agent"]["place_outbound_reason"]


async def test_status_never_returns_credentials(world, as_user):
    as_user(world.user)
    config = await world.configuration(world.org, "Main line")
    await world.number(world.org, config, "+14155550130")

    status = await get_telephony_status(workflow_id=world.idle_agent.id)

    rendered = str(status)
    for secret in SECRETS:
        assert secret not in rendered
    assert "credentials" not in rendered


async def test_status_is_scoped_to_the_callers_organisation(world, as_user):
    own = await world.configuration(world.org, "Ours")
    await world.number(world.org, own, "+14155550140")
    theirs = await world.configuration(world.other_org, "Theirs")
    await world.number(
        world.other_org,
        theirs,
        "+14155550141",
        inbound_workflow_id=world.foreign_agent.id,
    )

    as_user(world.user)
    status = await get_telephony_status()
    assert "agent" not in status
    assert [item["name"] for item in status["configurations"]] == ["Ours"]
    assert [item["number"] for item in status["phone_numbers"]] == ["+14155550140"]

    with pytest.raises(HTTPException) as error:
        await get_telephony_status(workflow_id=world.foreign_agent.id)
    assert error.value.status_code == 404
    assert error.value.detail == f"Agent {world.foreign_agent.id} not found"

    as_user(world.other_user)
    foreign = await get_telephony_status(workflow_id=world.foreign_agent.id)
    assert [item["name"] for item in foreign["configurations"]] == ["Theirs"]
    assert foreign["agent"]["inbound_numbers"] == ["+14155550141"]


async def test_status_refuses_a_user_without_an_organisation(world, as_user):
    as_user(SimpleNamespace(id=world.user.id, selected_organization_id=None))

    with pytest.raises(HTTPException) as error:
        await get_telephony_status()

    assert error.value.status_code == 403


async def test_tool_is_registered_read_only_and_callable_through_the_mcp_client(world):
    config = await world.configuration(world.org, "Main line")
    await world.number(world.org, config, "+14155550150")
    token = builder_mcp_user.set(world.user)
    try:
        async with Client(mcp) as client:
            spec = next(
                tool
                for tool in await client.list_tools()
                if tool.name == "get_telephony_status"
            )
            assert set(spec.input_schema["properties"]) == {"workflow_id"}
            assert not spec.input_schema.get("required")
            assert spec.annotations.read_only_hint is True
            assert "blocking_reason" in spec.description
            assert "can_receive_inbound" in spec.description

            result = await client.call_tool("get_telephony_status", {})
            assert result.data["configurations"][0]["name"] == "Main line"
    finally:
        builder_mcp_user.reset(token)
