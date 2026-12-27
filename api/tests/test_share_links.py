"""Share links use real workspace permissions, model configuration and sessions."""

import base64
import uuid
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, WebSocketDisconnect
from PIL import Image
from PIL.PngImagePlugin import PngInfo
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.db.models import EmbedTokenModel, WorkflowModel, WorkflowRunModel
from api.routes.webrtc_signaling import SignalingManager, public_signaling_websocket
from api.services.auth.depends import ORGANIZATION_ROLE_ATTR
from api.services.configuration.model_connections import dograh_model_configuration_spec
from api.services.workflow import share_logos
from api.services.workflow.embed_session_service import (
    EmbedTokenInactiveError,
    resolve_embed_session,
)
from api.services.workflow.share_links import cap_call_seconds, suggested_variables
from api.services.workflow.share_logos import _normalize, sweep_share_logos


@pytest.fixture(autouse=True)
def quiet_side_effects(monkeypatch):
    monkeypatch.setattr(
        "api.routes.workflow_share_links.capture_tenant_event", AsyncMock()
    )
    monkeypatch.setattr(
        "api.routes.public_embed.allow_share_init", AsyncMock(return_value=True)
    )


async def agent(db, role="owner", models=True):
    slug = uuid.uuid4().hex
    user, _ = await db.get_or_create_user_by_provider_id(f"link-user-{slug}")
    org, _ = await db.get_or_create_organization_by_provider_id(
        f"link-org-{slug}", user.id
    )
    await db.update_user_selected_organization(user.id, org.id)
    if models:
        await db.bootstrap_default_model_configuration(
            org.id,
            connection_name="Example",
            provider="dograh",
            credentials={"api_key": "fake"},
            configuration_name="Default",
            configuration_for=dograh_model_configuration_spec,
        )
    workflow = await db.create_workflow(
        name="Front desk",
        workflow_definition={
            "nodes": [
                {
                    "data": {
                        "prompt": "Welcome to {{company}} in {{initial_context.city | town}}!",
                        "greeting": "Hello {{visitor}}.",
                    }
                }
            ]
        },
        user_id=user.id,
        organization_id=org.id,
    )
    user = await db.get_user_by_id(user.id)
    setattr(user, ORGANIZATION_ROLE_ATTR, role)
    return user, f"/api/v1/workflow/{workflow.id}/share-links"


@pytest.fixture
def logo_store(monkeypatch):
    objects = {}
    modified = {}

    async def save(key, image):
        modified[key] = datetime.now(UTC)
        objects[key] = image
        return True

    async def metadata(key):
        if key in objects:
            return {"size": len(objects[key]), "modified_at": modified[key]}
        return None

    async def files(prefix):
        for key in list(objects):
            if key.startswith(prefix):
                yield key, modified[key]

    async def delete(key):
        del objects[key]
        del modified[key]

    async def download(key, path):
        if key not in objects:
            return False
        Path(path).write_bytes(objects[key])
        return True

    monkeypatch.setattr(
        "api.services.workflow.share_logos.storage_fs",
        SimpleNamespace(
            acreate_file_from_bytes=save,
            aget_file_metadata=metadata,
            adownload_file=download,
            aiter_files=files,
            adelete_file=delete,
        ),
    )
    return objects


def _logo(color="red", fmt="PNG", **options):
    source = BytesIO()
    Image.new("RGB", (1200, 300), color).save(source, format=fmt, **options)
    return {"file": ("logo.png", source.getvalue(), "image/png")}


@pytest.mark.parametrize("color, needs_background", [("white", True), ("black", False)])
def test_only_light_transparent_logos_get_a_contrasting_background(
    color, needs_background
):
    image = Image.new("RGBA", (100, 40))
    image.paste(color, (5, 5, 95, 35))
    source = BytesIO()
    image.save(source, format="PNG")
    with Image.open(BytesIO(_normalize(source.getvalue()))) as logo:
        assert (
            logo.getpixel((10, logo.height // 2)) == (20, 44, 45, 255)
        ) is needs_background
        assert logo.getpixel((logo.width // 2, logo.height // 2)) == image.getpixel(
            (50, 20)
        )


def test_opaque_light_wordmark_gets_contrast_without_recoloring_its_pixels():
    image = Image.new("RGB", (100, 40), "white")
    image.paste("#eeeeee", (5, 5, 95, 35))
    source = BytesIO()
    image.save(source, format="PNG")
    with Image.open(BytesIO(_normalize(source.getvalue()))) as logo:
        assert logo.getpixel((10, logo.height // 2)) == (20, 44, 45, 255)
        assert logo.getpixel((logo.width // 2, logo.height // 2)) == (
            238,
            238,
            238,
            255,
        )


async def test_logos_can_be_duplicated_replaced_and_removed_independently(
    test_client_factory, db_session, logo_store
):
    user, url = await agent(db_session)
    private = PngInfo()
    private.add_text("Comment", "Private metadata")
    async with test_client_factory(user) as client:
        logo = await client.post(f"{url}/logos", files=_logo(pnginfo=private))
        assert logo.status_code == 201
        logo_id = logo.json()
        publisher_preview = await client.get(f"{url}/logos/{logo_id}")
        assert publisher_preview.headers["cache-control"] == "private, no-store"
        saved = publisher_preview.json()
        assert saved.startswith("data:image/png;base64,")
        image = base64.b64decode(saved.split(",")[1])
        assert b"Private metadata" not in image
        with Image.open(BytesIO(image)) as png:
            assert png.size == (512, 128)
            assert png.format == "PNG"

        settings = {"name": "Private", "display_name": "Clinic", "logo_id": logo_id}
        link = (await client.post(url, json=settings)).json()
        duplicate = (await client.post(url, json={**settings, "name": "Copy"})).json()
        assert len(logo_store) == 1
        target = f"{url}/{link['id']}"
        config = f"/api/v1/public/embed/config/{link['token']}"
        other = f"/api/v1/public/embed/config/{duplicate['token']}"
        expected = {"display_name": "Clinic", "description": "", "logo_data_url": saved}
        assert (await client.get(config)).json()["share_preview"] == expected
        assert (await client.patch(target, json={"active": False})).status_code == 204
        assert (await client.get(config)).status_code == 403
        assert (await client.get(f"{url}/logos/{logo_id}")).json() == saved
        assert (await client.patch(target, json={"active": True})).status_code == 204
        # Saving from an older editor that omits logo_id must keep the logo.
        await client.patch(target, json={"name": "Rename", "display_name": "Clinic"})
        assert (await client.get(config)).json()["share_preview"] == expected
        replacement = await client.post(f"{url}/logos", files=_logo("blue", "JPEG"))
        update = await client.patch(
            target, json={**settings, "logo_id": replacement.json()}
        )
        assert update.status_code == 204
        assert (await client.get(config)).json()["share_preview"][
            "logo_data_url"
        ] != saved
        assert (await client.get(other)).json()["share_preview"] == expected
        assert (
            await client.patch(target, json={**settings, "logo_id": None})
        ).status_code == 204
        assert "logo_data_url" not in (await client.get(config)).json()["share_preview"]
        assert (await client.get(other)).json()["share_preview"] == expected
        logo_store.clear()
        preview = (await client.get(other)).json()["share_preview"]
        assert preview == {"display_name": "Clinic", "description": ""}


async def test_logo_cleanup_keeps_disabled_duplicates_until_the_last_reference_is_gone(
    test_client_factory, db_session, logo_store
):
    user, url = await agent(db_session)
    async with test_client_factory(user) as client:

        async def upload(color):
            result = await client.post(f"{url}/logos", files=_logo(color))
            assert result.status_code == 201
            return result.json()

        first = await upload("red")
        settings = {"name": "Original", "logo_id": first}
        original = (await client.post(url, json=settings)).json()
        copy = (await client.post(url, json={**settings, "name": "Copy"})).json()
        source = f"{url}/{original['id']}"
        duplicate = f"{url}/{copy['id']}"
        assert (
            await client.patch(duplicate, json={"active": False})
        ).status_code == 204

        replacement = await upload("blue")
        update = {**settings, "logo_id": replacement}
        assert (await client.patch(source, json=update)).status_code == 204
        abandoned = await upload("green")
        assert (await client.post(url, json={"logo_id": abandoned})).status_code == 422

        # Use a fixed future cutoff without waiting for the daily worker.
        assert await sweep_share_logos({}) == 0
        later = datetime.now(UTC) + timedelta(days=2)
        assert await sweep_share_logos({}, now=later) == 1
        assert (await client.get(f"{url}/logos/{abandoned}")).status_code == 404
        assert (await client.get(f"{url}/logos/{first}")).status_code == 200
        assert (await client.get(f"{url}/logos/{replacement}")).status_code == 200

        assert (
            await client.patch(source, json={**settings, "logo_id": None})
        ).status_code == 204
        assert await sweep_share_logos({}, now=later) == 1
        assert (await client.get(f"{url}/logos/{replacement}")).status_code == 404
        assert (await client.delete(duplicate)).status_code == 204
        assert await sweep_share_logos({}, now=later) == 1
        assert not logo_store
        assert await sweep_share_logos({}, now=later) == 0


async def test_logo_cleanup_skips_refreshed_keys_and_unrelated_objects(
    test_client_factory, db_session, logo_store, monkeypatch
):
    user, url = await agent(db_session)
    async with test_client_factory(user) as client:
        uploaded = await client.post(f"{url}/logos", files=_logo())
        assert uploaded.status_code == 201
        key = next(iter(logo_store))

        async def stale_listing(prefix):
            assert prefix == "share-logos/"
            old = datetime.now(UTC) - timedelta(days=2)
            yield key, old
            yield key + ".backup", old
            yield "recordings/clip.wav", old

        fs = share_logos.storage_fs
        monkeypatch.setattr(fs, "aiter_files", stale_listing)
        metadata = AsyncMock(wraps=fs.aget_file_metadata)
        monkeypatch.setattr(fs, "aget_file_metadata", metadata)
        assert await sweep_share_logos({}) == 0
        metadata.assert_awaited_once_with(key)
        assert key in logo_store


async def test_logo_access_requires_publish_and_is_scoped_to_the_workflow(
    test_client_factory, db_session, logo_store
):
    user, url = await agent(db_session)
    other, theirs = await agent(db_session)
    viewer, readonly = await agent(db_session, role="viewer")
    async with test_client_factory(user) as client:
        upload = await client.post(f"{url}/logos", files=_logo(fmt="WEBP"))
        assert upload.status_code == 201
        logo_id = upload.json()
    async with test_client_factory(other) as client:
        assert (await client.get(f"{url}/logos/{logo_id}")).status_code == 404
        assert (await client.get(f"{theirs}/logos/{logo_id}")).status_code == 404
        settings = {"name": "Link", "logo_id": logo_id}
        assert (await client.post(theirs, json=settings)).status_code == 422
        link = (await client.post(theirs, json={"name": "Link"})).json()
        target = f"{theirs}/{link['id']}"
        assert (await client.patch(target, json=settings)).status_code == 422
    async with test_client_factory(viewer) as client:
        assert (
            await client.post(f"{readonly}/logos", files=_logo())
        ).status_code == 403
        assert (await client.get(f"{readonly}/logos/{logo_id}")).status_code == 403
    assert len(logo_store) == 1


async def test_invalid_share_logos_are_never_stored(
    test_client_factory, db_session, logo_store
):
    user, url = await agent(db_session)
    async with test_client_factory(user) as client:
        for raw, status in [
            (b"<svg/>", 422),
            (b"\x89PNG\r\n\x1a\n", 422),
            (b"x" * (2 * 1024 * 1024 + 1), 413),
        ]:
            files = {"file": ("logo.png", raw, "image/png")}
            assert (
                await client.post(f"{url}/logos", files=files)
            ).status_code == status
        frames = [Image.new("RGB", (1200, 300), "blue")]
        animated = _logo(save_all=True, append_images=frames)
        assert (await client.post(f"{url}/logos", files=animated)).status_code == 422
        body = {"name": "Invalid", "logo_id": "../other"}
        assert (await client.post(url, json=body)).status_code == 422
        assert not logo_store


@pytest.mark.parametrize("prefix", ["", "{% if true %}{% endif %}"])
def test_suggestions_exclude_system_names_in_both_template_syntaxes(prefix):
    prompt = prefix + (
        "{{range}} {{initial_context.range}} {{initial_context}} "
        "{{gathered_context}} {{company}}"
    )
    workflow = SimpleNamespace(
        released_definition=SimpleNamespace(
            workflow_json={"nodes": [{"data": {"prompt": prompt}}]}
        )
    )
    assert suggested_variables(workflow) == ["company"]


def test_suggestions_ignore_jinja_locals_and_keep_optional_variables():
    prompt = (
        "{% set label = company %}{{ label }} "
        "{% for name in names %}{{ name | default('guest') }}{% endfor %} "
        "{{ initial_context.city }} {{ department | default('sales') }}"
    )
    workflow = SimpleNamespace(
        released_definition=SimpleNamespace(
            workflow_json={"nodes": [{"data": {"prompt": prompt}}]}
        )
    )
    assert suggested_variables(workflow) == ["city", "company", "department", "names"]


async def test_creation_charges_only_after_locking_the_workflow(
    test_client_factory, db_session, monkeypatch
):
    user, url = await agent(db_session)
    consume = AsyncMock()
    monkeypatch.setattr(
        "api.routes.workflow_share_links.account_policy.consume", consume
    )
    async with test_client_factory(user) as client:
        with monkeypatch.context() as patch:
            patch.setattr(
                db_session, "_lock_embed_workflow", AsyncMock(return_value=False)
            )
            assert (await client.post(url, json={"name": "Test"})).status_code == 404
        consume.assert_not_awaited()
        assert (await client.post(url, json={"name": "Test"})).status_code == 201
        consume.assert_awaited_once_with(
            "embed.create", user.selected_organization_id, user=user
        )


async def test_unpublished_share_is_unavailable_for_both_preview_and_init(
    test_client_factory, db_session, async_session
):
    user, url = await agent(db_session)
    async with test_client_factory(user) as client:
        link = (await client.post(url, json={"name": "Test"})).json()
        row = await async_session.get(EmbedTokenModel, link["id"])
        workflow = await async_session.get(WorkflowModel, row.workflow_id)
        workflow.released_definition_id = None
        await async_session.flush()
        async_session.expire(workflow, ["released_definition"])
        config = await client.get(f"/api/v1/public/embed/config/{link['token']}")
        init = await client.post(
            "/api/v1/public/embed/init", json={"token": link["token"]}
        )
        assert config.status_code == init.status_code == 403
        assert "share_preview" not in config.json()


async def test_independent_links_and_widget(test_client_factory, db_session):
    user, url = await agent(db_session)
    widget_url = url.replace("share-links", "embed-token")
    async with test_client_factory(user) as client:
        assert (await client.get(url)).json() == {
            "agent_name": "Front desk",
            "links": [],
            "variables": ["city", "company", "visitor"],
        }
        widget = (await client.post(widget_url, json={})).json()
        first = (await client.post(url, json={"name": "First"})).json()
        second = (await client.post(url, json={"name": "Second"})).json()
        assert len({first["token"], second["token"], widget["token"]}) == 3
        assert len(first["token"]) == 32
        assert (await client.get(url)).json()["links"] == [second, first]
        target = f"{url}/{first['id']}"
        config = f"/api/v1/public/embed/config/{first['token']}"
        session = (
            await client.post(
                "/api/v1/public/embed/init", json={"token": first["token"]}
            )
        ).json()
        assert (await client.patch(target, json={"active": False})).status_code == 204
        with pytest.raises(EmbedTokenInactiveError):
            await resolve_embed_session(session["session_token"], "")
        assert (await client.get(config)).status_code == 403
        assert (
            await client.get(f"/api/v1/public/embed/config/{second['token']}")
        ).status_code == 200
        assert (await client.get(widget_url)).json()["token"] == widget["token"]
        await client.delete(widget_url)
        assert (await client.patch(target, json={"active": True})).status_code == 204
        assert (await client.get(config)).status_code == 200
        assert (await client.delete(target)).status_code == 204
        assert (await client.get(config)).status_code == 404
        assert (await client.get(url)).json()["links"] == [second]


async def test_public_previews_are_independent_of_agent_and_private_names(
    test_client_factory, db_session, db_connection, monkeypatch
):
    user, url = await agent(db_session)
    # Close each session like the app does. A single test session can serve
    # the published definition from memory even if a rename didn't load it.
    monkeypatch.setattr(
        db_session,
        "async_session",
        async_sessionmaker(db_connection, join_transaction_mode="create_savepoint"),
    )
    async with test_client_factory(user) as client:
        preview = {"display_name": "Reception", "description": "Ask about hours."}
        first = (await client.post(url, json={"name": "Sales", **preview})).json()
        second = (await client.post(url, json={"name": "QA"})).json()
        public = "/api/v1/public/embed/config/"
        before = await client.get(public + first["token"])
        assert before.json()["share_preview"] == preview
        assert before.headers["cache-control"] == "private, no-store"
        assert "Front desk" not in before.text
        assert "Sales" not in before.text

        renamed = await client.put(
            url.removesuffix("/share-links"), json={"name": "Some Testing"}
        )
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["version_status"] == "published"
        assert (await client.get(url)).json()["agent_name"] == "Some Testing"
        default = {"display_name": "AI voice agent", "description": ""}
        for link, expected in [(first, preview), (second, default)]:
            config = await client.get(public + link["token"])
            assert config.json()["share_preview"] == expected
            assert "Some Testing" not in config.text
            assert "shared_agent_name" not in config.json()

        target = f"{url}/{second['id']}"
        updated = {"display_name": "  Appointments  ", "description": "Book a visit."}
        assert (
            await client.patch(target, json={"name": "Private demo", **updated})
        ).status_code == 204
        config = await client.get(public + second["token"])
        assert config.json()["share_preview"] == {
            "display_name": "Appointments",
            "description": "Book a visit.",
        }
        assert "Private demo" not in config.text
        assert (await client.get(public + first["token"])).json()[
            "share_preview"
        ] == preview
        saved = (await client.get(url)).json()["links"][0]
        assert (
            saved["display_name"] == "Appointments"
            and saved["description"] == "Book a visit."
        )
        assert (
            await client.patch(
                target,
                json={"name": "Private demo", "display_name": "  ", "description": ""},
            )
        ).status_code == 204
        assert (await client.get(public + second["token"])).json()[
            "share_preview"
        ] == default


async def test_public_preview_length_limits(test_client_factory, db_session):
    user, url = await agent(db_session)
    async with test_client_factory(user) as client:
        for field, limit in (("display_name", 80), ("description", 240)):
            response = await client.post(
                url, json={"name": "Demo", field: "a" * (limit + 1)}
            )
            assert response.status_code == 422
        assert (await client.get(url)).json()["links"] == []


async def test_private_context_attribution_and_call_counts(
    test_client_factory, db_session, async_session
):
    user, url = await agent(db_session)
    async with test_client_factory(user) as client:
        link = (
            await client.post(
                url,
                json={"name": "Internal demo", "context": {"company": "Example Corp"}},
            )
        ).json()
        config = await client.get(f"/api/v1/public/embed/config/{link['token']}")
        assert config.json()["share_preview"]["display_name"] == "AI voice agent"
        assert config.json()["settings"] == {"embedMode": "headless"}
        payload = {
            "token": link["token"],
            "context_variables": {"company": "tampered", "injected": "bad"},
        }
        init = await client.post("/api/v1/public/embed/init", json=payload)
        assert init.status_code == 200
        for response in [config, init]:
            assert "Front desk" not in response.text
            assert "Internal demo" not in response.text
            assert "Example Corp" not in response.text
        run = await async_session.get(WorkflowRunModel, init.json()["workflow_run_id"])
        assert (
            run.initial_context["company"] == "Example Corp"
            and "injected" not in run.initial_context
        )
        assert cap_call_seconds(120, run.annotations) == 120
        assert cap_call_seconds(3600, run.annotations) == 300
        assert cap_call_seconds(3600, {}) == 3600
        assert (await client.get(url)).json()["links"][0]["calls"] == 0
        assert await db_session.mark_workflow_run_running(
            run.id, user.selected_organization_id
        )
        assert (await client.get(url)).json()["links"][0]["calls"] == 1
        target = f"{url}/{link['id']}"
        assert (
            await client.patch(
                target, json={"name": "New", "context": {"company": "Updated"}}
            )
        ).status_code == 204
        later = (await client.post("/api/v1/public/embed/init", json=payload)).json()
        assert (
            await async_session.get(WorkflowRunModel, later["workflow_run_id"])
        ).initial_context["company"] == "Updated"
        assert (await client.delete(target)).status_code == 204
        runs, _ = await db_session.get_workflow_runs_by_workflow_id(
            run.workflow_id, organization_id=user.selected_organization_id
        )
        prior = next(r for r in runs if r.id == run.id)
        assert prior.annotations["embed"]["link_name"] == "Internal demo"
        assert prior.annotations["embed"]["link_id"] == link["id"]


async def test_permissions_scope_and_widget_isolation(test_client_factory, db_session):
    user, url = await agent(db_session)
    other, theirs = await agent(db_session)
    viewer, readonly = await agent(db_session, role="viewer")
    async with test_client_factory(user) as c:
        link = (await c.post(url, json={"name": "Private"})).json()
        widget = (
            await c.post(url.replace("share-links", "embed-token"), json={})
        ).json()
        assert (await c.delete(f"{url}/{widget['id']}")).status_code == 404
        assert (
            await c.patch(f"{url}/{widget['id']}", json={"active": False})
        ).status_code == 404
    async with test_client_factory(other) as c:
        assert (await c.get(url)).status_code == 404
        assert (await c.post(url, json={"name": "Other"})).status_code == 404
        for base in (url, theirs):
            target = f"{base}/{link['id']}"
            assert (await c.delete(target)).status_code == 404
            assert (await c.patch(target, json={"active": False})).status_code == 404
    async with test_client_factory(viewer) as c:
        assert (await c.get(readonly)).status_code == 403
        assert (await c.post(readonly, json={"name": "No"})).status_code == 403


async def test_rejects_invalid_context_and_missing_models(
    test_client_factory, db_session
):
    user, url = await agent(db_session, models=False)
    async with test_client_factory(user) as c:
        for key in (
            "direction",
            "greeting_override",
            "model_overrides",
            "call_id",
            "bad.key",
            "__proto__",
        ):
            response = await c.post(url, json={"name": "Demo", "context": {key: "bad"}})
            assert "reserved" in response.text
        response = await c.post(url, json={"name": "Demo"})
        assert response.status_code == 422 and "Models" in response.text
        assert (await c.get(url)).json()["links"] == []


async def test_revocation_and_outages(test_client_factory, db_session, monkeypatch):
    user, url = await agent(db_session)
    async with test_client_factory(user) as c:
        link = (await c.post(url, json={"name": "Demo"})).json()
        target = f"{url}/{link['id']}"
        monkeypatch.setattr(
            "api.routes.public_embed.allow_share_init", AsyncMock(return_value=False)
        )
        assert (
            await c.post("/api/v1/public/embed/init", json={"token": link["token"]})
        ).status_code == 429
        monkeypatch.setattr(
            "api.routes.workflow_share_links.require_embed_creator",
            AsyncMock(side_effect=HTTPException(503)),
        )
        assert (await c.get(url)).status_code == 503
        assert (await c.patch(target, json={"active": False})).status_code == 204
        monkeypatch.setattr(
            "api.routes.workflow_share_links.require_embed_creator",
            AsyncMock(side_effect=HTTPException(401)),
        )
        assert (await c.patch(target, json={"active": True})).status_code == 409
        assert (await c.get(url)).json()["links"][0]["unavailable"]
        assert (await c.delete(target)).status_code == 204


async def test_share_offer_reuses_handshake_referer(
    test_client_factory, db_session, async_session, monkeypatch
):
    user, url = await agent(db_session)
    async with test_client_factory(user) as client:
        link = (await client.post(url, json={"name": "Test"})).json()
        row = await async_session.get(EmbedTokenModel, link["id"])
        row.allowed_domains = ["example.test"]
        await async_session.flush()
        headers = {"referer": "https://example.test/page"}
        session = await client.post(
            "/api/v1/public/embed/init", json={"token": link["token"]}, headers=headers
        )
        token = session.json()["session_token"]
        ws = SimpleNamespace(
            accept=AsyncMock(),
            close=AsyncMock(),
            headers=headers,
            path_params={"session_token": token},
            receive_json=AsyncMock(
                side_effect=[{"type": "offer"}, WebSocketDisconnect()]
            ),
        )
        manager = SignalingManager()
        manager._handle_message = AsyncMock()
        monkeypatch.setattr("api.routes.webrtc_signaling.signaling_manager", manager)
        await public_signaling_websocket(ws, token)
        manager._handle_message.assert_awaited_once()
        ws.close.assert_not_awaited()


async def test_disabled_after_handshake_blocks_offer(test_client_factory, db_session):
    user, url = await agent(db_session)
    async with test_client_factory(user) as c:
        link = (await c.post(url, json={"name": "Temporary"})).json()
        session = (
            await c.post("/api/v1/public/embed/init", json={"token": link["token"]})
        ).json()

        async def receive_offer():
            assert (
                await c.patch(f"{url}/{link['id']}", json={"active": False})
            ).status_code == 204
            return {"type": "offer"}

        ws = SimpleNamespace(
            accept=AsyncMock(),
            close=AsyncMock(),
            headers={},
            path_params={"session_token": session["session_token"]},
            receive_json=receive_offer,
        )
        manager = SignalingManager()
        manager._handle_message = AsyncMock()
        await manager.handle_websocket(
            ws,
            session["config"]["workflow_id"],
            session["workflow_run_id"],
            user,
            user.selected_organization_id,
            call_concurrency_source="share_link",
        )
        ws.close.assert_awaited_once_with(code=1008, reason="Share unavailable")
        manager._handle_message.assert_not_awaited()


async def test_legacy_limit_is_not_reset_by_editing(
    test_client_factory, db_session, async_session
):
    user, url = await agent(db_session)
    async with test_client_factory(user) as c:
        link = (await c.post(url, json={"name": "Demo"})).json()
        legacy = await async_session.get(EmbedTokenModel, link["id"])
        legacy.settings = {"title": "Old demo", "sharer": "Owner"}
        legacy.usage_limit = 1
        await async_session.flush()
        assert (await c.get(url)).json()["links"][0]["name"] == "Old demo"
        config = await c.get(f"/api/v1/public/embed/config/{link['token']}")
        assert config.json()["share_preview"]["display_name"] == "AI voice agent"
        assert "Old demo" not in config.text and "Front desk" not in config.text
        assert (
            await c.post("/api/v1/public/embed/init", json={"token": link["token"]})
        ).status_code == 200
        target = f"{url}/{link['id']}"
        assert (await c.patch(target, json={"name": "Renamed"})).status_code == 204
        assert (await c.patch(target, json={"active": True})).status_code == 409
        assert (await c.get(url)).json()["links"][0]["unavailable"]
        assert (
            await c.get(f"/api/v1/public/embed/config/{link['token']}")
        ).status_code == 403
        assert (
            await c.post("/api/v1/public/embed/init", json={"token": link["token"]})
        ).status_code == 403
