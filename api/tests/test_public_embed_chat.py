"""Tests for the public embed chat surface.

Covers the /init widget-type branch (chat vs voice), the public chat message
endpoints, and — most importantly — the allowlist projection: public responses
must never carry checkpoint (serialized LLM context incl. system prompt),
events (raw exception text), usage, or run context fields.
"""

import asyncio
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

from api.enums import CallType
from api.routes.public_embed import PublicEmbedCORSMiddleware
from api.routes.public_embed import router as public_embed_router
from api.routes.public_embed_chat import router as public_embed_chat_router
from api.services.workflow.embed_context import MAX_VALUE_LENGTH
from api.services.workflow.embed_session_service import (
    authorize_embed_workflow_run_start,
)
from api.services.workflow.embed_text_chat_service import (
    EMBED_CHAT_MAX_TURNS,
    EmbedChatTurnLimitExceededError,
    append_embed_text_chat_message,
    build_public_chat_session_response,
)
from api.services.workflow.text_chat_session_service import (
    TextChatSessionExecutionError,
    TextChatSessionRevisionConflictError,
)

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://app.dograh.com"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(PublicEmbedCORSMiddleware, api_prefix="/api/v1")
app.include_router(public_embed_router, prefix="/api/v1")
app.include_router(public_embed_chat_router, prefix="/api/v1")
client = TestClient(app, raise_server_exceptions=False)

ORIGIN = "https://mysite.vercel.app"

_CHAT_TOKEN = SimpleNamespace(
    id=10,
    is_active=True,
    expires_at=None,
    allowed_domains=[],
    workflow_id=1,
    organization_id=11,
    created_by=7,
    usage_limit=None,
    usage_count=0,
    settings={"widgetType": "chat"},
    kind="widget",
)

_VOICE_TOKEN = SimpleNamespace(
    id=20,
    is_active=True,
    expires_at=None,
    allowed_domains=[],
    workflow_id=1,
    organization_id=11,
    created_by=7,
    usage_limit=None,
    usage_count=0,
    settings={"widgetType": "voice"},
    kind="widget",
)

_RESTRICTED_TOKEN = SimpleNamespace(
    id=30,
    is_active=True,
    expires_at=None,
    allowed_domains=["allowed.example.com"],
    workflow_id=1,
    organization_id=11,
    created_by=7,
    usage_limit=None,
    usage_count=0,
    settings={"widgetType": "chat"},
)

_INACTIVE_TOKEN = SimpleNamespace(
    id=40,
    is_active=False,
    expires_at=None,
    allowed_domains=[],
    workflow_id=1,
    organization_id=11,
    created_by=7,
    usage_limit=None,
    usage_count=0,
    settings={"widgetType": "chat"},
)

_TOKENS_BY_ID = {
    t.id: t for t in (_CHAT_TOKEN, _VOICE_TOKEN, _RESTRICTED_TOKEN, _INACTIVE_TOKEN)
}

# A turn as persisted by the session service — carrying everything the public
# response must strip.
_SENSITIVE_TURN = {
    "id": "turn_abc123",
    "status": "completed",
    "created_at": "2026-07-31T00:00:00+00:00",
    "user_message": {"text": "hi", "created_at": "2026-07-31T00:00:00+00:00"},
    "assistant_message": {
        "text": "Hello! How can I help?",
        "created_at": "2026-07-31T00:00:01+00:00",
    },
    "events": [
        {
            "type": "execution_error",
            "payload": {"message": "Traceback: secret internals"},
        }
    ],
    "usage": {"prompt_tokens": 42},
    "checkpoint_after_turn": {
        "messages": [{"role": "system", "content": "SECRET SYSTEM PROMPT"}]
    },
}

_GREETING_TURN = {
    "id": "turn_greet01",
    "status": "completed",
    "created_at": "2026-07-31T00:00:00+00:00",
    "user_message": None,
    "assistant_message": {
        "text": "Hi, I'm your agent.",
        "created_at": "2026-07-31T00:00:01+00:00",
    },
    "events": [],
    "usage": {},
    "checkpoint_after_turn": {"messages": []},
}


def _text_session(
    *,
    turns=None,
    status="idle",
    revision=3,
    state="running",
    is_completed=False,
    workflow_id=1,
    mode="textchat",
    run_id=123,
):
    return SimpleNamespace(
        revision=revision,
        session_data={"status": status, "turns": list(turns or [])},
        workflow_run=SimpleNamespace(
            id=run_id,
            workflow_id=workflow_id,
            mode=mode,
            state=state,
            is_completed=is_completed,
        ),
    )


class _QuotaResult(SimpleNamespace):
    pass


def _quota(has_quota=True):
    return _QuotaResult(has_quota=has_quota, error_message="quota exceeded")


@pytest.fixture(autouse=True)
def _patch_db(monkeypatch):
    async def _get_token(token):
        return {
            "chat": _CHAT_TOKEN,
            "voice": _VOICE_TOKEN,
            "restricted": _RESTRICTED_TOKEN,
            "inactive": _INACTIVE_TOKEN,
        }.get(token)

    async def _get_token_by_id(token_id):
        return _TOKENS_BY_ID.get(token_id)

    async def _get_session(session_token):
        if session_token == "session-chat":
            return SimpleNamespace(
                embed_token_id=_CHAT_TOKEN.id, expires_at=None, workflow_run_id=123
            )
        if session_token == "session-restricted":
            return SimpleNamespace(
                embed_token_id=_RESTRICTED_TOKEN.id,
                expires_at=None,
                workflow_run_id=123,
            )
        if session_token == "session-inactive":
            return SimpleNamespace(
                embed_token_id=_INACTIVE_TOKEN.id, expires_at=None, workflow_run_id=123
            )
        if session_token == "session-expired":
            return SimpleNamespace(
                embed_token_id=_CHAT_TOKEN.id,
                expires_at=datetime.now(UTC) - timedelta(minutes=1),
                workflow_run_id=123,
            )
        return None

    created_runs = []

    async def _create_workflow_run(**kwargs):
        created_runs.append(kwargs)
        return SimpleNamespace(id=123)

    async def _update_workflow_run(_run_id, **_kwargs):
        return SimpleNamespace(id=123)

    async def _get_workflow(*_args, **_kwargs):
        return SimpleNamespace(
            id=1,
            released_definition=SimpleNamespace(id=55, template_context_variables={}),
            current_definition=None,
            template_context_variables={},
        )

    async def _get_user(_user_id):
        return SimpleNamespace(id=7)

    async def _noop(*_args, **_kwargs):
        return None

    async def _allow(*_args, **_kwargs):
        return True

    for target, fake in [
        ("get_embed_token_by_token", _get_token),
        ("get_embed_token_by_id", _get_token_by_id),
        ("get_embed_session_by_token", _get_session),
        ("create_workflow_run", _create_workflow_run),
        ("update_workflow_run", _update_workflow_run),
        ("get_workflow", _get_workflow),
        ("get_user_by_id", _get_user),
        ("close_unstarted_session", _noop),
    ]:
        monkeypatch.setattr(f"api.routes.public_embed.db_client.{target}", fake)
    monkeypatch.setattr(
        "api.services.workflow.embed_session_service.db_client.get_user_by_id",
        _get_user,
    )

    async def _authorize(**_kwargs):
        return _quota(True)

    monkeypatch.setattr(
        "api.services.workflow.embed_session_service.authorize_workflow_run_start",
        _authorize,
    )
    monkeypatch.setattr("api.routes.public_embed.allow_embed_chat_init", _allow)
    monkeypatch.setattr(
        "api.services.workflow.embed_text_chat_service.allow_embed_chat_message",
        _allow,
    )

    async def _start_chat(**_kwargs):
        return _text_session(turns=[_GREETING_TURN], revision=2)

    monkeypatch.setattr("api.routes.public_embed.start_embed_text_chat", _start_chat)

    yield SimpleNamespace(created_runs=created_runs)


def _patch_chat_text_session(monkeypatch, text_session):
    async def _get(_run_id, organization_id=None):
        assert organization_id == 11
        return text_session

    monkeypatch.setattr(
        "api.services.workflow.embed_text_chat_service.db_client.get_workflow_run_text_session",
        _get,
    )


def _assert_embed_cors(resp, origin: str):
    assert resp.headers.get("access-control-allow-origin") == origin
    assert "origin" in {
        value.strip().lower() for value in resp.headers.get("vary", "").split(",")
    }


# ---------------------------------------------------------------------------
# /init widget-type branching
# ---------------------------------------------------------------------------


def test_init_chat_token_creates_textchat_run(_patch_db):
    resp = client.post(
        "/api/v1/public/embed/init",
        headers={"Origin": ORIGIN},
        json={"token": "chat", "context_variables": {"name": "Ada"}},
    )
    assert resp.status_code == 200
    _assert_embed_cors(resp, ORIGIN)

    assert len(_patch_db.created_runs) == 1
    kwargs = _patch_db.created_runs[0]
    assert kwargs["mode"] == "textchat"
    assert kwargs["call_type"] == CallType.INBOUND
    # Text-chat runs must not carry a webrtc transport provider.
    assert "provider" not in kwargs["initial_context"]
    assert kwargs["initial_context"]["name"] == "Ada"

    body = resp.json()
    assert body["widget_type"] == "chat"
    assert body["chat_session"]["revision"] == 2
    assert (
        body["chat_session"]["turns"][0]["assistant_message"]["text"]
        == "Hi, I'm your agent."
    )


def test_init_voice_token_keeps_smallwebrtc(_patch_db):
    resp = client.post(
        "/api/v1/public/embed/init",
        headers={"Origin": ORIGIN},
        json={"token": "voice"},
    )
    assert resp.status_code == 200

    kwargs = _patch_db.created_runs[0]
    assert kwargs["mode"] == "smallwebrtc"
    assert kwargs["call_type"] == CallType.INBOUND
    assert kwargs["initial_context"]["provider"] == "smallwebrtc"
    assert kwargs["initial_context"]["direction"] == "inbound"

    body = resp.json()
    assert body["widget_type"] == "voice"
    assert body["chat_session"] is None


def test_init_sanitizes_context_variables(_patch_db):
    resp = client.post(
        "/api/v1/public/embed/init",
        headers={"Origin": ORIGIN},
        json={
            "token": "voice",
            "context_variables": {
                "  customer_name  ": "Abhishek",
                "provider": "twilio",
                "direction": "outbound",
                "bio": "a" * (MAX_VALUE_LENGTH + 500),
            },
        },
    )
    assert resp.status_code == 200

    initial_context = _patch_db.created_runs[0]["initial_context"]
    assert initial_context["customer_name"] == "Abhishek"
    # The host page can't rewrite the transport the backend picked.
    assert initial_context["provider"] == "smallwebrtc"
    # Nor can visitor context reclassify an embedded voice call as outbound.
    assert initial_context["direction"] == "inbound"
    assert len(initial_context["bio"]) == MAX_VALUE_LENGTH


def test_init_rejects_exhausted_usage_reservation(monkeypatch, _patch_db):
    async def _exhausted(*_args, **_kwargs):
        from api.db.embed_token_client import EmbedUsageUnavailable

        raise EmbedUsageUnavailable()

    monkeypatch.setattr(
        "api.routes.public_embed.db_client.create_workflow_run", _exhausted
    )

    resp = client.post(
        "/api/v1/public/embed/init",
        headers={"Origin": ORIGIN},
        json={"token": "chat"},
    )

    assert resp.status_code == 403
    assert _patch_db.created_runs == []


def test_init_chat_rate_limit_429(monkeypatch, _patch_db):
    async def _rate_limited(_embed_token_id):
        return False

    monkeypatch.setattr("api.routes.public_embed.allow_embed_chat_init", _rate_limited)

    resp = client.post(
        "/api/v1/public/embed/init",
        headers={"Origin": ORIGIN},
        json={"token": "chat"},
    )

    assert resp.status_code == 429
    assert _patch_db.created_runs == []


def test_init_chat_quota_exhausted_402(monkeypatch):
    close = AsyncMock(side_effect=RuntimeError("cleanup unavailable"))
    monkeypatch.setattr(
        "api.routes.public_embed.db_client.close_unstarted_session", close
    )

    async def _authorize(**_kwargs):
        return _quota(False)

    started = []

    async def _start_chat(**kwargs):
        started.append(kwargs)
        return _text_session()

    monkeypatch.setattr(
        "api.routes.public_embed.authorize_embed_workflow_run_start", _authorize
    )
    monkeypatch.setattr("api.routes.public_embed.start_embed_text_chat", _start_chat)

    resp = client.post(
        "/api/v1/public/embed/init",
        headers={"Origin": ORIGIN},
        json={"token": "chat"},
    )
    assert resp.status_code == 402
    # Quota is checked before any LLM spend.
    assert started == []
    assert close.await_count == 2


def test_init_chat_greeting_failure_returns_generic_500(monkeypatch):
    close = AsyncMock()
    monkeypatch.setattr(
        "api.routes.public_embed.db_client.close_unstarted_session", close
    )

    async def _start_chat(**_kwargs):
        raise TextChatSessionExecutionError("Traceback: secret internals")

    monkeypatch.setattr("api.routes.public_embed.start_embed_text_chat", _start_chat)

    resp = client.post(
        "/api/v1/public/embed/init",
        headers={"Origin": ORIGIN},
        json={"token": "chat"},
    )
    assert resp.status_code == 500
    assert "secret" not in resp.text
    close.assert_awaited_once_with(123, 11)


# ---------------------------------------------------------------------------
# Public projection (the security boundary)
# ---------------------------------------------------------------------------


def test_get_chat_session_returns_lean_projection(monkeypatch):
    _patch_chat_text_session(
        monkeypatch, _text_session(turns=[_SENSITIVE_TURN], revision=5)
    )

    resp = client.get(
        "/api/v1/public/embed/chat/session-chat",
        headers={"Origin": ORIGIN},
    )
    assert resp.status_code == 200
    _assert_embed_cors(resp, ORIGIN)

    body = resp.json()
    assert set(body.keys()) == {"revision", "state", "is_completed", "turns"}
    assert body["revision"] == 5
    assert body["state"] == "running"
    assert body["is_completed"] is False

    turn = body["turns"][0]
    assert set(turn.keys()) == {
        "id",
        "status",
        "user_message",
        "assistant_message",
        "assistant_messages",
    }
    assert set(turn["user_message"].keys()) == {"text", "created_at"}
    assert set(turn["assistant_message"].keys()) == {"text", "created_at"}
    # Nothing sensitive anywhere in the payload.
    assert "SECRET" not in resp.text
    assert "Traceback" not in resp.text


def test_projection_builder_strips_sensitive_fields():
    response = build_public_chat_session_response(
        _text_session(turns=[_SENSITIVE_TURN, _GREETING_TURN])
    )
    dumped = response.model_dump()
    assert set(dumped.keys()) == {"revision", "state", "is_completed", "turns"}
    for turn in dumped["turns"]:
        assert set(turn.keys()) == {
            "id",
            "status",
            "user_message",
            "assistant_message",
            "assistant_messages",
        }
    # The greeting turn has no user message.
    assert dumped["turns"][1]["user_message"] is None


# ---------------------------------------------------------------------------
# POST /end
# ---------------------------------------------------------------------------


def test_end_chat_session_happy_path(monkeypatch):
    captured = []

    async def _end(**kwargs):
        captured.append(kwargs)
        return _text_session(
            turns=[_GREETING_TURN],
            revision=4,
            state="completed",
            is_completed=True,
        )

    monkeypatch.setattr(
        "api.routes.public_embed_chat.end_embed_text_chat_session",
        _end,
    )

    resp = client.post(
        "/api/v1/public/embed/chat/session-chat/end",
        headers={"Origin": ORIGIN},
        json={"expected_revision": 3},
    )

    assert resp.status_code == 200
    _assert_embed_cors(resp, ORIGIN)
    assert captured == [
        {
            "session_token": "session-chat",
            "origin": ORIGIN,
            "expected_revision": 3,
        }
    ]
    assert resp.json()["state"] == "completed"
    assert resp.json()["is_completed"] is True


def test_end_chat_session_revision_conflict_409(monkeypatch):
    async def _end(**_kwargs):
        raise TextChatSessionRevisionConflictError(
            expected_revision=3, actual_revision=4
        )

    monkeypatch.setattr(
        "api.routes.public_embed_chat.end_embed_text_chat_session",
        _end,
    )

    resp = client.post(
        "/api/v1/public/embed/chat/session-chat/end",
        headers={"Origin": ORIGIN},
        json={"expected_revision": 3},
    )

    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "message": "Text chat session revision conflict",
        "expected_revision": 3,
        "actual_revision": 4,
    }


def test_end_chat_session_rejects_inactive_embed_token():
    resp = client.post(
        "/api/v1/public/embed/chat/session-inactive/end",
        headers={"Origin": ORIGIN},
        json={},
    )

    assert resp.status_code == 403


def test_options_chat_end_succeeds():
    resp = client.options(
        "/api/v1/public/embed/chat/session-chat/end",
        headers={
            "Origin": ORIGIN,
            "Access-Control-Request-Method": "POST",
        },
    )

    assert resp.status_code == 200
    _assert_embed_cors(resp, ORIGIN)


# ---------------------------------------------------------------------------
# POST /messages
# ---------------------------------------------------------------------------


def test_post_message_happy_path(monkeypatch):
    _patch_chat_text_session(monkeypatch, _text_session(turns=[_GREETING_TURN]))

    appended = []

    async def _append(**kwargs):
        appended.append(kwargs)
        reply_turn = {
            **_SENSITIVE_TURN,
            "id": "turn_reply1",
            "user_message": {
                "text": "hello",
                "created_at": "2026-07-31T00:01:00+00:00",
            },
        }
        return _text_session(turns=[_GREETING_TURN, reply_turn], revision=4)

    monkeypatch.setattr(
        "api.services.workflow.embed_text_chat_service.append_embed_text_chat_message",
        _append,
    )

    resp = client.post(
        "/api/v1/public/embed/chat/session-chat/messages",
        headers={"Origin": ORIGIN},
        json={"text": "hello", "expected_revision": 3},
    )
    assert resp.status_code == 200
    _assert_embed_cors(resp, ORIGIN)

    assert appended[0]["text"] == "hello"
    assert appended[0]["expected_revision"] == 3

    body = resp.json()
    assert body["revision"] == 4
    assert len(body["turns"]) == 2
    assert "SECRET" not in resp.text


@pytest.mark.parametrize("suffix", ["", "/stream"])
def test_post_message_revision_conflict_409(monkeypatch, suffix):
    _patch_chat_text_session(monkeypatch, _text_session())

    async def _append(**_kwargs):
        raise TextChatSessionRevisionConflictError(
            expected_revision=3, actual_revision=5
        )

    monkeypatch.setattr(
        "api.services.workflow.embed_text_chat_service.append_embed_text_chat_message",
        _append,
    )

    resp = client.post(
        f"/api/v1/public/embed/chat/session-chat/messages{suffix}",
        headers={"Origin": ORIGIN},
        json={"text": "hello", "expected_revision": 3},
    )
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["expected_revision"] == 3
    assert detail["actual_revision"] == 5


@pytest.mark.parametrize("suffix", ["", "/stream"])
def test_post_message_rate_limit_429(monkeypatch, suffix):
    _patch_chat_text_session(monkeypatch, _text_session())

    async def _rate_limited(_workflow_run_id):
        return False

    monkeypatch.setattr(
        "api.services.workflow.embed_text_chat_service.allow_embed_chat_message",
        _rate_limited,
    )

    resp = client.post(
        f"/api/v1/public/embed/chat/session-chat/messages{suffix}",
        headers={"Origin": ORIGIN},
        json={"text": "hello", "expected_revision": 3},
    )

    assert resp.status_code == 429


@pytest.mark.parametrize("suffix", ["", "/stream"])
def test_post_message_turn_cap_429(monkeypatch, suffix):
    _patch_chat_text_session(monkeypatch, _text_session())

    async def _append(**_kwargs):
        raise EmbedChatTurnLimitExceededError()

    monkeypatch.setattr(
        "api.services.workflow.embed_text_chat_service.append_embed_text_chat_message",
        _append,
    )

    resp = client.post(
        f"/api/v1/public/embed/chat/session-chat/messages{suffix}",
        headers={"Origin": ORIGIN},
        json={"text": "hello"},
    )
    assert resp.status_code == 429


@pytest.mark.parametrize("suffix", ["", "/stream"])
def test_post_message_quota_402(monkeypatch, suffix):
    _patch_chat_text_session(monkeypatch, _text_session())

    async def _authorize(**_kwargs):
        return _quota(False)

    monkeypatch.setattr(
        "api.services.workflow.embed_text_chat_service.authorize_embed_workflow_run_start",
        _authorize,
    )

    resp = client.post(
        f"/api/v1/public/embed/chat/session-chat/messages{suffix}",
        headers={"Origin": ORIGIN},
        json={"text": "hello"},
    )
    assert resp.status_code == 402


@pytest.mark.parametrize("suffix", ["", "/stream"])
def test_post_message_execution_error_generic_500(monkeypatch, suffix):
    _patch_chat_text_session(monkeypatch, _text_session())

    async def _append(**_kwargs):
        raise TextChatSessionExecutionError("Traceback: secret internals")

    monkeypatch.setattr(
        "api.services.workflow.embed_text_chat_service.append_embed_text_chat_message",
        _append,
    )

    resp = client.post(
        f"/api/v1/public/embed/chat/session-chat/messages{suffix}",
        headers={"Origin": ORIGIN},
        json={"text": "hello"},
    )
    assert resp.status_code == 500
    assert "secret" not in resp.text


@pytest.mark.parametrize("suffix", ["", "/stream"])
def test_post_message_completed_run_400(monkeypatch, suffix):
    _patch_chat_text_session(monkeypatch, _text_session(is_completed=True))

    resp = client.post(
        f"/api/v1/public/embed/chat/session-chat/messages{suffix}",
        headers={"Origin": ORIGIN},
        json={"text": "hello"},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "chat_completed"


@pytest.mark.parametrize("suffix", ["", "/stream"])
@pytest.mark.parametrize(
    "status,state", [("completed", "running"), ("error", "initialized")]
)
def test_post_message_completed_session_status_400(monkeypatch, suffix, status, state):
    _patch_chat_text_session(
        monkeypatch,
        _text_session(status=status, state=state, is_completed=False),
    )

    resp = client.post(
        f"/api/v1/public/embed/chat/session-chat/messages{suffix}",
        headers={"Origin": ORIGIN},
        json={"text": "hello"},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "chat_completed"


@pytest.mark.parametrize("suffix", ["", "/stream"])
def test_post_message_voice_run_400(monkeypatch, suffix):
    _patch_chat_text_session(monkeypatch, _text_session(mode="smallwebrtc"))

    resp = client.post(
        f"/api/v1/public/embed/chat/session-chat/messages{suffix}",
        headers={"Origin": ORIGIN},
        json={"text": "hello"},
    )
    assert resp.status_code == 400


def test_post_message_expired_session_403():
    resp = client.post(
        "/api/v1/public/embed/chat/session-expired/messages",
        headers={"Origin": ORIGIN},
        json={"text": "hello"},
    )
    assert resp.status_code == 403
    # Error responses must be CORS-readable so the widget can distinguish an
    # expired session from a network failure (raised HTTPExceptions bypass the
    # route's Response object; the middleware reflects ACAO instead).
    _assert_embed_cors(resp, ORIGIN)


def test_options_expired_session_preflight_succeeds():
    # Session-state problems must not fail the preflight — the browser would
    # surface them as an opaque network error. The real request returns the
    # readable 403 instead.
    resp = client.options(
        "/api/v1/public/embed/chat/session-expired/messages",
        headers={
            "Origin": ORIGIN,
            "Access-Control-Request-Method": "POST",
        },
    )
    assert resp.status_code == 200
    _assert_embed_cors(resp, ORIGIN)


def test_post_message_invalid_session_404():
    resp = client.post(
        "/api/v1/public/embed/chat/session-unknown/messages",
        headers={"Origin": ORIGIN},
        json={"text": "hello"},
    )
    assert resp.status_code == 404


def test_post_message_inactive_token_403():
    resp = client.post(
        "/api/v1/public/embed/chat/session-inactive/messages",
        headers={"Origin": ORIGIN},
        json={"text": "hello"},
    )
    assert resp.status_code == 403


def test_post_message_disallowed_origin_403():
    resp = client.post(
        "/api/v1/public/embed/chat/session-restricted/messages",
        headers={"Origin": "https://notallowed.example.com"},
        json={"text": "hello"},
    )
    assert resp.status_code == 403


def test_post_message_text_too_long_422():
    resp = client.post(
        "/api/v1/public/embed/chat/session-chat/messages",
        headers={"Origin": ORIGIN},
        json={"text": "x" * 4001},
    )
    assert resp.status_code == 422


def test_post_message_empty_text_422():
    resp = client.post(
        "/api/v1/public/embed/chat/session-chat/messages",
        headers={"Origin": ORIGIN},
        json={"text": ""},
    )
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Service authorization and turn cap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_embed_authorization_resolves_token_creator_with_org_scope(monkeypatch):
    actor = SimpleNamespace(id=7)
    captured = {}

    async def _get_user(user_id):
        assert user_id == _CHAT_TOKEN.created_by
        return actor

    async def _authorize(**kwargs):
        captured.update(kwargs)
        return _quota(True)

    monkeypatch.setattr(
        "api.services.workflow.embed_session_service.db_client.get_user_by_id",
        _get_user,
    )
    monkeypatch.setattr(
        "api.services.workflow.embed_session_service.authorize_workflow_run_start",
        _authorize,
    )

    result = await authorize_embed_workflow_run_start(
        embed_token=_CHAT_TOKEN, workflow_run_id=123
    )

    assert result.has_quota is True
    assert captured == {
        "workflow_id": _CHAT_TOKEN.workflow_id,
        "organization_id": _CHAT_TOKEN.organization_id,
        "workflow_run_id": 123,
        "actor_user": actor,
    }


@pytest.mark.asyncio
async def test_append_embed_message_enforces_turn_cap():
    full_session = _text_session(
        turns=[
            {**_GREETING_TURN, "id": f"turn_{i}"} for i in range(EMBED_CHAT_MAX_TURNS)
        ]
    )
    # The cap check fires before any DB or LLM work.
    with pytest.raises(EmbedChatTurnLimitExceededError):
        await append_embed_text_chat_message(
            workflow_id=1,
            run_id=123,
            text_session=full_session,
            text="one more",
            expected_revision=3,
        )


# ---------------------------------------------------------------------------
# Turn-credentials regression after the resolve_embed_session refactor
# ---------------------------------------------------------------------------


def test_turn_credentials_rejects_inactive_token(monkeypatch):
    # Deliberate tightening: the shared resolve_embed_session chain now checks
    # embed_token.is_active on the turn-credentials path too.
    monkeypatch.setattr("api.routes.public_embed.ENABLE_COTURN", True)
    monkeypatch.setattr("api.routes.public_embed.TURN_SECRET", "test-secret")

    resp = client.get(
        "/api/v1/public/embed/turn-credentials/session-inactive",
        headers={"Origin": ORIGIN},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("initializing", [False, True])
async def test_public_stream_delivers_speech_before_tool_finishes(
    monkeypatch, initializing
):
    pending_turn = {
        **deepcopy(_SENSITIVE_TURN),
        "status": "pending",
        "assistant_message": None,
        "message_events_version": 1,
    }
    pending = _text_session(turns=[pending_turn], status="pending_assistant_turn")
    _patch_chat_text_session(monkeypatch, pending)
    release = asyncio.Event()
    announcement_sent = asyncio.Event()
    chunks = []
    starts = []
    executions = []

    async def prepare(**kwargs):
        assert kwargs["defer_execution"] is True
        return pending

    async def execute(**kwargs):
        executions.append(kwargs)
        speech = {
            "type": "bot_speech",
            "created_at": "2026-07-31T00:00:00Z",
            "payload": {"text": "Please wait…", "private": "SECRET"},
        }
        kwargs["on_event"](speech)
        kwargs["on_event"]({"type": "tool_call", "payload": {"arguments": "SECRET"}})
        await asyncio.wait_for(release.wait(), timeout=5)
        result = {
            "type": "bot_speech",
            "created_at": "2026-07-31T00:00:01Z",
            "payload": {"text": "Your result is ready."},
        }
        kwargs["on_event"](result)
        completed = {
            **pending_turn,
            "status": "completed",
            "assistant_message": {"text": "Please wait… Your result is ready."},
            "events": [speech, result, *_SENSITIVE_TURN["events"]],
        }
        return _text_session(turns=[completed], revision=4)

    monkeypatch.setattr("api.routes.public_embed.start_embed_text_chat", prepare)
    monkeypatch.setattr(
        "api.services.workflow.embed_text_chat_service.append_embed_text_chat_message",
        prepare,
    )
    monkeypatch.setattr(
        "api.services.workflow.text_chat_stream.execute_pending_text_chat_turn", execute
    )
    path = (
        "/api/v1/public/embed/init/stream"
        if initializing
        else "/api/v1/public/embed/chat/session-chat/messages/stream"
    )
    request_body = json.dumps(
        {"token": "chat"} if initializing else {"text": "hello", "expected_revision": 3}
    ).encode()
    request_sent = False

    async def receive():
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": request_body, "more_body": False}
        await asyncio.Event().wait()

    async def send(message):
        if message["type"] == "http.response.start":
            starts.append(message)
        if message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))
            if b'"type":"message"' in message.get("body", b""):
                announcement_sent.set()

    task = asyncio.create_task(
        app(
            {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.4"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": path,
                "raw_path": path.encode(),
                "query_string": b"",
                "root_path": "",
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"origin", ORIGIN.encode()),
                ],
                "client": ("127.0.0.1", 1234),
                "server": ("testserver", 80),
            },
            receive,
            send,
        )
    )
    try:
        await asyncio.wait_for(announcement_sent.wait(), timeout=5)
        partial = b"".join(chunks).decode()
        assert "Please wait…" in partial
        assert "Your result is ready" not in partial
        assert not task.done()
        assert starts[0]["status"] == 200
        headers = dict(starts[0]["headers"])
        assert headers[b"access-control-allow-origin"] == ORIGIN.encode()
        assert headers[b"x-accel-buffering"] == b"no"
        release.set()
        await asyncio.wait_for(task, timeout=5)
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    body = b"".join(chunks).decode()
    events = [
        json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")
    ]
    assert [event["type"] for event in events] == [
        "session",
        "message",
        "message",
        "complete",
    ]
    if initializing:
        assert events[0]["session_token"]
        assert events[0]["workflow_run_id"] == 123
    assert [event["index"] for event in events if event["type"] == "message"] == [0, 1]
    assert len(executions) == 1
    assert "SECRET" not in body and "Traceback" not in body
    assert "tool_call" not in body and "checkpoint" not in body
    assert [
        message["text"]
        for message in events[-1]["session"]["turns"][0]["assistant_messages"]
    ] == ["Please wait…", "Your result is ready."]


@pytest.mark.parametrize("initializing", [False, True])
def test_public_stream_execution_error_is_generic(monkeypatch, initializing):
    close = AsyncMock()
    monkeypatch.setattr(
        "api.routes.public_embed.db_client.close_unstarted_session", close
    )
    pending = _text_session(
        turns=[{**_SENSITIVE_TURN, "status": "pending", "assistant_message": None}]
    )
    _patch_chat_text_session(monkeypatch, pending)

    async def prepare(**_kwargs):
        return pending

    async def execute(**_kwargs):
        raise TextChatSessionExecutionError("SECRET traceback")

    monkeypatch.setattr(
        "api.services.workflow.embed_text_chat_service.append_embed_text_chat_message",
        prepare,
    )
    monkeypatch.setattr(
        "api.services.workflow.text_chat_stream.execute_pending_text_chat_turn", execute
    )
    monkeypatch.setattr("api.routes.public_embed.start_embed_text_chat", prepare)
    response = client.post(
        "/api/v1/public/embed/init/stream"
        if initializing
        else "/api/v1/public/embed/chat/session-chat/messages/stream",
        headers={"Origin": ORIGIN},
        json={"token": "chat"} if initializing else {"text": "hello"},
    )
    if initializing:
        close.assert_awaited_once_with(123, 11)
    else:
        close.assert_not_awaited()
    assert response.status_code == 200
    assert '"type":"error"' in response.text
    assert "Assistant failed to respond" in response.text
    assert "SECRET" not in response.text


@pytest.mark.parametrize("path", ["/init/stream", "/chat/session-chat/messages/stream"])
def test_public_stream_preflight(path):
    response = client.options(
        "/api/v1/public/embed" + path,
        headers={
            "Origin": ORIGIN,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Content-Type",
        },
    )
    assert response.status_code == 200
    _assert_embed_cors(response, ORIGIN)


@pytest.mark.parametrize(
    "token,status",
    [
        ("session-expired", 403),
        ("session-unknown", 404),
        ("session-inactive", 403),
        ("session-restricted", 403),
    ],
)
def test_public_stream_rejects_invalid_session(token, status):
    response = client.post(
        f"/api/v1/public/embed/chat/{token}/messages/stream",
        headers={"Origin": ORIGIN},
        json={"text": "hello"},
    )
    assert response.status_code == status


def test_public_stream_init_rejects_voice_before_creating_run(_patch_db):
    response = client.post(
        "/api/v1/public/embed/init/stream",
        headers={"Origin": ORIGIN},
        json={"token": "voice"},
    )
    assert response.status_code == 400
    assert not _patch_db.created_runs
