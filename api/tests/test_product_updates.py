import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.db import db_client
from api.db.models import ProductUpdateModel, UserConfigurationModel, UserModel
from api.routes.product_updates import PAGE_SIZE, router
from api.schemas.onboarding_state import OnboardingStateUpdate
from api.schemas.product_update_catalog import ProductUpdateCatalog
from api.schemas.product_updates import ProductUpdateAcknowledgement
from api.services import product_updates as distribution
from api.services.auth import depends
from api.services.entitlements import Feature
from api.services.product_updates import update_audience
from api.services.user_onboarding import (
    get_onboarding_state,
    record_product_updates,
    update_onboarding_state,
)

DRAFT = {
    "title": "  Use a knowledge base  ",
    "category": "Feature",
    "body": "Answer questions from your documents.",
    "video_url": "https://youtu.be/gJCBmsHW8_A?si=test",
    "docs_url": "https://docs.dograh.com/getting-started/add-tools-and-knowledge-base",
}


@pytest.fixture
async def client(db_session, monkeypatch):
    monkeypatch.setenv("DOGRAH_UPDATES_MODE", "publisher")
    app = FastAPI()
    app.include_router(router)
    user, _ = await db_session.get_or_create_user_by_provider_id("publisher")
    user.is_superuser = True
    user.created_at = datetime.now(UTC) - timedelta(days=30)
    async with db_session.async_session() as session:
        await session.commit()

    async def reader():
        return await db_session.get_user_by_id(user.id)

    app.dependency_overrides[depends.get_workspace_user] = reader
    monkeypatch.setattr(depends, "get_user", AsyncMock(return_value=user))
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


async def test_publish_preview_edit_withdraw(client):
    preview = await client.post("/updates/preview", json=DRAFT)
    assert preview.status_code == 200
    assert preview.json()["youtube_id"] == "gJCBmsHW8_A"
    assert (await client.get("/updates")).json()["items"] == []
    published = await client.post("/updates", json=DRAFT)
    assert published.status_code == 201
    post = published.json()
    assert post["title"] == "Use a knowledge base"
    path = f"/updates/{post['id']}"
    feed = (await client.get("/updates")).json()
    assert feed["can_publish"] and feed["items"] == [{**post, "is_new": True}]
    assert feed["new_count"] == 1
    seen = await client.post(
        "/updates/acknowledge", json={"action": "seen", "through_id": post["id"]}
    )
    assert seen.status_code == 200
    edit = await client.put(
        path, json={**DRAFT, "title": "New title", "video_url": None}
    )
    assert edit.json()["published_at"] == post["published_at"]
    assert edit.json()["youtube_id"] is None
    assert (await client.get("/updates/status")).json()["new_count"] == 0
    assert (await client.delete(path)).status_code == 204
    assert (await client.get("/updates")).json()["items"] == []
    assert (await client.put(path, json=DRAFT)).status_code == 404


async def test_popup_reappears_until_dismissed_and_counts_only_newer_posts(
    client, db_session
):
    user, _ = await db_session.get_or_create_user_by_provider_id("publisher")
    await update_onboarding_state(
        user.id, OnboardingStateUpdate(seen_tooltips=["web_call"])
    )
    first = (await client.post("/updates", json=DRAFT)).json()["id"]
    for _ in range(2):
        visit = (await client.get("/updates/status")).json()
        assert visit["new_count"] == visit["notice_count"] == 1
    # Old clients must not consume a popup on mount.
    old_claim = {"action": "nudge", "through_id": first}
    assert (
        await client.post("/updates/acknowledge", json=old_claim)
    ).status_code == 422
    assert (await get_onboarding_state(user.id)).updates_dismissed_through == 0
    dismissal = {"action": "dismiss", "through_id": first}
    result = (await client.post("/updates/acknowledge", json=dismissal)).json()
    assert result["updates_dismissed_through"] == first
    assert result["seen_tooltips"] == ["web_call"]
    status = (await client.get("/updates/status")).json()
    assert status["new_count"] == 1 and status["notice_count"] == 0

    second = (await client.post("/updates", json=DRAFT)).json()["id"]
    third = (await client.post("/updates", json=DRAFT)).json()["id"]
    status = (await client.get("/updates/status")).json()
    assert status["new_count"] == 3 and status["notice_count"] == 2
    assert status["latest_id"] == third
    await client.post(
        "/updates/acknowledge", json={"action": "dismiss", "through_id": third}
    )
    await client.delete(f"/updates/{third}")
    assert (await client.get("/updates/status")).json()["notice_count"] == 0
    # A late dismissal for the first post cannot undo a newer one.
    await client.post("/updates/acknowledge", json=dismissal)

    withdrawn = await client.post(
        "/updates/acknowledge", json={"action": "seen", "through_id": third}
    )
    assert withdrawn.status_code == 404
    for post_id in (second, first):
        await client.post(
            "/updates/acknowledge", json={"action": "seen", "through_id": post_id}
        )
    await update_onboarding_state(
        user.id, OnboardingStateUpdate(completed_actions=["web_call_started"])
    )
    state = await get_onboarding_state(user.id)
    assert state.updates_seen_through == second
    assert state.updates_dismissed_through == third
    assert state.seen_tooltips == ["web_call"]
    assert state.completed_actions == ["web_call_started"]
    assert (await client.get("/updates/status")).json()["new_count"] == 0
    future = {"action": "seen", "through_id": third + 100}
    assert (await client.post("/updates/acknowledge", json=future)).status_code == 404
    fourth = (await client.post("/updates", json=DRAFT)).json()["id"]
    status = (await client.get("/updates/status")).json()
    assert status["new_count"] == status["notice_count"] == 1
    assert status["latest_id"] == fourth


async def test_concurrent_dismissal_seen_and_tooltip_use_one_record(
    test_engine, monkeypatch
):
    monkeypatch.setenv("DOGRAH_UPDATES_MODE", "publisher")
    # Use separate transactions so the first-row race and lock are exercised.
    sessions = async_sessionmaker(test_engine, expire_on_commit=False)
    monkeypatch.setattr(db_client, "async_session", sessions)
    async with sessions.begin() as session:
        user = UserModel(
            provider_id=f"updates-{uuid4()}",
            created_at=datetime.now(UTC) - timedelta(days=1),
        )
        post = ProductUpdateModel(title="New feature", body="Demo", category="Feature")
        session.add_all([user, post])
    try:
        await asyncio.gather(
            record_product_updates(
                user,
                ProductUpdateAcknowledgement(action="dismiss", through_id=post.id),
            ),
            record_product_updates(
                user, ProductUpdateAcknowledgement(action="seen", through_id=post.id)
            ),
            update_onboarding_state(
                user.id, OnboardingStateUpdate(seen_tooltips=["web_call"])
            ),
        )
        state = await get_onboarding_state(user.id)
        assert state.seen_tooltips == ["web_call"]
        assert state.updates_dismissed_through == post.id
        assert state.updates_seen_through == post.id
    finally:
        async with sessions.begin() as session:
            await session.execute(
                delete(UserConfigurationModel).where(
                    UserConfigurationModel.user_id == user.id
                )
            )
            await session.delete(post)
            await session.delete(user)


async def test_seen_in_another_tab_suppresses_a_pending_nudge_only_for_that_account(
    client, db_session
):
    other, _ = await db_session.get_or_create_user_by_provider_id("other")
    other.created_at = datetime.now(UTC) - timedelta(days=12)
    first = (await client.post("/updates", json=DRAFT)).json()["id"]
    await client.post(
        "/updates/acknowledge", json={"action": "seen", "through_id": first}
    )
    stale = await client.post(
        "/updates/acknowledge", json={"action": "dismiss", "through_id": first}
    )
    assert stale.json()["updates_seen_through"] == first
    status = (await client.get("/updates/status")).json()
    assert status["new_count"] == status["notice_count"] == 0
    state = await get_onboarding_state(other.id)
    assert state.updates_seen_through == state.updates_dismissed_through == 0
    assert (
        await db_session.get_product_update_status(
            other, 0, 0, await update_audience(other)
        )
    )[:2] == (1, 1)
    new_user, _ = await db_session.get_or_create_user_by_provider_id("new")
    assert (
        await db_session.get_product_update_status(
            new_user, 0, 0, await update_audience(new_user)
        )
    )[:2] == (0, 0)


async def test_paging_while_publishing_and_withdrawing(client):
    ids = [
        (await client.post("/updates", json=DRAFT)).json()["id"]
        for _ in range(PAGE_SIZE + 2)
    ]
    page = (await client.get("/updates")).json()
    assert page["has_more"]
    assert [item["id"] for item in page["items"]] == ids[:1:-1]
    await client.delete(f"/updates/{ids[1]}")
    await client.post("/updates", json=DRAFT)
    more = (
        await client.get("/updates", params={"before_id": page["items"][-1]["id"]})
    ).json()
    assert more["new_count"] == len(ids)
    empty = (await client.get("/updates", params={"before_id": ids[0]})).json()
    assert empty["items"] == []
    assert empty["new_count"] == len(ids)
    assert empty["latest_unread_id"] == more["latest_unread_id"] > ids[-1]
    assert not more["has_more"]
    assert [item["id"] for item in more["items"]] == ids[:1]


@pytest.mark.parametrize(
    "field,value",
    [
        ("video_url", "https://youtube.com.evil.test/watch?v=gJCBmsHW8_A"),
        ("video_url", "http://youtu.be/gJCBmsHW8_A"),
        ("video_url", "https://www.youtube.com/embed/gJCBmsHW8_A/extra"),
        ("video_url", "javascript:alert(1)"),
        ("docs_url", "https://docs.dograh.com@evil.test/"),
        ("title", "    "),
        ("body", "test\x00"),
        ("youtube_id", "gJCBmsHW8_A"),
        ("published_at", "2020-01-01"),
    ],
)
async def test_invalid_draft_cannot_be_published(client, field, value):
    assert (
        await client.post("/updates", json={**DRAFT, field: value})
    ).status_code == 422


async def test_workspaces_cannot_publish_or_act_for_a_key_owner(monkeypatch):
    app = FastAPI()
    app.include_router(router)
    member = SimpleNamespace(is_superuser=False, api_key_id=1)
    monkeypatch.setattr(depends, "get_user", AsyncMock(return_value=member))
    app.dependency_overrides[depends.get_workspace_user] = lambda: member
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        assert (await c.post("/updates", json=DRAFT)).status_code == 403
        assert (await c.post("/updates/preview", json=DRAFT)).status_code == 403
        assert (await c.put("/updates/1", json=DRAFT)).status_code == 403
        assert (await c.delete("/updates/1")).status_code == 403
        assert (await c.get("/updates/status")).status_code == 403
        assert (
            await c.post(
                "/updates/acknowledge", json={"action": "seen", "through_id": 1}
            )
        ).status_code == 403


def catalog_item(source_id, **fields):
    return {
        "id": source_id,
        "revision": 1,
        "published_at": datetime.now(UTC).isoformat(),
        "category": "Improvement",
        "title": f"Update {source_id}",
        "body": "New functionality",
        **fields,
    }


def catalog(*items, withdrawn=()):
    return ProductUpdateCatalog(
        schema_version=1, items=list(items), withdrawn_ids=list(withdrawn)
    )


async def test_public_catalog_contains_only_published_content(client, monkeypatch):
    first = (await client.post("/updates", json=DRAFT)).json()["id"]
    await client.post(
        "/updates/acknowledge", json={"action": "seen", "through_id": first}
    )
    second = (
        await client.post("/updates", json={**DRAFT, "title": "withdrawn secret"})
    ).json()["id"]
    await client.delete(f"/updates/{second}")
    await client.put(
        f"/updates/{first}",
        json={**DRAFT, "title": "Correction", "required_feature": "audit_log"},
    )
    public = (await client.get("/updates/catalog")).json()
    assert set(public) == {"schema_version", "items", "withdrawn_ids"}
    assert public["withdrawn_ids"] == [second]
    [post] = public["items"]
    assert post["revision"] == 2 and post["title"] == "Correction"
    assert post["required_feature"] == "audit_log"
    assert "withdrawn secret" not in str(public)
    assert not (
        {"is_new", "locked", "user_id", "can_publish", "new_count"} & post.keys()
    )
    monkeypatch.setenv("DOGRAH_UPDATES_MODE", "online")
    assert (await client.get("/updates/catalog")).status_code == 404
    assert (await client.get("/updates")).json()["can_publish"] is False
    assert (await client.post("/updates", json=DRAFT)).status_code == 403
    assert (await client.post("/updates/preview", json=DRAFT)).status_code == 403
    assert (await client.put(f"/updates/{first}", json=DRAFT)).status_code == 403
    assert (await client.delete(f"/updates/{first}")).status_code == 403


async def test_replication_preserves_acknowledgements_and_withdrawals(
    client, monkeypatch
):
    monkeypatch.setenv("DOGRAH_UPDATES_MODE", "online")
    old = catalog_item(101)
    original = catalog(old)
    await db_client.import_product_updates(original)
    local_id = (await client.get("/updates/status")).json()["latest_id"]
    await client.post(
        "/updates/acknowledge", json={"action": "seen", "through_id": local_id}
    )
    newer = catalog(catalog_item(102), dict(old, revision=2, title="Corrected"))
    await db_client.import_product_updates(newer)
    await db_client.import_product_updates(newer)
    await db_client.import_product_updates(original)
    feed = (await client.get("/updates")).json()
    assert feed["new_count"] == 1
    assert [i["title"] for i in feed["items"]] == ["Update 102", "Corrected"]
    assert feed["items"][1]["id"] == local_id
    assert not feed["items"][1]["is_new"]
    await db_client.import_product_updates(catalog(withdrawn=[102, 103]))
    await db_client.import_product_updates(
        catalog(catalog_item(102), catalog_item(103))
    )
    feed = (await client.get("/updates")).json()
    assert [i["title"] for i in feed["items"]] == ["Corrected"]
    assert (await client.get("/updates/status")).json()["notice_count"] == 0


async def test_targeting_and_entitlements_are_applied_locally(client, monkeypatch):
    monkeypatch.setenv("DOGRAH_UPDATES_MODE", "online")
    monkeypatch.setattr(distribution, "APP_VERSION", "1.10.0")
    monkeypatch.setattr(distribution, "is_hosted", lambda: False)
    monkeypatch.setattr(
        distribution, "enabled_features", AsyncMock(return_value=frozenset())
    )
    await db_client.import_product_updates(
        catalog(
            catalog_item(6, required_feature="future_feature"),
            catalog_item(5, audience="cloud"),
            catalog_item(4, min_version="1.11.0"),
            catalog_item(3, required_feature="audit_log"),
            catalog_item(2, notify=False),
            catalog_item(1, audience="self_hosted", min_version="1.9.0"),
        )
    )
    feed = (await client.get("/updates")).json()
    assert [p["title"] for p in feed["items"]] == [
        "Update 6",
        "Update 3",
        "Update 2",
        "Update 1",
    ]
    assert [p["locked"] for p in feed["items"]] == [True, True, False, False]
    assert [p["is_new"] for p in feed["items"]] == [False, False, False, True]
    status = (await client.get("/updates/status")).json()
    assert status["new_count"] == status["notice_count"] == 1
    assert status["latest_title"] == "Update 1"
    monkeypatch.setattr(
        distribution, "enabled_features", AsyncMock(return_value={Feature.AUDIT_LOG})
    )
    status = (await client.get("/updates/status")).json()
    assert status["new_count"] == status["notice_count"] == 2
    assert status["latest_title"] == "Update 3"
    monkeypatch.setattr(distribution, "is_hosted", lambda: True)
    feed = (await client.get("/updates")).json()
    assert [p["title"] for p in feed["items"]] == [
        "Update 6",
        "Update 5",
        "Update 3",
        "Update 2",
    ]
    monkeypatch.setenv("DOGRAH_UPDATES_MODE", "disabled")
    assert not (await client.get("/updates")).json()["items"]
    assert not (await client.get("/updates/status")).json()["latest_id"]


async def test_offline_snapshot_and_failed_refresh_keep_last_good_data(
    client, monkeypatch, tmp_path
):
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(catalog(catalog_item(1), withdrawn=[2]).model_dump_json())
    monkeypatch.setattr(distribution, "SNAPSHOT", snapshot)
    fetch = AsyncMock(return_value=catalog(catalog_item(1, revision=2, title="Newer")))
    monkeypatch.setattr(distribution, "fetch_catalog", fetch)
    for mode in ("bundled", "disabled", "publisher"):
        monkeypatch.setenv("DOGRAH_UPDATES_MODE", mode)
        await distribution.sync_product_updates({})
    fetch.assert_not_called()
    monkeypatch.setenv("DOGRAH_UPDATES_MODE", "online")
    assert (await client.get("/updates/status")).json()["latest_title"] == "Update 1"
    await distribution.sync_product_updates({})
    fetch.side_effect = httpx.ConnectTimeout("offline")
    await distribution.sync_product_updates({})
    snapshot.write_text("not json")
    await distribution.sync_product_updates({})
    assert (await client.get("/updates/status")).json()["latest_title"] == "Newer"


@pytest.mark.parametrize(
    "change",
    [
        {"youtube_id": "bad/url"},
        {"docs_url": "http://localhost"},
        {"min_version": "1.5-beta"},
        {"published_at": "2026-01-01"},
        {"notify": "false"},
        {"audience": "unknown"},
        {"revision": 0},
        {"id": -1},
        {"personal_state": "private"},
    ],
)
def test_reject_invalid_catalog_items(change):
    with pytest.raises(ValueError):
        catalog(catalog_item(1, **change))


def test_conflicting_source_ids_reject_the_entire_feed():
    with pytest.raises(ValueError):
        catalog(catalog_item(1), catalog_item(1))
    with pytest.raises(ValueError):
        catalog(catalog_item(1), withdrawn=[1])


async def test_feed_fetch_uses_fixed_url_and_bounds_size(monkeypatch):
    requested = []

    def respond(request):
        requested.append(request)
        return httpx.Response(
            200, json=catalog(catalog_item(1)).model_dump(mode="json")
        )

    factory = httpx.AsyncClient
    monkeypatch.setattr(
        distribution.httpx,
        "AsyncClient",
        lambda **kwargs: factory(transport=httpx.MockTransport(respond), **kwargs),
    )
    assert (await distribution.fetch_catalog()).items[0].id == 1
    assert str(requested[0].url) == "https://app.dograh.com/api/updates/v1/feed"
    assert (
        "authorization" not in requested[0].headers
        and "cookie" not in requested[0].headers
    )
    monkeypatch.setattr(distribution, "MAX_CATALOG_BYTES", 50)
    with pytest.raises(ValueError, match="size limit"):
        await distribution.fetch_catalog()


async def test_launch_posts_survive_publisher_restarts_and_offline_sync(
    client, monkeypatch, tmp_path
):
    # A packaged subscriber snapshot must never become the publisher's content.
    snapshot = tmp_path / "product-updates.json"
    snapshot.write_text(catalog(catalog_item(99)).model_dump_json())
    monkeypatch.setattr(distribution, "SNAPSHOT", snapshot)
    await distribution.sync_product_updates({})
    initial = await db_client.product_update_catalog()
    assert [item.id for item in initial.items] == [1, 2]
    live, sharing = initial.items
    assert live.required_feature == "live_calls" and live.notify
    assert sharing.required_feature is None and sharing.notify
    assert sharing.docs_url == "https://docs.dograh.com/voice-agent/share-agent"

    # An offline install sees the same two public IDs as the fresh publisher.
    snapshot.unlink()
    monkeypatch.setenv("DOGRAH_UPDATES_MODE", "bundled")
    await distribution.sync_product_updates({})
    offline = (await client.get("/updates")).json()
    assert [p["title"] for p in offline["items"]] == [sharing.title, live.title]
    monkeypatch.setenv("DOGRAH_UPDATES_MODE", "publisher")
    assert (await client.delete("/updates/1")).status_code == 204
    assert (await client.put("/updates/2", json=DRAFT)).status_code == 200
    await distribution.sync_product_updates({})
    edited = await db_client.product_update_catalog()
    assert edited.withdrawn_ids == [1]
    assert [(p.id, p.title) for p in edited.items] == [(2, DRAFT["title"].strip())]
    assert (await client.post("/updates", json=DRAFT)).json()["id"] > 2
    monkeypatch.setenv("DOGRAH_UPDATES_MODE", "online")
    monkeypatch.setattr(distribution, "fetch_catalog", AsyncMock(return_value=edited))
    await distribution.sync_product_updates({})
    online = (await client.get("/updates")).json()
    assert len(online["items"]) == 1
    assert online["items"][0]["id"] == offline["items"][0]["id"]
    assert online["items"][0]["title"] == DRAFT["title"].strip()


async def test_initialize_launch_posts_after_an_early_manual_post(client):
    post = (await client.post("/updates", json=DRAFT)).json()
    assert post["id"] > 2
    await distribution.sync_product_updates({})
    await distribution.sync_product_updates({})
    seeded = await db_client.product_update_catalog()
    assert [item.id for item in seeded.items] == [1, 2, post["id"]]
    assert seeded.items[-1].title == post["title"]


@pytest.mark.parametrize("action", ["seen", "dismiss"])
async def test_only_eligible_posts_can_advance_the_read_cursor(
    client, monkeypatch, action
):
    monkeypatch.setattr(distribution, "APP_VERSION", "1.55.0")
    monkeypatch.setattr(distribution, "is_hosted", lambda: False)
    monkeypatch.setattr(
        distribution, "enabled_features", AsyncMock(return_value=frozenset())
    )
    first = (await client.post("/updates", json=DRAFT)).json()["id"]
    for overrides in [
        {"audience": "cloud"},
        {"min_version": "1.56.0"},
        {"required_feature": "live_calls"},
        {"notify": False},
    ]:
        hidden = (await client.post("/updates", json={**DRAFT, **overrides})).json()[
            "id"
        ]
        result = await client.post(
            "/updates/acknowledge", json={"action": action, "through_id": hidden}
        )
        assert result.status_code == 404
    # Even an editor who sees the whole catalog cannot mark these posts as read.
    publisher_feed = (await client.get("/updates")).json()
    assert [p["is_new"] for p in publisher_feed["items"]] == [False] * 4 + [True]
    for mode in ("disabled", "online", "bundled"):
        monkeypatch.setenv("DOGRAH_UPDATES_MODE", mode)
        result = await client.post(
            "/updates/acknowledge", json={"action": action, "through_id": first}
        )
        assert result.status_code == 404
    monkeypatch.setenv("DOGRAH_UPDATES_MODE", "publisher")
    status = (await client.get("/updates/status")).json()
    assert status["notice_count"] == status["new_count"] == 1
    assert status["latest_id"] == first
    result = await client.post(
        "/updates/acknowledge", json={"action": action, "through_id": first}
    )
    assert result.status_code == 200
    assert (await client.get("/updates/status")).json()["notice_count"] == 0


@pytest.mark.parametrize(
    "payload",
    [
        b'{"schema_version":1,"items":[{}],"withdrawn_ids":[1,2]}',
        b'{"schema_version":1,"items":[],"withdrawn_ids":[1,1,2]}',
        b'{"schema_version":1,"items":[],"withdrawn_ids":[]}',
        b'{"schema_version":1,"items":[],"withdrawn_ids":[1]}',
    ],
)
async def test_invalid_release_snapshot_falls_back_to_launch_catalog(
    client, monkeypatch, tmp_path, payload
):
    with pytest.raises(ValueError):
        ProductUpdateCatalog.from_snapshot(payload)
    snapshot = tmp_path / "product-updates.json"
    snapshot.write_bytes(payload)
    monkeypatch.setattr(distribution, "SNAPSHOT", snapshot)
    monkeypatch.setenv("DOGRAH_UPDATES_MODE", "bundled")
    await distribution.sync_product_updates({})
    initial = ProductUpdateCatalog.from_snapshot(
        distribution.LAUNCH_CATALOG.read_bytes()
    )
    feed = (await client.get("/updates")).json()
    assert [i["title"] for i in feed["items"]] == [
        p.title for p in reversed(initial.items)
    ]


def test_release_snapshot_allows_deliberate_withdrawals():
    snapshot = catalog(withdrawn=[1, 2])
    assert (
        ProductUpdateCatalog.from_snapshot(snapshot.model_dump_json().encode())
        == snapshot
    )


async def test_visit_acknowledges_the_latest_eligible_post_across_pages(
    client, monkeypatch
):
    monkeypatch.setattr(
        distribution, "enabled_features", AsyncMock(return_value=frozenset())
    )
    monkeypatch.setattr(distribution, "is_hosted", lambda: False)
    monkeypatch.setattr(distribution, "APP_VERSION", "1.55.0")
    await client.post("/updates", json=DRAFT)
    eligible = (await client.post("/updates", json=DRAFT)).json()["id"]
    hidden = [
        {"required_feature": "live_calls"},
        {"notify": False},
        {"audience": "cloud"},
        {"min_version": "2.0.0"},
    ]
    for i in range(PAGE_SIZE):
        await client.post("/updates", json={**DRAFT, **hidden[i % len(hidden)]})
    page = (await client.get("/updates")).json()
    assert page["has_more"] and page["new_count"] == 2
    assert all(not p["is_new"] and p["id"] > eligible for p in page["items"])
    assert page["latest_unread_id"] == eligible

    response = await client.post(
        "/updates/acknowledge",
        json={"action": "seen", "through_id": page["latest_unread_id"]},
    )
    assert response.status_code == 200
    status = (await client.get("/updates/status")).json()
    assert status["new_count"] == status["notice_count"] == 0
    assert (await client.get("/updates")).json()["latest_unread_id"] is None
    # The visit must not consume announcements for a later stack version.
    monkeypatch.setattr(distribution, "APP_VERSION", "2.0.0")
    assert (await client.get("/updates/status")).json()["notice_count"] > 0


async def test_missing_bundled_catalogs_warn_and_keep_imported_posts(
    client, monkeypatch, tmp_path
):
    monkeypatch.setenv("DOGRAH_UPDATES_MODE", "bundled")
    monkeypatch.setattr(distribution, "SNAPSHOT", tmp_path / "missing.json")
    monkeypatch.setattr(
        distribution, "LAUNCH_CATALOG", tmp_path / "missing-launch.json"
    )
    log = Mock()
    monkeypatch.setattr(distribution, "logger", log)
    await db_client.import_product_updates(catalog(catalog_item(99)))
    await distribution.sync_product_updates({})
    log.warning.assert_called_once()
    assert "bundled" in log.warning.call_args.args[0]
    assert (await client.get("/updates/status")).json()["latest_title"] == "Update 99"
