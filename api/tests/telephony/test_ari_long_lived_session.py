"""Tests for the long-lived aiohttp.ClientSession on ARIConnection.

Issue #1124: the first inbound ARI call after a long idle pays a fresh
TCP/TLS handshake and DNS lookup to Asterisk because every ARI REST call
opens a new aiohttp.ClientSession. This file pins the fix: one session
per ARIConnection, opened in start(), closed in stop(), reused by
_ari_request, _delete_bridge and _delete_channel.

The ari_manager module imports the full api stack (FastAPI, SQLAlchemy,
redis, websockets, ...). To exercise the ARIConnection without standing
up that stack, we stub every top-level import the module reads at
import time and load it through importlib. The unit tests below only
touch ARIConnection, so the api.* stubs need to satisfy the module's
top-level imports, not its runtime behaviour.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from unittest.mock import AsyncMock, MagicMock

import pytest

# ---------------------------------------------------------------------------
# Module loading with import stubs
# ---------------------------------------------------------------------------


def _install_mock_modules() -> None:
    """Stub every top-level import ari_manager.py does so we can load it
    in isolation. Only ARIConnection and the three HTTP methods are
    exercised in this file; the api.* stubs only need to satisfy the
    module's top-level imports."""

    aiohttp_mod = types.ModuleType("aiohttp")

    class _FakeClientSession:
        """Track every instantiation so tests can assert about them."""

        instances: list["_FakeClientSession"] = []
        # Optional per-test overrides: if set, the next instance is built
        # with these defaults; otherwise the per-instance ``response_*``
        # attributes are used.
        next_response_status: int | None = None
        next_response_body: str = ""

        def __init__(self, *args, **kwargs):
            self.closed = False
            # close() must be awaitable; matches aiohttp's signature.
            self.close = AsyncMock(side_effect=self._mark_closed)
            # Each verb returns an aiohttp-like response object whose
            # ``__aenter__`` returns itself and ``text()`` is awaitable.
            self.request = MagicMock(side_effect=self._build_response)
            self.delete = MagicMock(side_effect=self._build_response)
            self.get = MagicMock(side_effect=self._build_response)
            if _FakeClientSession.next_response_status is not None:
                self.response_status = _FakeClientSession.next_response_status
                _FakeClientSession.next_response_status = None
            else:
                self.response_status = 200
            self.response_body = _FakeClientSession.next_response_body
            _FakeClientSession.next_response_body = ""
            _FakeClientSession.instances.append(self)

        async def _mark_closed(self) -> None:
            self.closed = True

        def _build_response(self, *args, **kwargs):
            response = AsyncMock()
            response.status = self.response_status
            response.text = AsyncMock(return_value=self.response_body)
            response.__aenter__ = AsyncMock(return_value=response)
            response.__aexit__ = AsyncMock(return_value=None)
            return response

    aiohttp_mod.ClientSession = _FakeClientSession
    aiohttp_mod.BasicAuth = MagicMock(
        side_effect=lambda user, password: ("auth", user, password)
    )
    aiohttp_mod.ClientError = Exception
    sys.modules["aiohttp"] = aiohttp_mod

    websockets_mod = types.ModuleType("websockets")
    websockets_mod.ClientConnection = MagicMock()
    websockets_mod.connect = MagicMock()
    sys.modules["websockets"] = websockets_mod

    redis_mod = types.ModuleType("redis")
    redis_async = types.ModuleType("redis.asyncio")
    redis_async.from_url = AsyncMock()
    redis_async.Redis = MagicMock()
    redis_mod.asyncio = redis_async
    sys.modules["redis"] = redis_mod
    sys.modules["redis.asyncio"] = redis_async

    loguru_mod = types.ModuleType("loguru")
    loguru_mod.logger = MagicMock()
    sys.modules["loguru"] = loguru_mod

    # Stub the api.* package tree the module imports at top level. Each
    # dotted name becomes a ModuleType so ``from api.x import y`` resolves
    # without raising ImportError at collection time.
    api_pkg = types.ModuleType("api")
    api_pkg.__path__ = []  # mark as a package
    sys.modules["api"] = api_pkg

    _module_stubs: dict[str, object] = {
        "api.logging_config": {"setup_logging": lambda: None},
        "api.constants": {"REDIS_URL": "redis://localhost:6379/0"},
        "api.db": {},
        "api.db.db_client": {
            "db_client": MagicMock(
                set_telephony_configuration_inactive=AsyncMock(),
                get_workflow_run=AsyncMock(),
                get_workflow_run_by_id=AsyncMock(),
                find_active_phone_number_for_inbound=AsyncMock(),
                get_workflow=AsyncMock(),
                create_workflow_run=AsyncMock(),
                get_definition_configurations=AsyncMock(),
                update_workflow_run=AsyncMock(),
            )
        },
        "api.enums": {
            "CallType": types.SimpleNamespace(INBOUND="inbound", OUTBOUND="outbound"),
            "TelephonyCallStatus": types.SimpleNamespace(
                CANCELED="canceled",
                BUSY="busy",
                NO_ANSWER="no-answer",
                FAILED="failed",
            ),
            "WorkflowRunMode": types.SimpleNamespace(ARI="ari"),
            "WorkflowRunState": types.SimpleNamespace(
                INITIALIZED="initialized",
                IN_PROGRESS="running",
            ),
        },
        "api.errors": {},
        "api.errors.failure": {
            "DograhFailure": type("DograhFailure", (), {}),
            "ErrorSource": types.SimpleNamespace(TELEPHONY="telephony"),
            "ErrorType": types.SimpleNamespace(PROVIDER_ERROR="provider_error"),
            "classify_exception": lambda e, **k: e,
            "log_failure": MagicMock(),
            "redact_failure_message": lambda m: m,
        },
        "api.services": {},
        "api.services.call_concurrency": {
            "CallConcurrencyLimitError": type(
                "CallConcurrencyLimitError", (Exception,), {}
            ),
            "call_concurrency": MagicMock(
                acquire_org_slot=AsyncMock(),
                bind_workflow_run=MagicMock(),
                release_workflow_run_slot=AsyncMock(),
                unregister_active_call=AsyncMock(),
                release_slot=AsyncMock(),
            ),
        },
        "api.services.organization_preferences": {
            "external_pbx_integrations_enabled": AsyncMock(return_value=False),
        },
        "api.services.quota_service": {
            "authorize_workflow_run_start": AsyncMock(),
        },
        "api.services.telephony": {},
        "api.services.telephony.ws_auth": {"mint_ws_token": lambda *a, **k: ""},
        "api.services.telephony.call_transfer_manager": {
            "get_call_transfer_manager": AsyncMock(),
        },
        "api.services.telephony.providers": {},
        "api.services.telephony.providers.ari": {},
        "api.services.telephony.providers.ari.channel_registry": {
            "CHANNEL_KEY_PREFIX": "ari:channel:",
            "CHANNEL_KEY_TTL": 3600,
        },
        "api.services.telephony.providers.ari.external_pbx": {
            # The package's __init__ re-exports create_adapter from .registry.
            "create_adapter": lambda cfg: None,
        },
        "api.services.telephony.providers.ari.external_pbx.base": {},
        "api.services.telephony.providers.ari.external_pbx.registry": {},
        "api.services.telephony.status_processor": {
            "StatusCallbackRequest": type(
                "StatusCallbackRequest",
                (),
                {"__init__": lambda self, **kw: None},
            ),
            "_process_status_update": AsyncMock(),
        },
        "api.services.telephony.transfer_event_protocol": {
            "TransferEvent": type("TransferEvent", (), {}),
            "TransferEventType": types.SimpleNamespace(
                DESTINATION_ANSWERED="destination_answered",
                TRANSFER_FAILED="failed",
            ),
        },
        "api.services.workflow": {},
        "api.services.workflow.run_creation": {
            "prepare_workflow_run_inputs": AsyncMock(),
        },
        "api.services.workflow_run_failure": {
            "mark_workflow_run_failed": AsyncMock(),
        },
    }

    for dotted, attrs in _module_stubs.items():
        mod = types.ModuleType(dotted)
        for name, value in attrs.items():
            setattr(mod, name, value)
        sys.modules[dotted] = mod
        # Expose each module under its parent package so
        # ``from api.errors.failure import X`` resolves to the stub.
        parent_name, _, child_name = dotted.rpartition(".")
        if parent_name:
            parent = sys.modules[parent_name]
            setattr(parent, child_name, mod)
            if not hasattr(parent, "__path__"):
                parent.__path__ = []  # mark as a package


_install_mock_modules()

# Now load ari_manager.py against the stubs above.
_ARI_MANAGER_PATH = (
    "/home/wahaj/.openclaw/workspace/contrib-scout/repos/dograh/"
    "api/services/telephony/ari_manager.py"
)
_spec = importlib.util.spec_from_file_location(
    "_ari_manager_under_test", _ARI_MANAGER_PATH
)
assert _spec is not None and _spec.loader is not None
_ari_manager = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_ari_manager)
ARIConnection = _ari_manager.ARIConnection
_FakeClientSession = sys.modules["aiohttp"].ClientSession


@pytest.fixture(autouse=True)
def _reset_session_tracker():
    """Each test starts with a clean slate of fake sessions."""
    _FakeClientSession.instances.clear()
    yield
    _FakeClientSession.instances.clear()


def _make_connection() -> ARIConnection:
    """Build an ARIConnection without going through start().

    start() spawns a websocket connect loop that the test would have to
    patch; tests that need start() can call it explicitly after the
    connection is constructed.
    """
    return ARIConnection(
        organization_id=1,
        telephony_configuration_id=10,
        ari_endpoint="http://asterisk.test:8088",
        app_name="dograh",
        app_password="secret",
        ws_client_name="dograh_ws",
    )


def _ok_response(status: int = 200, body: str = "") -> AsyncMock:
    """Build an aiohttp-like response object whose request() returns it."""
    response = AsyncMock()
    response.status = status
    response.text = AsyncMock(return_value=body)
    response.__aenter__ = AsyncMock(return_value=response)
    response.__aexit__ = AsyncMock(return_value=None)
    return response


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_opens_http_session():
    """start() must open exactly one aiohttp.ClientSession on the connection."""
    conn = _make_connection()

    assert conn._http_session is None
    await conn.start()
    try:
        assert conn._http_session is not None
        assert _FakeClientSession.instances == [conn._http_session]
    finally:
        await conn.stop()


@pytest.mark.asyncio
async def test_stop_closes_http_session():
    """stop() must close the session and clear the field."""
    conn = _make_connection()
    await conn.start()

    session = conn._http_session
    await conn.stop()

    assert session.close.await_count == 1
    assert session.closed is True
    assert conn._http_session is None


@pytest.mark.asyncio
async def test_ari_request_reuses_connection_session():
    """Five _ari_request calls share the connection-level session."""
    conn = _make_connection()
    await conn.start()
    try:
        session = conn._http_session
        session.response_status = 200
        session.response_body = '{"id": "abc"}'

        for _ in range(5):
            result = await conn._ari_request("POST", "/channels/abc/answer")
            assert result == {"id": "abc"}

        assert session.request.call_count == 5
        # _ari_request must NOT have opened a second session for these calls.
        assert _FakeClientSession.instances == [session]
        # We own the session; the per-call path must not have closed it.
        assert session.close.call_count == 0
        assert session.closed is False
    finally:
        await conn.stop()


@pytest.mark.asyncio
async def test_delete_bridge_and_channel_reuse_session():
    """_delete_bridge and _delete_channel reuse the connection-level session."""
    conn = _make_connection()
    await conn.start()
    try:
        session = conn._http_session
        session.response_status = 204
        session.response_body = ""

        await conn._delete_bridge("bridge-1")
        await conn._delete_channel("channel-1")

        assert session.delete.call_count == 2
        assert _FakeClientSession.instances == [session]
        assert session.close.call_count == 0
        assert session.closed is False
    finally:
        await conn.stop()


@pytest.mark.asyncio
async def test_request_lazy_falls_back_when_session_missing():
    """Without start(), _ari_request lazily creates a session and closes it."""
    conn = _make_connection()
    assert conn._http_session is None
    assert _FakeClientSession.instances == []

    # Configure the next-to-be-built session's response.
    _FakeClientSession.next_response_status = 200
    _FakeClientSession.next_response_body = '{"id": "lazy"}'

    result = await conn._ari_request("GET", "/channels/abc")

    assert result == {"id": "lazy"}
    # _ari_request created exactly one session and closed it.
    assert len(_FakeClientSession.instances) == 1
    lazy_session = _FakeClientSession.instances[0]
    assert lazy_session.close.call_count == 1
    assert lazy_session.closed is True


@pytest.mark.asyncio
async def test_stop_after_already_stopped_is_safe():
    """Calling stop() twice must not raise on the already-closed session."""
    conn = _make_connection()
    await conn.start()
    await conn.stop()

    # Second stop() with no live session: the guard `not
    # self._http_session.closed` keeps us from awaiting close() on a
    # closed session, and the field is already None.
    await conn.stop()
    assert conn._http_session is None
