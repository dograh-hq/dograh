from dataclasses import asdict
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from api.routes.organization import (
    _credentials_for_display,
    _credentials_from_payload,
    _run_preprocess_hook,
    create_telephony_configuration,
)
from api.schemas.telephony_config import (
    TelephonyConfigurationCreateRequest,
    TelephonyConfigurationDetail,
)
from api.services.telephony.factory import get_sip_connectivity_details
from api.services.telephony.providers.cloudonix import (
    CLOUDONIX_API_BASE_URL,
    SPEC,
    CloudonixProvider,
    _apply_trunk_on_save,
    _preprocess_credentials_on_save,
    _redact_outbound_trunk_payload,
    _remove_trunk_on_delete,
)
from api.services.telephony.providers.cloudonix.config import (
    CloudonixConfigurationRequest,
    CloudonixTrunkSettings,
    validate_cloudonix_trunk_name,
)
from api.services.telephony.providers.twilio.provider import TwilioProvider
from api.services.telephony.registry import TrunkDesiredState

DOMAIN_UUID = "24f9423e-6902-4a48-b1f2-d5953106d4ae"
TRUNK_UUID = "c8d11212-8ec0-49b8-b4e2-083de6e4b74a"


@pytest.mark.parametrize(
    "changes,expected",
    [({}, "stored"), ({"api_key": " new "}, "new"), ({"api_key": None}, None)],
)
async def test_cloudonix_webhook_key_update(changes, expected):
    existing = {
        "domain_id": "acme.cloudonix.net",
        "domain_uuid": DOMAIN_UUID,
        "api_key": "stored",
    }
    request = CloudonixConfigurationRequest(
        domain_id=existing["domain_id"],
        bearer_token="token",
        application_name="voice",
        **changes,
    )
    saved = await _run_preprocess_hook(
        request.provider, _credentials_from_payload(request), existing
    )
    if expected is None:
        assert "api_key" not in saved
    else:
        assert saved["api_key"] == expected


def test_cloudonix_rejects_whitespace_webhook_key():
    with pytest.raises(ValidationError, match="api_key"):
        CloudonixConfigurationRequest(
            domain_id="acme.cloudonix.net", bearer_token="token", api_key="   "
        )


class _FakeResponse:
    def __init__(self, status, payload, response_text=""):
        self.status = status
        self._payload = payload
        self._response_text = response_text

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def text(self):
        return self._response_text

    async def json(self):
        return self._payload


class _FakeSession:
    def __init__(self, response):
        self.response = response
        self.get_calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    def get(self, endpoint, **kwargs):
        self.get_calls.append((endpoint, kwargs))
        return self.response

    def post(self, *args, **kwargs):
        raise AssertionError("an existing application should not be recreated")


class _TrunkSession:
    def __init__(self, *, get_responses, post_response=None, put_response=None):
        self.get_responses = list(get_responses)
        self.post_response = post_response
        self.put_response = put_response
        self.get_calls = []
        self.post_calls = []
        self.put_calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    def get(self, endpoint, **kwargs):
        self.get_calls.append((endpoint, kwargs))
        if not self.get_responses:
            raise AssertionError("unexpected Cloudonix GET request")
        return self.get_responses.pop(0)

    def post(self, endpoint, **kwargs):
        self.post_calls.append((endpoint, kwargs))
        if self.post_response is None:
            raise AssertionError("unexpected Cloudonix POST request")
        return self.post_response

    def put(self, endpoint, **kwargs):
        self.put_calls.append((endpoint, kwargs))
        if self.put_response is None:
            raise AssertionError("unexpected Cloudonix PUT request")
        return self.put_response


def test_sip_connectivity_details_include_regional_transports_and_origin_ips():
    details = get_sip_connectivity_details(
        "cloudonix",
        {
            "bearer_token": "secret-token",
            "domain_id": "friendly-name.cloudonix.net",
            "domain_uuid": DOMAIN_UUID,
        },
    )

    assert details is not None
    assert asdict(details) == expected_details(DOMAIN_UUID)


def test_sip_connectivity_details_are_absent_without_a_domain_uuid():
    assert (
        get_sip_connectivity_details(
            "cloudonix", {"domain_id": "friendly-name.cloudonix.net"}
        )
        is None
    )


def test_provider_without_sip_capability_is_not_instantiated():
    with patch.object(
        TwilioProvider,
        "__init__",
        side_effect=AssertionError("provider should not be instantiated"),
    ):
        details = get_sip_connectivity_details(
            "twilio", {"account_sid": "AC123", "auth_token": "secret"}
        )

    assert details is None


def test_sip_connectivity_details_serialize_on_configuration_detail():
    details = get_sip_connectivity_details(
        "cloudonix",
        {
            "domain_id": "test-domain.cloudonix.net",
            "domain_uuid": DOMAIN_UUID,
        },
    )
    now = datetime.now(UTC)

    response = TelephonyConfigurationDetail(
        id=1,
        name="Cloudonix",
        provider="cloudonix",
        is_default_outbound=False,
        credentials={
            "domain_id": "test-domain.cloudonix.net",
            "domain_uuid": DOMAIN_UUID,
        },
        sip_connectivity=details,
        created_at=now,
        updated_at=now,
    )

    assert response.model_dump(mode="json")["sip_connectivity"] == expected_details(
        DOMAIN_UUID
    )


@pytest.mark.asyncio
async def test_preprocess_fetches_domain_uuid_when_it_is_missing():
    session = _FakeSession(_FakeResponse(200, {"uuid": f"  {DOMAIN_UUID}  "}))
    credentials = {
        "bearer_token": "secret-token",
        "domain_id": "friendly-name.cloudonix.net",
        "application_name": "existing-app",
    }

    with patch(
        "api.services.telephony.providers.cloudonix.aiohttp.ClientSession",
        return_value=session,
    ):
        result = await _preprocess_credentials_on_save(credentials)

    expected_endpoint = (
        f"{CLOUDONIX_API_BASE_URL}/customers/self/domains/{credentials['domain_id']}"
    )
    assert result == {**credentials, "domain_uuid": DOMAIN_UUID}
    assert session.get_calls == [
        (
            expected_endpoint,
            {
                "headers": {
                    "Authorization": "Bearer secret-token",
                    "Accept": "application/json",
                }
            },
        )
    ]


@pytest.mark.asyncio
async def test_preprocess_reuses_existing_domain_uuid_without_fetching():
    credentials = {
        "bearer_token": "secret-token",
        "domain_id": "friendly-name.cloudonix.net",
        "domain_uuid": DOMAIN_UUID,
        "application_name": "existing-app",
    }

    with patch(
        "api.services.telephony.providers.cloudonix.aiohttp.ClientSession",
        side_effect=AssertionError("domainGet should only run once"),
    ):
        result = await _preprocess_credentials_on_save(credentials)

    assert result == credentials


@pytest.mark.asyncio
async def test_managed_preprocess_creates_app_and_sets_domain_default():
    app_uuid = "33333333-3333-4333-8333-333333333333"
    session = _TrunkSession(
        get_responses=[_FakeResponse(200, [])],
        post_response=_FakeResponse(
            201,
            {
                "id": 5278,
                "name": "dograh-111111111111411181111111",
                "uuid": app_uuid,
            },
        ),
        put_response=_FakeResponse(200, {"defaultApplication": 5278}),
    )
    credentials = {
        "bearer_token": "domain-bearer",
        "domain_id": "oss-dograh-123.cloudonix.net",
        "domain_uuid": DOMAIN_UUID,
        "managed_by": "dograh-mps",
        "provisioning_id": "11111111-1111-4111-8111-111111111111",
    }

    with (
        patch(
            "api.services.telephony.providers.cloudonix.aiohttp.ClientSession",
            return_value=session,
        ),
        patch(
            "api.services.telephony.providers.cloudonix.get_backend_endpoints",
            AsyncMock(
                return_value=("https://api.example.com", "wss://api.example.com")
            ),
        ),
    ):
        result = await _preprocess_credentials_on_save(credentials)

    collection = (
        f"{CLOUDONIX_API_BASE_URL}/customers/self/domains/"
        "oss-dograh-123.cloudonix.net/applications"
    )
    assert session.get_calls[0][0] == collection
    assert session.post_calls[0][0] == collection
    assert session.post_calls[0][1]["json"] == {
        "name": "dograh-111111111111411181111111",
        "type": "cxml",
        "url": "https://api.example.com/api/v1/telephony/inbound/run",
        "method": "POST",
    }
    assert session.put_calls[0][0] == (
        f"{CLOUDONIX_API_BASE_URL}/customers/self/domains/oss-dograh-123.cloudonix.net"
    )
    assert session.put_calls[0][1]["json"] == {"defaultApplication": 5278}
    assert result["application_id"] == 5278
    assert result["application_uuid"] == app_uuid


@pytest.mark.asyncio
async def test_managed_preprocess_recovers_existing_app_without_duplicate_create():
    app = {
        "id": 5278,
        "name": "dograh-111111111111411181111111",
        "uuid": "33333333-3333-4333-8333-333333333333",
    }
    session = _TrunkSession(
        get_responses=[_FakeResponse(200, [app])],
        put_response=_FakeResponse(200, {"defaultApplication": 5278}),
    )
    credentials = {
        "bearer_token": "domain-bearer",
        "domain_id": "oss-dograh-123.cloudonix.net",
        "domain_uuid": DOMAIN_UUID,
        "managed_by": "dograh-mps",
        "provisioning_id": "11111111-1111-4111-8111-111111111111",
    }

    with (
        patch(
            "api.services.telephony.providers.cloudonix.aiohttp.ClientSession",
            return_value=session,
        ),
        patch(
            "api.services.telephony.providers.cloudonix.get_backend_endpoints",
            AsyncMock(
                return_value=("https://api.example.com", "wss://api.example.com")
            ),
        ),
    ):
        result = await _preprocess_credentials_on_save(credentials)

    assert session.post_calls == []
    assert session.put_calls[0][1]["json"] == {"defaultApplication": 5278}
    assert result["application_name"] == app["name"]
    assert result["application_uuid"] == app["uuid"]


@pytest.mark.asyncio
async def test_update_preserves_server_managed_fields_for_same_domain():
    incoming_credentials = {
        "bearer_token": "secret-token",
        "domain_id": "friendly-name.cloudonix.net",
        "domain_uuid": "client-supplied-value",
        "application_uuid": "client-supplied-app-uuid",
        "application_name": "existing-app",
    }
    stored_credentials = {
        "domain_id": "friendly-name.cloudonix.net",
        "domain_uuid": DOMAIN_UUID,
        "application_uuid": "stored-app-uuid",
    }

    with patch(
        "api.services.telephony.providers.cloudonix.aiohttp.ClientSession",
        side_effect=AssertionError("domainGet should not run during an update"),
    ):
        result = await _run_preprocess_hook(
            "cloudonix",
            incoming_credentials,
            stored_credentials,
        )

    assert result == {
        **incoming_credentials,
        "domain_uuid": DOMAIN_UUID,
        "application_uuid": "stored-app-uuid",
    }


@pytest.mark.asyncio
async def test_update_refetches_server_managed_fields_when_domain_changes():
    new_domain_uuid = "11111111-1111-4111-8111-111111111111"
    session = _FakeSession(_FakeResponse(200, {"uuid": new_domain_uuid}))
    incoming_credentials = {
        "bearer_token": "secret-token",
        "domain_id": "new-domain.cloudonix.net",
        "domain_uuid": "client-supplied-value",
        "application_uuid": "client-supplied-app-uuid",
        "application_name": "existing-app",
    }
    stored_credentials = {
        "domain_id": "old-domain.cloudonix.net",
        "domain_uuid": DOMAIN_UUID,
        "application_id": 5278,
        "application_uuid": "stored-app-uuid",
        "managed_by": "dograh-mps",
        "provisioning_id": "22222222-2222-4222-8222-222222222222",
    }

    with patch(
        "api.services.telephony.providers.cloudonix.aiohttp.ClientSession",
        return_value=session,
    ):
        result = await _run_preprocess_hook(
            "cloudonix",
            incoming_credentials,
            stored_credentials,
        )

    assert result == {
        "bearer_token": "secret-token",
        "domain_id": "new-domain.cloudonix.net",
        "domain_uuid": new_domain_uuid,
        "application_name": "existing-app",
        "managed_by": "dograh-mps",
        "provisioning_id": "22222222-2222-4222-8222-222222222222",
    }
    assert session.get_calls[0][0].endswith(
        "/customers/self/domains/new-domain.cloudonix.net"
    )
    details = get_sip_connectivity_details("cloudonix", result)
    assert details is not None
    assert details.regions[0].inbound_transports[0].hostname == (
        f"{new_domain_uuid}.in.dimi.tel"
    )


@pytest.mark.asyncio
async def test_create_configuration_persists_fetched_domain_uuid():
    session = _FakeSession(_FakeResponse(200, {"uuid": DOMAIN_UUID}))
    now = datetime.now(UTC)
    stored_credentials = {
        "bearer_token": "secret-token",
        "domain_id": "friendly-name.cloudonix.net",
        "application_name": "existing-app",
        "domain_uuid": DOMAIN_UUID,
    }
    row = SimpleNamespace(
        id=41,
        name="Cloudonix",
        provider="cloudonix",
        credentials=stored_credentials,
        is_default_outbound=False,
        inactive=False,
        inactive_since=None,
        inactive_reason=None,
        created_at=now,
        updated_at=now,
    )
    request = TelephonyConfigurationCreateRequest.model_validate(
        {
            "name": "Cloudonix",
            "config": {
                "provider": "cloudonix",
                "bearer_token": "secret-token",
                "domain_id": "friendly-name",
                "domain_uuid": "client-supplied-value",
                "application_name": "existing-app",
            },
        }
    )

    with (
        patch(
            "api.services.telephony.providers.cloudonix.aiohttp.ClientSession",
            return_value=session,
        ),
        patch("api.routes.organization.db_client") as db_client,
        patch("api.routes.organization.capture_tenant_event"),
    ):
        db_client.create_telephony_configuration = AsyncMock(return_value=row)
        db_client.list_phone_numbers_for_config = AsyncMock(return_value=[])
        db_client.list_trunks_for_config = AsyncMock(return_value=[])
        response = await create_telephony_configuration(
            request,
            SimpleNamespace(selected_organization_id=7, provider_id="user-123"),
        )

    db_client.create_telephony_configuration.assert_awaited_once_with(
        organization_id=7,
        name="Cloudonix",
        provider="cloudonix",
        credentials=stored_credentials,
        is_default_outbound=False,
    )
    # Persisted, but never echoed back — it is a server-managed field.
    assert "domain_uuid" not in response.credentials
    assert response.sip_connectivity is not None
    assert response.sip_connectivity.regions[0].inbound_transports[0].hostname == (
        f"{DOMAIN_UUID}.in.dimi.tel"
    )


@pytest.mark.asyncio
async def test_preprocess_rejects_domain_get_response_without_uuid():
    session = _FakeSession(
        _FakeResponse(200, {"domain": "friendly-name.cloudonix.net"})
    )

    with (
        patch(
            "api.services.telephony.providers.cloudonix.aiohttp.ClientSession",
            return_value=session,
        ),
        pytest.raises(HTTPException) as exc_info,
    ):
        await _preprocess_credentials_on_save(
            {
                "bearer_token": "secret-token",
                "domain_id": "friendly-name.cloudonix.net",
                "application_name": "existing-app",
            }
        )

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == (
        "Cloudonix domainGet response did not include a domain UUID"
    )


@pytest.mark.asyncio
async def test_preprocess_propagates_domain_get_http_error():
    session = _FakeSession(_FakeResponse(401, {}, "invalid bearer token"))

    with (
        patch(
            "api.services.telephony.providers.cloudonix.aiohttp.ClientSession",
            return_value=session,
        ),
        pytest.raises(HTTPException) as exc_info,
    ):
        await _preprocess_credentials_on_save(
            {
                "bearer_token": "bad-token",
                "domain_id": "friendly-name.cloudonix.net",
                "application_name": "existing-app",
            }
        )

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == ("Failed to fetch Cloudonix domain UUID: HTTP 401")


def test_trunk_settings_require_a_region_and_sip_domain():
    with pytest.raises(ValidationError):
        CloudonixTrunkSettings.model_validate({})

    with pytest.raises(ValidationError):
        CloudonixTrunkSettings.model_validate({"region": "India"})


def test_trunk_settings_region_must_be_known_and_normalizes_case():
    with pytest.raises(ValidationError, match="Unknown Cloudonix region 'Mars'"):
        CloudonixTrunkSettings.model_validate(
            {"region": "Mars", "sip_domain": "sip.example.com"}
        )

    normalized = CloudonixTrunkSettings.model_validate(
        {"region": "india", "sip_domain": "sip.example.com"}
    )
    assert normalized.region == "India"


def test_trunk_name_rejects_spaces_and_keeps_hyphens():
    with pytest.raises(ValueError, match="letters, digits and hyphens"):
        validate_cloudonix_trunk_name("dograh carrier")

    assert validate_cloudonix_trunk_name(" dograh-carrier-01 ") == "dograh-carrier-01"


def test_trunks_are_not_part_of_the_configuration_payload():
    """They are rows with their own endpoints, so a config save cannot carry
    them in and quietly replace what the operator has."""
    request = CloudonixConfigurationRequest.model_validate(
        {
            "bearer_token": "secret-token",
            "domain_id": "friendly-name",
            "outbound_trunks": [{"name": "smuggled", "enabled": True}],
        }
    )

    assert not hasattr(request, "outbound_trunks")


def test_cloudonix_domain_normalization_qualifies_short_names():
    custom = CloudonixConfigurationRequest.model_validate(
        {
            "bearer_token": "secret-token",
            "domain_id": "Tenant.Example.Com.",
        }
    )
    legacy = CloudonixConfigurationRequest.model_validate(
        {"bearer_token": "secret-token", "domain_id": "friendly-name"}
    )

    assert custom.domain_id == "tenant.example.com"
    assert legacy.domain_id == "friendly-name.cloudonix.net"
    assert (
        CloudonixProvider._normalize_domain("Tenant.Example.Com.")
        == "tenant.example.com"
    )


def test_cloudonix_webhook_accepts_a_managed_cloudonix_domain():
    webhook = {
        "SessionData": {"token": "session-token"},
        "Domain": "oss-dograh-11111111.cloudonix.net",
        "From": "+15551230001",
        "To": "+15551230002",
    }

    assert CloudonixProvider.can_handle_webhook(webhook, {})
    normalized = CloudonixProvider.parse_inbound_webhook(webhook)
    assert normalized.account_id == "oss-dograh-11111111.cloudonix.net"
    assert CloudonixProvider.validate_account_id(
        {"domain_id": "oss-dograh-11111111.cloudonix.net"},
        normalized.account_id,
    )


def test_cloudonix_metadata_leaves_outbound_trunks_to_the_dedicated_form():
    fields = {field.name: field for field in SPEC.ui_metadata.fields}

    # Trunks are a list keyed by Dograh id, which the generic dotted-path form
    # cannot address; SipConnectivityCard owns that UI because it also supplies
    # the region the trunk's remote peer is derived from.
    assert not [name for name in fields if name.startswith("outbound_trunk")]
    assert fields["api_key"].sensitive
    assert set(fields) == {
        "api_key",
        "bearer_token",
        "domain_id",
        "application_name",
        "from_numbers",
    }
    assert SPEC.server_managed_credential_fields == (
        "domain_uuid",
        "application_id",
        "application_uuid",
        "application_keys",
        "managed_by",
        "managed_owner_id",
        "provisioning_id",
    )
    assert SPEC.account_scoped_server_managed_credential_fields == (
        "domain_uuid",
        "application_id",
        "application_uuid",
        "application_keys",
    )


def test_display_credentials_drop_server_managed_fields_and_mask_the_token():
    stored = {
        "bearer_token": "secret-token",
        "domain_id": "friendly-name.cloudonix.net",
        "application_name": "existing-app",
        "domain_uuid": DOMAIN_UUID,
        "application_id": "5278",
        "application_uuid": "app-uuid",
        "application_keys": [{"application_id": 5278, "key": "app-key"}],
        "managed_by": "dograh-mps",
        "managed_owner_id": "workspace-owner",
        "provisioning_id": "11111111-1111-4111-8111-111111111111",
    }

    displayed = _credentials_for_display("cloudonix", stored)

    assert set(displayed) == {"bearer_token", "domain_id", "application_name"}
    assert displayed["bearer_token"] != "secret-token"
    # The stored row is untouched — stripping is display-only.
    assert stored["domain_uuid"] == DOMAIN_UUID


@pytest.mark.asyncio
async def test_outbound_trunk_create_uses_cloudonix_voice_trunk_schema():
    session = _TrunkSession(
        get_responses=[_FakeResponse(200, [])],
        post_response=_FakeResponse(200, {"uuid": TRUNK_UUID}),
    )
    credentials = {
        "bearer_token": "secret-token",
        "domain_id": "friendly-name.cloudonix.net",
    }
    trunk = TrunkDesiredState(
        name="dograh-carrier",
        enabled=True,
        settings={"region": "India", "sip_domain": "sip.example.com"},
    )

    with (
        patch(
            "api.services.telephony.providers.cloudonix.aiohttp.ClientSession",
            return_value=session,
        ),
        patch("api.services.telephony.providers.cloudonix.logger.info") as log_info,
    ):
        result = await _apply_trunk_on_save(credentials, trunk)

    endpoint = f"{CLOUDONIX_API_BASE_URL}/domains/{credentials['domain_id']}/trunks"
    headers = {
        "Authorization": "Bearer secret-token",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    # ip/port/transport come from the India region, not from the operator.
    expected_payload = {
        "name": "dograh-carrier",
        "ip": "128.199.27.19",
        "port": 9060,
        "transport": "udp",
        "prefix": "",
        "direction": "public-outbound",
        "profile": {
            "domain": "sip.example.com",
            "ruri-domain": "sip.example.com",
        },
    }
    assert session.get_calls == [(endpoint, {"headers": headers})]
    assert session.post_calls == [
        (endpoint, {"json": expected_payload, "headers": headers})
    ]
    assert result == TRUNK_UUID

    log_output = "\n".join(str(call.args[0]) for call in log_info.call_args_list)
    assert "secret-token" not in log_output
    assert "[REDACTED]" in log_output


@pytest.mark.asyncio
async def test_outbound_trunk_reuses_matching_name_without_an_update():
    existing = {
        "uuid": TRUNK_UUID,
        "name": "dograh-carrier",
        "ip": "18.219.128.166",
        "port": "5060",
        "transport": "udp",
        "prefix": "",
        "direction": "public-outbound",
        "profile": {
            "customer-note": "preserve me",
            "domain": "sip.example.com",
            "ruri-domain": "sip.example.com",
        },
        "active": True,
    }
    session = _TrunkSession(get_responses=[_FakeResponse(200, [existing])])
    credentials = {
        "bearer_token": "secret-token",
        "domain_id": "friendly-name.cloudonix.net",
    }
    trunk = TrunkDesiredState(
        name="dograh-carrier",
        enabled=True,
        settings={"region": "Global", "sip_domain": "sip.example.com"},
    )

    with patch(
        "api.services.telephony.providers.cloudonix.aiohttp.ClientSession",
        return_value=session,
    ):
        result = await _apply_trunk_on_save(credentials, trunk)

    assert session.post_calls == []
    assert session.put_calls == []
    assert result == TRUNK_UUID


@pytest.mark.asyncio
async def test_outbound_trunk_updates_by_uuid_and_preserves_unknown_profile_fields():
    existing = {
        "uuid": TRUNK_UUID,
        "name": "old-name",
        "ip": "old.example.com",
        "port": 5060,
        "transport": "udp",
        "prefix": "",
        "direction": "public-outbound",
        "profile": {
            "domain": "old.example.com",
            "authentication": {
                "username": "old-user",
                "password": "old-password",
                "overwrite-from": False,
            },
            "customer-note": "preserve me",
        },
        "active": False,
    }
    session = _TrunkSession(
        get_responses=[_FakeResponse(200, [existing])],
        put_response=_FakeResponse(200, {"uuid": TRUNK_UUID}),
    )
    credentials = {
        "bearer_token": "secret-token",
        "domain_id": "friendly-name.cloudonix.net",
    }
    trunk = TrunkDesiredState(
        name="new-name",
        enabled=True,
        settings={"region": "UAE", "sip_domain": "routing.example.com"},
        external_id=TRUNK_UUID,
    )

    with patch(
        "api.services.telephony.providers.cloudonix.aiohttp.ClientSession",
        return_value=session,
    ):
        result = await _apply_trunk_on_save(credentials, trunk)

    collection_endpoint = (
        f"{CLOUDONIX_API_BASE_URL}/domains/{credentials['domain_id']}/trunks"
    )
    assert session.put_calls == [
        (
            f"{collection_endpoint}/{TRUNK_UUID}",
            {
                "json": {
                    "name": "new-name",
                    "ip": "20.233.60.70",
                    "port": 9081,
                    "transport": "udp",
                    "prefix": "",
                    "direction": "public-outbound",
                    # Cockpit-managed keys survive; the auth block Dograh no
                    # longer manages is dropped.
                    "profile": {
                        "customer-note": "preserve me",
                        "domain": "routing.example.com",
                        "ruri-domain": "routing.example.com",
                    },
                    "active": True,
                },
                "headers": {
                    "Authorization": "Bearer secret-token",
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
            },
        )
    ]
    assert result == TRUNK_UUID


@pytest.mark.asyncio
async def test_disabling_outbound_trunk_deactivates_managed_resource():
    existing = {
        "uuid": TRUNK_UUID,
        "name": "dograh-carrier",
        "direction": "public-outbound",
        "active": True,
    }
    session = _TrunkSession(
        get_responses=[_FakeResponse(200, [existing])],
        put_response=_FakeResponse(200, existing),
    )
    credentials = {
        "bearer_token": "secret-token",
        "domain_id": "friendly-name.cloudonix.net",
    }
    trunk = TrunkDesiredState(
        name="dograh-carrier",
        enabled=False,
        settings={"region": "India", "sip_domain": "sip.example.com"},
        external_id=TRUNK_UUID,
    )

    with patch(
        "api.services.telephony.providers.cloudonix.aiohttp.ClientSession",
        return_value=session,
    ):
        result = await _apply_trunk_on_save(credentials, trunk)

    assert len(session.put_calls) == 1
    assert session.put_calls[0][1]["json"] == {"active": False}
    # The UUID survives so re-enabling reuses the same Cloudonix trunk.
    assert result == TRUNK_UUID


@pytest.mark.asyncio
async def test_disabling_unprovisioned_trunk_does_not_deactivate_name_match():
    existing = {
        "uuid": TRUNK_UUID,
        "name": "dograh-carrier",
        "direction": "public-outbound",
        "active": True,
    }
    session = _TrunkSession(get_responses=[_FakeResponse(200, [existing])])
    credentials = {
        "bearer_token": "secret-token",
        "domain_id": "friendly-name.cloudonix.net",
    }
    trunk = TrunkDesiredState(
        name="dograh-carrier",
        enabled=False,
        settings={"region": "India", "sip_domain": "sip.example.com"},
    )

    with patch(
        "api.services.telephony.providers.cloudonix.aiohttp.ClientSession",
        return_value=session,
    ):
        result = await _apply_trunk_on_save(credentials, trunk)

    assert session.put_calls == []
    assert result is None


@pytest.mark.asyncio
async def test_renaming_a_trunk_updates_it_by_id_instead_of_creating_another():
    existing = {
        "uuid": TRUNK_UUID,
        "name": "old-name",
        "ip": "128.199.27.19",
        "port": 9060,
        "transport": "udp",
        "prefix": "",
        "direction": "public-outbound",
        "profile": {"domain": "sip.example.com", "ruri-domain": "sip.example.com"},
        "active": True,
    }
    session = _TrunkSession(
        get_responses=[_FakeResponse(200, [existing])],
        put_response=_FakeResponse(200, {"uuid": TRUNK_UUID}),
    )
    credentials = {
        "bearer_token": "secret-token",
        "domain_id": "friendly-name.cloudonix.net",
    }
    trunk = TrunkDesiredState(
        name="renamed-trunk",
        enabled=True,
        settings={"region": "India", "sip_domain": "sip.example.com"},
        external_id=TRUNK_UUID,
    )

    with patch(
        "api.services.telephony.providers.cloudonix.aiohttp.ClientSession",
        return_value=session,
    ):
        result = await _apply_trunk_on_save(credentials, trunk)

    assert session.post_calls == []
    assert session.put_calls[0][1]["json"]["name"] == "renamed-trunk"
    assert result == TRUNK_UUID


@pytest.mark.asyncio
async def test_a_second_trunk_is_created_without_touching_the_first():
    """Each trunk is its own row, so saving one leaves the others alone. The
    old blob reconciler rewrote the whole list on every save."""
    second_uuid = "9f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
    kept = {
        "uuid": TRUNK_UUID,
        "name": "kept-trunk",
        "ip": "128.199.27.19",
        "port": 9060,
        "transport": "udp",
        "prefix": "",
        "direction": "public-outbound",
        "profile": {"domain": "sip.example.com", "ruri-domain": "sip.example.com"},
        "active": True,
    }
    session = _TrunkSession(
        get_responses=[_FakeResponse(200, [kept])],
        post_response=_FakeResponse(200, {"uuid": second_uuid}),
    )
    credentials = {
        "bearer_token": "secret-token",
        "domain_id": "friendly-name.cloudonix.net",
    }
    trunk = TrunkDesiredState(
        name="new-trunk",
        enabled=True,
        settings={"region": "UAE", "sip_domain": "other.example.com"},
    )

    with patch(
        "api.services.telephony.providers.cloudonix.aiohttp.ClientSession",
        return_value=session,
    ):
        result = await _apply_trunk_on_save(credentials, trunk)

    assert [call[1]["json"]["name"] for call in session.post_calls] == ["new-trunk"]
    assert session.put_calls == []
    assert result == second_uuid


@pytest.mark.asyncio
async def test_deleting_a_trunk_deactivates_it_remotely():
    existing = {
        "uuid": TRUNK_UUID,
        "name": "dograh-carrier",
        "direction": "public-outbound",
        "active": True,
    }
    session = _TrunkSession(
        get_responses=[_FakeResponse(200, [existing])],
        put_response=_FakeResponse(200, existing),
    )
    credentials = {
        "bearer_token": "secret-token",
        "domain_id": "friendly-name.cloudonix.net",
    }
    trunk = TrunkDesiredState(
        name="dograh-carrier",
        enabled=True,
        settings={"region": "India", "sip_domain": "sip.example.com"},
        external_id=TRUNK_UUID,
    )

    with patch(
        "api.services.telephony.providers.cloudonix.aiohttp.ClientSession",
        return_value=session,
    ):
        await _remove_trunk_on_delete(credentials, trunk)

    # Deactivated, not deleted: the carrier may still be pointed at it.
    assert session.put_calls[0][1]["json"] == {"active": False}


@pytest.mark.asyncio
async def test_deleting_unprovisioned_trunk_does_not_deactivate_name_match():
    existing = {
        "uuid": TRUNK_UUID,
        "name": "dograh-carrier",
        "direction": "public-outbound",
        "active": True,
    }
    session = _TrunkSession(get_responses=[_FakeResponse(200, [existing])])
    credentials = {
        "bearer_token": "secret-token",
        "domain_id": "friendly-name.cloudonix.net",
    }
    trunk = TrunkDesiredState(
        name="dograh-carrier",
        enabled=False,
        settings={"region": "India", "sip_domain": "sip.example.com"},
    )

    with patch(
        "api.services.telephony.providers.cloudonix.aiohttp.ClientSession",
        return_value=session,
    ):
        await _remove_trunk_on_delete(credentials, trunk)

    assert session.put_calls == []


@pytest.mark.asyncio
async def test_trunk_hooks_are_a_no_op_before_credentials_exist():
    trunk = TrunkDesiredState(
        name="dograh-carrier",
        enabled=True,
        settings={"region": "India", "sip_domain": "sip.example.com"},
        external_id=TRUNK_UUID,
    )

    assert await _apply_trunk_on_save({}, trunk) == TRUNK_UUID
    assert await _remove_trunk_on_delete({}, trunk) is None


def test_outbound_trunk_log_redaction_does_not_mutate_request_payload():
    payload = {
        "profile": {
            "authentication": {
                "username": "carrier-user",
                "password": "carrier-password",
            }
        }
    }

    safe_payload = _redact_outbound_trunk_payload(payload)

    assert safe_payload["profile"]["authentication"]["password"] == "[REDACTED]"
    assert payload["profile"]["authentication"]["password"] == "carrier-password"


@pytest.mark.asyncio
async def test_outbound_calls_are_pinned_to_the_managed_trunk_name():
    provider = CloudonixProvider(
        {
            "bearer_token": "secret-token",
            "domain_id": "friendly-name.cloudonix.net",
            "trunks": [{"id": 1, "enabled": True, "name": "  dograh-carrier  "}],
            "trunk_id_by_number": {"+15551230001": 1},
            "from_numbers": ["+15551230001"],
        }
    )
    session = _TrunkSession(
        get_responses=[],
        post_response=_FakeResponse(
            200,
            {"token": "session-token", "domainId": 3, "subscriberId": None},
        ),
    )

    with (
        patch(
            "api.services.telephony.providers.cloudonix.provider.aiohttp.ClientSession",
            return_value=session,
        ),
        patch(
            "api.services.telephony.providers.cloudonix.provider.get_backend_endpoints",
            new=AsyncMock(
                return_value=("https://api.example.com", "wss://ws.example.com")
            ),
        ),
    ):
        result = await provider.initiate_call(
            "+15551230002",
            "unused",
            workflow_run_id=9,
            workflow_id=7,
            organization_id=4,
            trunk=TRUNK_UUID,
        )

    assert result.call_id == "session-token"
    assert session.post_calls[0][1]["json"]["trunk"] == "dograh-carrier"


@pytest.mark.asyncio
async def test_transfer_calls_are_pinned_to_the_managed_trunk_name():
    provider = CloudonixProvider(
        {
            "bearer_token": "secret-token",
            "domain_id": "friendly-name.cloudonix.net",
            "trunks": [{"id": 1, "enabled": True, "name": "dograh-carrier"}],
            "trunk_id_by_number": {"+15551230001": 1},
            "from_numbers": ["+15551230001"],
        }
    )
    session = _TrunkSession(
        get_responses=[],
        post_response=_FakeResponse(200, {"token": "transfer-session-token"}),
    )

    with (
        patch(
            "api.services.telephony.providers.cloudonix.provider.aiohttp.ClientSession",
            return_value=session,
        ),
        patch(
            "api.services.telephony.providers.cloudonix.provider.get_backend_endpoints",
            new=AsyncMock(
                return_value=("https://api.example.com", "wss://ws.example.com")
            ),
        ),
    ):
        result = await provider.transfer_call(
            destination="+15551230002",
            transfer_id="transfer-1",
            conference_name="conference-1",
            trunk=TRUNK_UUID,
        )

    assert result["call_sid"] == "transfer-session-token"
    assert session.post_calls[0][1]["json"]["trunk"] == "dograh-carrier"


def test_cloudonix_supports_transfer_introduction():
    assert CloudonixProvider({}).supports_transfer_introduction() is True


@pytest.mark.asyncio
async def test_transfer_introduction_inlines_play_and_does_not_leak_url():
    """With an introduction, the destination CXML plays the summary clip, and
    the Dograh-only audio URL never leaks into the Cloudonix call payload."""
    provider = CloudonixProvider(
        {
            "bearer_token": "secret-token",
            "domain_id": "friendly-name.cloudonix.net",
            "trunks": [{"id": 1, "enabled": True, "name": "dograh-carrier"}],
            "trunk_id_by_number": {"+15551230001": 1},
            "from_numbers": ["+15551230001"],
        }
    )
    session = _TrunkSession(
        get_responses=[],
        post_response=_FakeResponse(200, {"token": "transfer-session-token"}),
    )
    audio_url = "https://api.example.com/api/v1/telephony/twilio/transfer-audio/tok"

    with (
        patch(
            "api.services.telephony.providers.cloudonix.provider.aiohttp.ClientSession",
            return_value=session,
        ),
        patch(
            "api.services.telephony.providers.cloudonix.provider.get_backend_endpoints",
            new=AsyncMock(
                return_value=("https://api.example.com", "wss://ws.example.com")
            ),
        ),
    ):
        await provider.transfer_call(
            destination="+15551230002",
            transfer_id="transfer-1",
            conference_name="conference-1",
            introduction_audio_url=audio_url,
        )

    body = session.post_calls[0][1]["json"]
    assert f"<Play>{audio_url}</Play>" in body["cxml"]
    assert "You have answered a transfer call" not in body["cxml"]
    assert "introduction_audio_url" not in body


@pytest.mark.asyncio
async def test_transfer_without_introduction_uses_canned_say():
    provider = CloudonixProvider(
        {
            "bearer_token": "secret-token",
            "domain_id": "friendly-name.cloudonix.net",
            "trunks": [{"id": 1, "enabled": True, "name": "dograh-carrier"}],
            "trunk_id_by_number": {"+15551230001": 1},
            "from_numbers": ["+15551230001"],
        }
    )
    session = _TrunkSession(
        get_responses=[],
        post_response=_FakeResponse(200, {"token": "transfer-session-token"}),
    )

    with (
        patch(
            "api.services.telephony.providers.cloudonix.provider.aiohttp.ClientSession",
            return_value=session,
        ),
        patch(
            "api.services.telephony.providers.cloudonix.provider.get_backend_endpoints",
            new=AsyncMock(
                return_value=("https://api.example.com", "wss://ws.example.com")
            ),
        ),
    ):
        await provider.transfer_call(
            destination="+15551230002",
            transfer_id="transfer-1",
            conference_name="conference-1",
        )

    body = session.post_calls[0][1]["json"]
    assert "<Play>" not in body["cxml"]
    assert "You have answered a transfer call" in body["cxml"]


@pytest.mark.asyncio
async def test_caller_fork_plays_introduction_to_the_caller():
    """The caller leg hears the same summary before joining (both parties)."""
    from api.services.telephony.providers.cloudonix.strategies import (
        CloudonixConferenceStrategy,
    )
    from api.services.telephony.transfer_event_protocol import TransferContext

    audio_url = "https://api.example.com/api/v1/telephony/twilio/transfer-audio/tok"
    ctx = TransferContext(
        transfer_id="transfer-1",
        call_sid="dest-token",
        target_number="+15551230002",
        tool_uuid="tool-1",
        original_call_sid="caller-session-token",
        conference_name="conference-1",
        initiated_at=0.0,
        introduction_audio_url=audio_url,
    )
    manager = SimpleNamespace(
        find_transfer_context_for_call=AsyncMock(return_value=ctx),
        remove_transfer_context=AsyncMock(),
    )
    session = _TrunkSession(get_responses=[], post_response=_FakeResponse(202, ""))

    with (
        patch(
            "api.services.telephony.call_transfer_manager.get_call_transfer_manager",
            new=AsyncMock(return_value=manager),
        ),
        patch("aiohttp.ClientSession", return_value=session),
    ):
        ok = await CloudonixConferenceStrategy().execute_transfer(
            {
                "call_sid": "caller-session-token",
                "account_sid": "friendly-name.cloudonix.net",
                "auth_token": "secret-token",
            }
        )

    assert ok is True
    body = session.post_calls[0][1]["json"]
    assert f"<Play>{audio_url}</Play>" in body["cxml"]


class _DeleteSession:
    def __init__(self, response):
        self.response = response
        self.delete_calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    def delete(self, endpoint, **kwargs):
        self.delete_calls.append((endpoint, kwargs))
        if isinstance(self.response, BaseException):
            raise self.response
        return self.response


@pytest.mark.asyncio
async def test_end_transfer_leg_terminates_the_destination_session():
    provider = CloudonixProvider(
        {"bearer_token": "secret-token", "domain_id": "friendly-name.cloudonix.net"}
    )
    session = _DeleteSession(_FakeResponse(204, ""))

    with patch(
        "api.services.telephony.providers.cloudonix.provider.aiohttp.ClientSession",
        return_value=session,
    ):
        await provider.end_transfer_leg("dest-session-token")

    endpoint, kwargs = session.delete_calls[0]
    assert endpoint.endswith("/sessions/dest-session-token")
    assert "/customers/self/domains/" in endpoint
    assert kwargs["headers"]["Authorization"] == "Bearer secret-token"


@pytest.mark.asyncio
async def test_end_transfer_leg_is_best_effort_and_never_raises():
    import aiohttp

    provider = CloudonixProvider(
        {"bearer_token": "secret-token", "domain_id": "friendly-name.cloudonix.net"}
    )
    session = _DeleteSession(aiohttp.ClientError("boom"))

    with patch(
        "api.services.telephony.providers.cloudonix.provider.aiohttp.ClientSession",
        return_value=session,
    ):
        # Must not raise even though the cleanup request fails.
        await provider.end_transfer_leg("dest-session-token")


@pytest.mark.asyncio
async def test_disabled_outbound_trunk_is_not_sent_with_outbound_calls():
    provider = CloudonixProvider(
        {
            "bearer_token": "secret-token",
            "domain_id": "friendly-name.cloudonix.net",
            "trunks": [{"id": 1, "enabled": False, "name": "dograh-carrier"}],
            "trunk_id_by_number": {"+15551230001": 1},
            "from_numbers": ["+15551230001"],
        }
    )
    session = _TrunkSession(
        get_responses=[],
        post_response=_FakeResponse(
            200,
            {"token": "session-token", "domainId": 3, "subscriberId": None},
        ),
    )

    with (
        patch(
            "api.services.telephony.providers.cloudonix.provider.aiohttp.ClientSession",
            return_value=session,
        ),
        patch(
            "api.services.telephony.providers.cloudonix.provider.get_backend_endpoints",
            new=AsyncMock(
                return_value=("https://api.example.com", "wss://ws.example.com")
            ),
        ),
    ):
        await provider.initiate_call(
            "+15551230002",
            "unused",
            workflow_run_id=9,
            workflow_id=7,
            organization_id=4,
            trunk=TRUNK_UUID,
        )

    assert provider.select_trunk("+15551230001") is None
    assert "trunk" not in session.post_calls[0][1]["json"]


def expected_details(domain_uuid):
    india = f"{domain_uuid}.in.dimi.tel"
    uae = f"{domain_uuid}.uae.dimi.tel"
    global_hostname = f"{domain_uuid}.sip.cloudonix.net"
    return {
        "provider_display_name": "Cloudonix",
        "regions": [
            {
                "region": "India",
                "inbound_transports": [
                    {
                        "transport": "UDP",
                        "hostname": india,
                        "port": 9060,
                        "uri": f"{india}:9060",
                    },
                    {
                        "transport": "TCP",
                        "hostname": india,
                        "port": 9060,
                        "uri": f"{india}:9060;transport=tcp;",
                    },
                    {
                        "transport": "TLS",
                        "hostname": india,
                        "port": 9443,
                        "uri": f"{india}:9443;transport=tls;",
                    },
                ],
                "outbound_origin_ip": "128.199.27.19",
            },
            {
                "region": "UAE",
                "inbound_transports": [
                    {
                        "transport": "UDP",
                        "hostname": uae,
                        "port": 9081,
                        "uri": f"{uae}:9081",
                    },
                    {
                        "transport": "TCP",
                        "hostname": uae,
                        "port": 9081,
                        "uri": f"{uae}:9081;transport=tcp;",
                    },
                    {
                        "transport": "TLS",
                        "hostname": uae,
                        "port": 9443,
                        "uri": f"{uae}:9443;transport=tls;",
                    },
                ],
                "outbound_origin_ip": "20.233.60.70",
            },
            {
                "region": "Global",
                "inbound_transports": [
                    {
                        "transport": "UDP",
                        "hostname": global_hostname,
                        "port": 5060,
                        "uri": f"{global_hostname}:5060",
                    },
                    {
                        "transport": "TCP",
                        "hostname": global_hostname,
                        "port": 5060,
                        "uri": f"{global_hostname}:5060;transport=tcp;",
                    },
                    {
                        "transport": "TLS",
                        "hostname": global_hostname,
                        "port": 443,
                        "uri": f"{global_hostname}:443;transport=tls;",
                    },
                ],
                "outbound_origin_ip": "18.219.128.166",
            },
        ],
    }
