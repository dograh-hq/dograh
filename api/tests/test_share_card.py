"""Share cards: one click to make, limited by default, separate from the widget."""

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from api.db.models import (
    EmbedTokenModel,
    WorkflowRunModel,
)
from api.services.auth.depends import ORGANIZATION_ROLE_ATTR
from api.services.workflow.share_card import (
    CARD_MAX_CALL_SECONDS,
    cap_call_seconds,
    card_run_annotations,
    issue_card,
)


@pytest.fixture(autouse=True)
def quiet_side_effects(monkeypatch):
    monkeypatch.setattr(
        "api.routes.workflow_share_card.capture_tenant_event", AsyncMock()
    )


async def _agent(db_session, async_session, *, name="Front desk", role="owner"):
    slug = uuid.uuid4().hex
    user, _ = await db_session.get_or_create_user_by_provider_id(f"card-user-{slug}")
    org, _ = await db_session.get_or_create_organization_by_provider_id(
        f"card-org-{slug}", user.id
    )
    await db_session.update_user_selected_organization(user.id, org.id)
    workflow = await db_session.create_workflow(
        name=name, workflow_definition={}, user_id=user.id, organization_id=org.id
    )
    user = await db_session.get_user_by_id(user.id)
    setattr(user, ORGANIZATION_ROLE_ATTR, role)
    return user, workflow


async def _token_row(async_session, token) -> EmbedTokenModel:
    row = await async_session.scalar(
        select(EmbedTokenModel).where(EmbedTokenModel.token == token)
    )
    await async_session.refresh(row)
    return row


async def test_one_request_makes_a_ready_card(
    test_client_factory, db_session, async_session
):
    user, workflow = await _agent(db_session, async_session, name="  Front   desk ")
    url = f"/api/v1/workflow/{workflow.id}/share-card"
    async with test_client_factory(user) as client:
        assert (await client.get(url)).json() is None
        response = await client.post(url)
        assert response.status_code == 200, response.text
        card = response.json()
        assert card["status"] == "live"
        assert card["title"] == "Front desk"
        assert card["color"] in card["colors"]
        assert (card["talks_used"], card["talks_limit"]) == (0, 30)
        left = datetime.fromisoformat(card["expires_at"]) - datetime.now(UTC)
        assert timedelta(days=6, hours=23) < left <= timedelta(days=7)
        assert len(card["token"]) < 32

        # Pressing the button again must not reset the limits or change the QR.
        assert (await client.post(url)).json() == card
        assert (await client.get(url)).json() == card


async def test_card_and_website_widget_do_not_affect_each_other(
    test_client_factory, db_session, async_session
):
    user, workflow = await _agent(db_session, async_session)
    base = f"/api/v1/workflow/{workflow.id}"
    async with test_client_factory(user) as client:
        widget = (await client.post(f"{base}/embed-token", json={})).json()
        card = (await client.post(f"{base}/share-card")).json()
        assert card["token"] != widget["token"]

        off = await client.delete(f"{base}/share-card")
        assert off.json()["status"] == "off"
        assert (await _token_row(async_session, widget["token"])).is_active
        assert (await client.get(f"{base}/embed-token")).json()["token"] == widget[
            "token"
        ]

        card = (await client.post(f"{base}/share-card")).json()
        await client.delete(f"{base}/embed-token")
        assert not (await _token_row(async_session, widget["token"])).is_active
        assert (await client.get(f"{base}/share-card")).json()["status"] == "live"


async def test_editing_keeps_the_link_and_limits(
    test_client_factory, db_session, async_session
):
    user, workflow = await _agent(db_session, async_session)
    url = f"/api/v1/workflow/{workflow.id}/share-card"
    async with test_client_factory(user) as client:
        assert (await client.patch(url, json={"title": "A"})).status_code == 404
        card = (await client.post(url)).json()
        edited = await client.patch(url, json={"title": " Bright  Smile "})
        assert edited.json() == {**card, "title": "Bright Smile"}
        for bad in [{"title": "  "}, {"title": "x" * 61}, {"color": "red;}"}]:
            assert (await client.patch(url, json=bad)).status_code == 422, bad


@pytest.mark.parametrize("ended", ["off", "expired", "used_up"])
async def test_ended_card_can_be_renewed_with_the_same_link(
    test_client_factory, db_session, async_session, ended
):
    user, workflow = await _agent(db_session, async_session)
    url = f"/api/v1/workflow/{workflow.id}/share-card"
    async with test_client_factory(user) as client:
        card = (await client.post(url)).json()
        await client.patch(url, json={"title": "Kept"})
        row = await _token_row(async_session, card["token"])
        row.usage_count = 30 if ended == "used_up" else 3
        if ended == "expired":
            row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        row.is_active = ended != "off"
        await async_session.flush()
        assert (await client.get(url)).json()["status"] == ended

        renewed = (await client.post(url)).json()
        assert renewed["status"] == "live"
        assert (renewed["token"], renewed["title"]) == (card["token"], "Kept")
        assert renewed["talks_limit"] - renewed["talks_used"] == 30


async def test_issuing_decides_from_the_card_as_it_is_under_the_lock(
    db_session, async_session, monkeypatch
):
    """Two requests that both saw an ended card must not add talks twice."""
    monkeypatch.setattr(
        "api.services.workflow.share_card.account_policy.consume", AsyncMock()
    )
    user, workflow = await _agent(db_session, async_session)
    card, created = await issue_card(workflow, user)
    assert created is True
    row = await _token_row(async_session, card.token)
    row.usage_count = 30
    await async_session.flush()

    renewed, created = await issue_card(workflow, user)
    assert (renewed.usage_limit, created) == (60, False)
    again, created = await issue_card(workflow, user)
    assert (again.usage_limit, again.expires_at) == (60, renewed.expires_at)
    assert created is None


async def test_a_card_whose_maker_left_is_off_until_someone_makes_a_new_one(
    test_client_factory, db_session, async_session, monkeypatch
):
    user, workflow = await _agent(db_session, async_session)
    url = f"/api/v1/workflow/{workflow.id}/share-card"
    gone = set()

    async def require_creator(card):
        if card.token in gone:
            raise HTTPException(status_code=401, detail="not a member")

    monkeypatch.setattr(
        "api.services.workflow.share_card.require_embed_creator", require_creator
    )
    async with test_client_factory(user) as client:
        old = (await client.post(url)).json()
        await client.patch(url, json={"title": "Bright Smile"})
        gone.add(old["token"])
        assert (await client.get(url)).json()["status"] == "off"

        new = (await client.post(url)).json()
        assert new["token"] != old["token"]
        assert (new["status"], new["title"]) == ("live", "Bright Smile")
        assert (new["talks_used"], new["talks_limit"]) == (0, 30)
        assert (await client.get(url)).json() == new
    assert not (await _token_row(async_session, old["token"])).is_active


async def test_card_is_scoped_to_the_organization_and_role(
    test_client_factory, db_session, async_session
):
    owner, workflow = await _agent(db_session, async_session)
    stranger, _ = await _agent(db_session, async_session)
    url = f"/api/v1/workflow/{workflow.id}/share-card"
    async with test_client_factory(owner) as client:
        await client.post(url)
    async with test_client_factory(stranger) as client:
        for method in ("get", "post", "delete"):
            assert (await getattr(client, method)(url)).status_code == 404
        assert (await client.patch(url, json={"title": "Mine"})).status_code == 404

    viewer, workflow = await _agent(db_session, async_session, role="viewer")
    async with test_client_factory(viewer) as client:
        url = f"/api/v1/workflow/{workflow.id}/share-card"
        assert (await client.get(url)).status_code == 200
        assert (await client.post(url)).status_code == 403


async def test_a_talk_from_a_card_is_counted_marked_and_capped(
    test_client_factory, db_session, async_session
):
    user, workflow = await _agent(db_session, async_session)
    async with test_client_factory(user) as client:
        url = f"/api/v1/workflow/{workflow.id}/share-card"
        token = (await client.post(url)).json()["token"]
        config = await client.get(f"/api/v1/public/embed/config/{token}")
        assert config.json()["settings"]["title"] == "Front desk"
        assert config.json()["talks_left"] == 30

        response = await client.post("/api/v1/public/embed/init", json={"token": token})
        assert response.status_code == 200, response.text
        run = await async_session.get(
            WorkflowRunModel, response.json()["workflow_run_id"]
        )
        assert run.annotations["embed"]["source"] == "share_card"
        assert cap_call_seconds(3600, run.annotations) == CARD_MAX_CALL_SECONDS
        assert (await client.get(url)).json()["talks_used"] == 1
        config = await client.get(f"/api/v1/public/embed/config/{token}")
        assert config.json()["talks_left"] == 29

        await client.delete(url)
        for call in (
            client.get(f"/api/v1/public/embed/config/{token}"),
            client.post("/api/v1/public/embed/init", json={"token": token}),
        ):
            assert (await call).status_code == 403


async def test_sharer_name_and_number_of_talks(
    test_client_factory, db_session, async_session
):
    user, workflow = await _agent(db_session, async_session)
    url = f"/api/v1/workflow/{workflow.id}/share-card"
    async with test_client_factory(user) as client:
        card = (await client.post(url)).json()
        assert (card["sharer"], card["talks"]) == ("", 30)
        row = await _token_row(async_session, card["token"])
        row.usage_count = 4
        await async_session.flush()

        card = (await client.patch(url, json={"sharer": " Rob ", "talks": 45})).json()
        assert (card["sharer"], card["talks"]) == ("Rob", 45)
        assert card["talks_limit"] - card["talks_used"] == 45
        # A name change alone must not hand out more talks.
        card = (await client.patch(url, json={"sharer": ""})).json()
        assert (card["sharer"], card["talks_limit"]) == ("", 49)
        for bad in (0, -1, 10_000, 2.5, "many"):
            response = await client.patch(url, json={"talks": bad})
            assert response.status_code == 422, bad

        # Renewing gives the number the sharer chose.
        await client.delete(url)
        card = (await client.post(url)).json()
        assert card["talks_limit"] - card["talks_used"] == 45


def test_call_cap_never_lengthens_a_call():
    assert cap_call_seconds(120, card_run_annotations()) == 120
    assert cap_call_seconds(900, None) == 900
    assert cap_call_seconds(900, {"embed": {"source": "embed_widget"}}) == 900


async def test_a_long_agent_name_is_shortened(
    test_client_factory, db_session, async_session
):
    user, workflow = await _agent(db_session, async_session, name="n" * 200)
    async with test_client_factory(user) as client:
        url = f"/api/v1/workflow/{workflow.id}/share-card"
        assert (await client.post(url)).json()["title"] == "n" * 60
