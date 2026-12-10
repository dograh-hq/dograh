"""Which destinations a campaign upload accepts.

The rule belongs to the provider that will dial the file. A carrier hands the
call to the PSTN and rejects anything that is not a routable number, so
checking E.164 at upload turns a whole failed campaign into one corrected file.
A PBX dials extensions, SIP URIs and dial strings naming a trunk, and demanding
E.164 there rejects the only addresses its customer has.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from api.services.campaign.source_sync import CampaignSourceSyncService
from api.services.campaign.sources import csv as csv_source
from api.services.telephony.outbound_readiness import requires_e164_destinations
from api.services.workflow.initial_context import merge_external_initial_context
from api.services.workflow.prompt_variables import call_variable_context
from api.utils.template_renderer import render_template

HEADERS = ["phone_number", "name"]


def _validate(rows, *, require_e164):
    return CampaignSourceSyncService.validate_source_data(
        HEADERS, rows, require_e164=require_e164
    )


# --------------------------------------------------------------------------
# Carrier policy
# --------------------------------------------------------------------------


def test_carrier_upload_still_requires_a_country_code():
    result = _validate([["+15550001", "a"], ["5550002", "b"]], require_e164=True)
    assert not result.is_valid
    assert result.error.invalid_rows == [3]
    assert "country code" in result.error.message


def test_carrier_upload_accepts_e164():
    assert _validate([["+15550001", "a"]], require_e164=True).is_valid


# --------------------------------------------------------------------------
# PBX policy
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "destination",
    [
        "1001",  # extension
        "+966500000000",  # E.164 still fine
        "sip:1001@pbx.local",  # SIP URI
        "PJSIP/1001@my-trunk",  # dial string naming a trunk
        "Local/1001@from-internal",
    ],
)
def test_pbx_upload_accepts_any_dialable_address(destination):
    assert _validate([[destination, "a"]], require_e164=False).is_valid


@pytest.mark.parametrize(
    "destination",
    [
        "+1555 0001",  # whitespace splits the dial string
        "+15550001,+15550002",  # comma separates arguments
        "1001&1002",  # ampersand forks the call
    ],
)
def test_an_address_that_is_not_one_address_is_rejected(destination):
    """Relaxing E.164 is not "anything goes" — these are malformed rows."""
    result = _validate([[destination, "a"]], require_e164=False)
    assert not result.is_valid
    assert result.error.invalid_rows == [2]


def test_duplicate_rule_is_unchanged_by_the_policy():
    result = _validate([["1001", "a"], ["1001", "b"]], require_e164=False)
    assert not result.is_valid
    assert "unique" in result.error.message


def test_blank_rows_are_skipped_not_rejected():
    """A trailing empty row drops out at sync time; it is not an error."""
    assert _validate([["1001", "a"], ["", ""]], require_e164=False).is_valid


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "csv_content",
    [
        "phone_number,customer_name\r\n+14155550100,Jane\r\n",
        "customer_name,phone_number\r\nJane,+14155550100\r\n",
    ],
    ids=["phone_number_first", "context_column_first"],
)
async def test_utf8_bom_is_ignored_in_campaign_csv(csv_content, monkeypatch):
    file_key = "campaigns/contacts.csv"
    signed_url = "https://storage.example.test/contacts.csv"
    get_signed_url = AsyncMock(return_value=signed_url)
    monkeypatch.setattr(csv_source.storage_fs, "aget_signed_url", get_signed_url)

    async def serve_csv(request):
        assert str(request.url) == signed_url
        return httpx.Response(200, content=csv_content.encode("utf-8-sig"))

    transport = httpx.MockTransport(serve_csv)
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        csv_source.httpx, "AsyncClient", lambda: real_async_client(transport=transport)
    )
    db = SimpleNamespace(
        get_campaign_by_id=AsyncMock(return_value=SimpleNamespace(source_id=file_key)),
        bulk_create_queued_runs=AsyncMock(),
        update_campaign=AsyncMock(),
    )
    monkeypatch.setattr(csv_source, "db_client", db)
    service = csv_source.CSVSyncService()

    result = await service.validate_source(file_key)
    assert result.is_valid, result.error
    assert set(result.headers) == {"phone_number", "customer_name"}
    assert await service.sync_source_data(42) == 1
    queued_runs = db.bulk_create_queued_runs.await_args.args[0]
    assert queued_runs[0]["context_variables"] == {
        "phone_number": "+14155550100",
        "customer_name": "Jane",
    }


MIXED_CASE_CSV = [
    ["Phone_Number", "firstName", "Greeting_Override_Type", "Greeting_Override_Text"],
    ["+14155550100", "Jane", "text", "Hello"],
]


def test_mixed_case_header_satisfies_its_template_variable():
    headers, rows = MIXED_CASE_CSV[0], MIXED_CASE_CSV[1:]
    result = CampaignSourceSyncService.validate_source_data(
        headers, rows, require_e164=True
    )
    assert result.is_valid, result.error

    check = CampaignSourceSyncService.validate_template_columns
    assert check(result.headers, rows, {"firstName", "firstname"}).is_valid
    assert not check(result.headers, rows, {"FirstName"}).is_valid


@pytest.mark.asyncio
async def test_mixed_case_header_fills_its_template_variable(monkeypatch):
    db = SimpleNamespace(
        get_campaign_by_id=AsyncMock(return_value=SimpleNamespace(source_id="k")),
        bulk_create_queued_runs=AsyncMock(),
        update_campaign=AsyncMock(),
    )
    monkeypatch.setattr(csv_source, "db_client", db)
    service = csv_source.CSVSyncService()
    service._fetch_csv_data = AsyncMock(return_value=MIXED_CASE_CSV)

    assert await service.sync_source_data(42) == 1
    context = db.bulk_create_queued_runs.await_args.args[0][0]["context_variables"]
    assert context["phone_number"] == "+14155550100"
    assert context["greeting_override"] == {"type": "text", "text": "Hello"}
    assert not [key for key in context if key.startswith("Greeting_")]
    assert (
        render_template("Hi {{firstName | there}}, {{firstname}}.", context)
        == "Hi Jane, Jane."
    )


# A row queued before column names were kept as written only holds lowercase
# keys, and a redial copies those keys into its own queued row.
OLD_ROW = {"firstname": "Asha", "phone_number": "+15550001111"}
RETRY_ROW = {
    **OLD_ROW,
    "is_retry": True,
    "retry_attempt": 1,
    "retry_reason": "voicemail",
}


def _run_initial_context(queued_context):
    """The initial context of a campaign run, built as the dispatcher builds it."""
    return {
        **merge_external_initial_context({}, queued_context),
        "campaign_id": 7,
        "called_number": queued_context["phone_number"],
        "direction": "outbound",
    }


@pytest.mark.parametrize("queued", [OLD_ROW, RETRY_ROW], ids=["first call", "redial"])
def test_row_queued_before_the_change_fills_a_capitalised_placeholder(queued):
    initial = _run_initial_context(queued)
    # The engine renders against the initial context itself, and some
    # callers against the namespaced form of it.
    for context in (initial, call_variable_context(initial, {})):
        assert render_template("Hi {{firstName}}", context) == "Hi Asha"
        assert (
            render_template("Hi {{ firstName | fallback:friend }}", context)
            == "Hi Asha"
        )
        assert (
            render_template('{% if firstName == "Asha" %}yes{% endif %}', context)
            == "yes"
        )
        assert render_template("Hi {{ nickName | fallback:friend }}", context) == (
            "Hi friend"
        )


# --------------------------------------------------------------------------
# Where the policy comes from
# --------------------------------------------------------------------------


class _Row:
    def __init__(self, provider: str):
        self.provider = provider


class _DB:
    def __init__(self, row):
        self._row = row

    async def get_telephony_configuration_for_org(self, config_id, organization_id):
        return self._row


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,expected",
    [("ari", False), ("twilio", True)],
)
async def test_policy_is_read_from_the_configuration_that_will_dial(provider, expected):
    assert await requires_e164_destinations(1, 1, db=_DB(_Row(provider))) is expected


@pytest.mark.asyncio
async def test_unknown_configuration_keeps_the_strict_rule():
    """Never accept a destination on the strength of a provider we can't see."""
    assert await requires_e164_destinations(1, 1, db=_DB(None)) is True
    assert await requires_e164_destinations(1, 1, db=_DB(_Row("gone"))) is True
