from copy import deepcopy
from typing import Any, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from api.constants import (
    DEFAULT_CAMPAIGN_RETRY_CONFIG,
    DEFAULT_ORG_CONCURRENCY_LIMIT,
)
from api.db import db_client
from api.db.models import UserModel
from api.db.telephony_configuration_client import (
    TelephonyConfigurationConflictError,
    TelephonyConfigurationInUseError,
)
from api.db.telephony_phone_number_client import (
    PROVIDER_METADATA_KEY,
    TelephonyPhoneNumberConflictError,
)
from api.db.telephony_trunk_client import TelephonyTrunkConflictError
from api.enums import OrganizationConfigurationKey, PostHogEvent
from api.errors.failure import ErrorSource, classify_exception, log_failure
from api.schemas.call_events import CallEventsConnectionResult, CallEventsSettings
from api.schemas.organization_preferences import (
    OrganizationPreferences,
    OrganizationPreferencesResponse,
)
from api.schemas.telephony_config import (
    TelephonyConfigRequest,
    TelephonyConfigurationCreateRequest,
    TelephonyConfigurationDetail,
    TelephonyConfigurationListItem,
    TelephonyConfigurationListResponse,
    TelephonyConfigurationUpdateRequest,
    TrunkCreateRequest,
    TrunkListResponse,
    TrunkResponse,
    TrunkUpdateRequest,
    WhatsAppPhoneNumberItem,
    WhatsAppTemplatesResponse,
)
from api.schemas.telephony_phone_number import (
    AvailablePhoneNumber,
    AvailablePhoneNumbersResponse,
    PhoneNumberCreateRequest,
    PhoneNumberListResponse,
    PhoneNumberPurchaseRequest,
    PhoneNumberResponse,
    PhoneNumberSyncResponse,
    PhoneNumberSyncSkipped,
    PhoneNumberUpdateRequest,
    ProviderSyncStatus,
)
from api.services.auth.depends import (
    get_user,
)
from api.services.authz.context import (
    AuthContext,
    ensure_permission,
    get_auth_context,
    require,
)
from api.services.authz.permissions import Perm
from api.services.configuration.masking import is_mask_of, mask_key
from api.services.observability.call_events.configuration import (
    check_connection,
    resolve_settings,
)
from api.services.organization_context import (
    OrganizationContextResponse,
    get_organization_context,
)
from api.services.organization_preferences import (
    external_pbx_integrations_enabled,
    get_organization_preferences_response,
    update_organization_preferences,
)
from api.services.pipecat.tracing_config import normalize_langfuse_host
from api.services.posthog_tenant import capture_tenant_event
from api.services.telephony import managed_numbers
from api.services.telephony import registry as telephony_registry
from api.services.telephony.base import ProviderPhoneNumberLookupError
from api.services.telephony.credentials import (
    changed_endpoint_secrets,
    credential_field,
    validate_telephony_destinations,
)
from api.services.telephony.factory import (
    get_provider_connectivity,
    get_setup_checklist,
    get_sip_connectivity_details,
    get_telephony_provider_by_id,
)
from api.services.telephony.inbound_routing import (
    InboundRoutingConflictError,
    assert_no_inbound_routing_conflict,
    canonical_address,
)
from api.services.telephony.phone_number_sync import (
    PhoneNumberSyncUnsupportedError,
    sync_phone_numbers_from_provider,
)
from api.services.telephony.registry import ProviderConnectivity, TrunkDesiredState
from api.services.worker_sync.manager import get_worker_sync_manager
from api.services.worker_sync.protocol import WorkerSyncEventType
from api.services.workflow.disposition_codes import (
    END_TASK_REASON_DISPOSITION_CODES,
    SYSTEM_DISPOSITION_CODES,
)
from api.utils.common import get_backend_endpoints
from api.utils.telephony_address import normalize_telephony_address
from api.utils.url_security import (
    Destination,
    DestinationResolutionError,
    hosted,
    resolve_destination,
)

router = APIRouter(prefix="/organizations", tags=["organizations"])


def _sensitive_fields(provider_name: str) -> List[str]:
    """Field names that should be masked when displaying stored config.

    Sourced from ProviderUIField.sensitive in the registry — the same source
    of truth that drives the form-rendering UI.
    """
    spec = telephony_registry.get_optional(provider_name)
    if spec is None or spec.ui_metadata is None:
        return []
    return [f.name for f in spec.ui_metadata.fields if f.sensitive]


def _credentials_for_display(provider_name: str, value: dict) -> dict:
    """Return a copy of ``value`` fit to hand back to a client.

    Sensitive fields are masked, and server-managed bookkeeping fields are
    dropped entirely — clients never send them (provider request schemas do
    not declare them) and they are restored from the stored row on save, so
    echoing them back is noise the UI would only have to hide again.
    """
    out = deepcopy(value)
    for field_name in _sensitive_fields(provider_name):
        v = credential_field(out, field_name)
        if v:
            _set_nested_field(out, field_name, mask_key(str(v)))

    spec = telephony_registry.get_optional(provider_name)
    if spec:
        for field_name in spec.server_managed_credential_fields:
            out.pop(field_name, None)
    return out


class TelephonyProviderUIOption(BaseModel):
    value: str
    label: str


class TelephonyProviderUICondition(BaseModel):
    field: str
    equals: Any


class TelephonyProviderUIField(BaseModel):
    """One form field on a telephony provider's configuration UI."""

    name: str
    label: str
    type: str
    required: bool
    sensitive: bool
    description: Optional[str] = None
    placeholder: Optional[str] = None
    options: Optional[List[TelephonyProviderUIOption]] = None
    visible_when: Optional[TelephonyProviderUICondition] = None
    section: Optional[str] = None


class TelephonyProviderMetadata(BaseModel):
    """UI form metadata for a single telephony provider."""

    provider: str
    display_name: str
    # "api" (buy service from this provider) vs "sip" (bring your own carrier).
    # Lets the UI present the two ways to get calls flowing without naming any
    # provider itself.
    connectivity: ProviderConnectivity = "api"
    # False for an inbound-only channel: the form then offers no outbound
    # default, again without the UI naming the provider.
    supports_outbound: bool = True
    fields: List[TelephonyProviderUIField]
    docs_url: Optional[str] = None


class TelephonyProvidersMetadataResponse(BaseModel):
    """List of UI form definitions used by the telephony-config screen."""

    providers: List[TelephonyProviderMetadata]


class TelephonyConfigWarningsResponse(BaseModel):
    """Aggregated telephony-configuration warning counts for the user's org.

    Drives the page banner and nav badge that nudge customers to finish
    optional-but-recommended configuration steps. Shape is a flat dict so
    new warning types can be added without breaking the client.
    """

    telnyx_missing_webhook_public_key_count: int
    vonage_missing_signature_secret_count: int


class ModelConfigurationMetricPrice(BaseModel):
    metric_code: str
    display_name: str
    unit: str
    price_per_minute: float
    currency: str
    rounding_policy: str


@router.get("/context", response_model=OrganizationContextResponse)
async def get_current_organization_context(user: UserModel = Depends(get_user)):
    """Return organization-scoped configuration signals owned by Dograh."""
    return await get_organization_context(user)


@router.get(
    "/telephony-providers/metadata",
    response_model=TelephonyProvidersMetadataResponse,
)
async def get_telephony_providers_metadata(user: UserModel = Depends(require())):
    """Return the list of available telephony providers and their form schemas.

    The UI uses this to render the configuration form generically instead of
    hard-coding fields per provider. Adding a new provider only requires
    declaring its ui_metadata in providers/<name>/__init__.py.
    """
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    external_pbx_enabled = await external_pbx_integrations_enabled(
        user.selected_organization_id
    )
    providers = []
    for spec in telephony_registry.all_specs():
        if spec.ui_metadata is None:
            continue
        providers.append(
            TelephonyProviderMetadata(
                provider=spec.name,
                display_name=spec.ui_metadata.display_name,
                connectivity=spec.connectivity,
                supports_outbound=spec.supports_outbound,
                fields=[
                    TelephonyProviderUIField(
                        name=f.name,
                        label=f.label,
                        type=f.type,
                        required=f.required,
                        sensitive=f.sensitive,
                        description=f.description,
                        placeholder=f.placeholder,
                        options=(
                            [
                                {"value": option.value, "label": option.label}
                                for option in f.options
                            ]
                            if f.options
                            else None
                        ),
                        visible_when=(
                            {
                                "field": f.visible_when.field,
                                "equals": f.visible_when.equals,
                            }
                            if f.visible_when
                            else None
                        ),
                        section=f.section,
                    )
                    for f in spec.ui_metadata.fields
                    if not f.feature_gate
                    or (
                        f.feature_gate == "external_pbx_integrations"
                        and external_pbx_enabled
                    )
                ],
                docs_url=spec.ui_metadata.docs_url,
            )
        )
    return TelephonyProvidersMetadataResponse(providers=providers)


@router.get(
    "/telephony-config-warnings",
    response_model=TelephonyConfigWarningsResponse,
)
async def get_telephony_config_warnings(
    user: UserModel = Depends(require(Perm.SETTINGS_READ)),
):
    """Return aggregated warning counts for the current org's telephony configs.

    Surfaces provider configs missing webhook-verification credentials.
    """
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    telnyx_missing = await db_client.count_telnyx_configs_missing_webhook_public_key(
        user.selected_organization_id
    )
    vonage_missing = await db_client.count_vonage_configs_missing_signature_secret(
        user.selected_organization_id
    )
    return TelephonyConfigWarningsResponse(
        telnyx_missing_webhook_public_key_count=telnyx_missing,
        vonage_missing_signature_secret_count=vonage_missing,
    )


# ---------------------------------------------------------------------------
# AI model configurations v2
# ---------------------------------------------------------------------------


class DispositionCodesResponse(BaseModel):
    """Disposition codes selectable in org-wide run filters."""

    codes: List[str] = Field(
        description=(
            "Every code that can appear in `gathered_context."
            "mapped_call_disposition`: the platform's built-in dispositions "
            "plus any custom mapped codes this organization's runs have "
            "produced."
        )
    )
    end_task_reason_codes: List[str] = Field(
        description="Disposition codes defined by Pipecat's EndTaskReason enum."
    )
    system_codes: List[str] = Field(
        description=(
            "Only the platform's built-in dispositions, without the custom "
            "codes this organization's runs have produced. This is the set a "
            "disposition mapping translates *from*, so the mapping editor seeds "
            "its rows here: `codes` also contains mapped codes, which are the "
            "targets of a mapping rather than its sources."
        )
    )


@router.get("/disposition-codes", response_model=DispositionCodesResponse)
async def get_disposition_codes(
    user: UserModel = Depends(require()),
):
    """Serve the disposition catalog so clients never hardcode the list.

    Built-in codes come from the enums that write the field; custom codes are
    whatever this organization's finished runs have actually recorded, so an
    org with a disposition mapping still gets a usable filter.
    """
    custom_codes = await db_client.get_organization_disposition_codes(
        user.selected_organization_id
    )
    known = set(SYSTEM_DISPOSITION_CODES)
    return DispositionCodesResponse(
        codes=[
            *SYSTEM_DISPOSITION_CODES,
            *sorted(code for code in custom_codes if code not in known),
        ],
        end_task_reason_codes=list(END_TASK_REASON_DISPOSITION_CODES),
        system_codes=list(SYSTEM_DISPOSITION_CODES),
    )


@router.get("/preferences", response_model=OrganizationPreferencesResponse)
async def get_preferences(
    user: UserModel = Depends(require(Perm.SETTINGS_READ)),
):
    organization_id = user.selected_organization_id
    return await get_organization_preferences_response(organization_id)


@router.put("/preferences", response_model=OrganizationPreferencesResponse)
async def save_preferences(
    request: OrganizationPreferences,
    user: UserModel = Depends(require()),
    context: AuthContext = Depends(get_auth_context),
):
    # Whoever places a test call saves the number they dialled. Every other
    # field is a workspace setting.
    only_test_number = request.model_fields_set <= {"test_phone_number"}
    ensure_permission(
        context, Perm.CALLS_CREATE if only_test_number else Perm.ORG_MANAGE
    )
    try:
        return await update_organization_preferences(
            user.selected_organization_id, request
        )
    except ValueError as exc:
        raise _preferences_validation_error(exc) from None


def _preferences_validation_error(exc: ValueError) -> HTTPException:
    # Destination validation inputs can contain private keys. Never echo them.
    if isinstance(exc, ValidationError):
        messages = [
            f"{'.'.join(map(str, e['loc']))}: {e['msg']}"
            for e in exc.errors(include_input=False)
        ]
        return HTTPException(422, "; ".join(messages))
    return HTTPException(422, str(exc))


@router.post("/call-events/test", response_model=CallEventsConnectionResult)
async def test_call_events_connection(
    request: CallEventsSettings,
    user: UserModel = Depends(require(Perm.ORG_MANAGE)),
):
    try:
        settings = await resolve_settings(user.selected_organization_id, request)
    except ValueError as exc:
        raise _preferences_validation_error(exc) from None
    if not settings.sink_type:
        raise HTTPException(422, "Select a destination")
    try:
        await check_connection(settings)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except Exception:
        raise HTTPException(
            400, "Connection failed. Check the destination and credentials."
        ) from None
    return CallEventsConnectionResult(
        message="Connection and table schema verified. No events were written; write permission is checked on export."
    )


@router.get(
    "/model-configurations/preferences",
    response_model=OrganizationPreferences,
    include_in_schema=False,
)
async def get_model_configuration_preferences_legacy(
    user: UserModel = Depends(require(Perm.SETTINGS_READ)),
):
    return await get_preferences(user=user)


def preserve_masked_fields(provider: str, request_dict: dict, existing: dict):
    """If the client re-submitted a masked sensitive field, restore the original."""
    spec = telephony_registry.get_optional(provider)
    changed_secrets = changed_endpoint_secrets(spec, request_dict, existing)
    for field_name in _sensitive_fields(provider):
        v = credential_field(request_dict, field_name)
        existing_value = credential_field(existing, field_name)
        if v and is_mask_of(v, existing_value or ""):
            if field_name in changed_secrets:
                raise HTTPException(
                    422, "Re-enter credentials when changing a telephony endpoint"
                )
            _set_nested_field(request_dict, field_name, existing_value)


def _set_nested_field(value: dict, dotted_path: str, field_value) -> None:
    current = value
    parts = dotted_path.split(".")
    for part in parts[:-1]:
        child = current.get(part)
        if not isinstance(child, dict):
            child = {}
            current[part] = child
        current = child
    current[parts[-1]] = field_value


def _credentials_from_payload(config: TelephonyConfigRequest) -> dict:
    """Provider credentials only — strip provider/from_numbers from the payload."""
    payload = config.model_dump()
    payload.pop("provider", None)
    payload.pop("from_numbers", None)
    # Keep omission distinct from an explicit null for optional secrets.
    for field in _sensitive_fields(config.provider):
        if field not in config.model_fields_set and payload.get(field) is None:
            payload.pop(field, None)
    return payload


async def _check_telephony_endpoints(spec, credentials):
    try:
        await validate_telephony_destinations(spec, credentials)
    except DestinationResolutionError as exc:
        raise HTTPException(
            422,
            "Could not resolve the telephony hostname. Check the hostname or retry.",
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            422, "Telephony endpoints must use public HTTP(S) destinations"
        ) from exc


async def _run_preprocess_hook(
    provider: str,
    credentials: dict,
    existing_credentials: dict | None = None,
) -> dict:
    """Preserve same-account server fields, then preprocess credentials."""
    spec = telephony_registry.get_optional(provider)
    if not spec:
        return credentials

    credentials = dict(credentials)
    account_field = spec.account_id_credential_field
    account_changed = bool(
        existing_credentials is not None
        and account_field
        and credentials.get(account_field) != existing_credentials.get(account_field)
    )
    invalidated_fields = (
        set(spec.account_scoped_server_managed_credential_fields)
        if account_changed
        else set()
    )
    for field in spec.server_managed_credential_fields:
        credentials.pop(field, None)
        if (
            field not in invalidated_fields
            and existing_credentials is not None
            and field in existing_credentials
        ):
            credentials[field] = existing_credentials[field]

    await _check_telephony_endpoints(spec, credentials)
    if spec.preprocess_credentials_on_save:
        return await spec.preprocess_credentials_on_save(
            credentials, existing_credentials
        )
    return credentials


def _phone_number_to_response(
    row, inbound_workflow_name: Optional[str] = None
) -> PhoneNumberResponse:
    response = PhoneNumberResponse.model_validate(row)
    response.inbound_workflow_name = inbound_workflow_name
    return response


async def _ensure_provider_phone_number(
    config_id: int,
    organization_id: int,
    address: str,
    country_hint: str | None = None,
) -> None:
    """Provision an address when supported, otherwise confirm ownership.

    Provider provisioning is opt-in and idempotent. Other providers continue
    through their read-only inventory lookup; PBX-managed providers explicitly
    opt out through ``validate_phone_number``.
    """
    provider = None
    try:
        canonical_address = normalize_telephony_address(
            address, country_hint=country_hint
        ).canonical
        provider = await get_telephony_provider_by_id(config_id, organization_id)
        provision_phone_number = getattr(provider, "provision_phone_number", None)
        if callable(provision_phone_number):
            provisioned = await provision_phone_number(canonical_address)
            if provisioned is not None:
                if not provisioned.ok:
                    raise HTTPException(
                        status_code=502,
                        detail=(
                            provisioned.message
                            or "Provider rejected phone-number provisioning"
                        ),
                    )
                return
        result = await provider.validate_phone_number(canonical_address)
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except ProviderPhoneNumberLookupError as e:
        # The lookup runs against the org's own provider account, so whatever
        # failed — their credentials or their provider — routes to the user,
        # who also receives the detail in the HTTP response below.
        log_failure(
            classify_exception(
                e.__cause__ or e,
                source=ErrorSource.TELEPHONY,
                provider=getattr(provider, "PROVIDER_NAME", None),
                error_owner="user",
            ),
            organization_id=organization_id,
            telephony_configuration_id=config_id,
            address=address,
        )
        raise HTTPException(status_code=502, detail=str(e)) from e

    if not result.ok:
        raise HTTPException(
            status_code=400,
            detail=result.message
            or "Phone number is not owned by this provider account",
        )


async def _sync_inbound_for_phone_number(
    config_id: int, organization_id: int, address: str, *, attach: bool = True
) -> ProviderSyncStatus:
    """Push inbound webhook configuration to the provider.

    ``attach=True``: ask the provider to route this number's inbound calls
    to our workflow-agnostic dispatcher (``/api/v1/telephony/inbound/run``).
    ``attach=False``: ask the provider to detach. The dispatcher resolves
    the workflow from the called number's ``inbound_workflow_id``, so the
    webhook URL is the same for every assignment — providers only need to
    bind/unbind the number, not rewrite per-workflow URLs.
    """
    try:
        provider = await get_telephony_provider_by_id(config_id, organization_id)
    except Exception as e:
        logger.error(f"Failed to load telephony provider for config {config_id}: {e}")
        return ProviderSyncStatus(ok=False, message=f"Provider load failed: {e}")

    webhook_url = None
    if attach:
        backend_endpoint, _ = await get_backend_endpoints()
        webhook_url = f"{backend_endpoint}/api/v1/telephony/inbound/run"

    try:
        result = await provider.configure_inbound(address, webhook_url)
    except Exception as e:
        logger.error(
            f"Provider configure_inbound raised for config {config_id} "
            f"address {address}: {e}"
        )
        return ProviderSyncStatus(ok=False, message=f"Provider sync failed: {e}")

    return ProviderSyncStatus(ok=result.ok, message=result.message)


# ---------------------------------------------------------------------------
# Multi-config CRUD
# ---------------------------------------------------------------------------


@router.get("/telephony-configs", response_model=TelephonyConfigurationListResponse)
async def list_telephony_configurations(
    user: UserModel = Depends(require(Perm.SETTINGS_READ)),
):
    """List the org's telephony configurations with phone-number counts."""
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    rows = await db_client.list_telephony_configurations(user.selected_organization_id)
    items: List[TelephonyConfigurationListItem] = []
    for row in rows:
        numbers = await db_client.list_phone_numbers_for_config(row.id)
        active = [n for n in numbers if n.is_active]
        trunks = await _list_trunks_if_supported(row.provider, row.id)
        checklist = get_setup_checklist(
            row.provider,
            row.credentials or {},
            active_phone_number_count=len(active),
            inbound_routed_phone_number_count=len(
                [n for n in active if n.inbound_workflow_id]
            ),
            enabled_trunk_count=len([t for t in trunks if t.enabled]),
            unassigned_active_phone_number_count=len(
                [n for n in active if n.telephony_trunk_id is None]
            ),
        )
        supports_outbound = _provider_supports_outbound(row.provider)
        items.append(
            TelephonyConfigurationListItem(
                id=row.id,
                name=row.name,
                provider=row.provider,
                connectivity=get_provider_connectivity(row.provider),
                is_default_outbound=row.is_default_outbound,
                inactive=row.inactive,
                inactive_since=row.inactive_since,
                inactive_reason=row.inactive_reason,
                phone_number_count=len(active),
                supports_outbound=supports_outbound,
                is_ready_for_outbound=(
                    checklist.ready_for_outbound if checklist else supports_outbound
                ),
                outbound_blocked_reason=(
                    checklist.outbound_blocked_reason if checklist else None
                ),
                created_at=row.created_at,
                updated_at=row.updated_at,
            )
        )
    return TelephonyConfigurationListResponse(configurations=items)


@router.post("/telephony-configs", response_model=TelephonyConfigurationDetail)
async def create_telephony_configuration(
    request: TelephonyConfigurationCreateRequest,
    user: UserModel = Depends(require(Perm.TELEPHONY_MANAGE)),
):
    """Create a new telephony configuration for the org."""
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    if request.is_default_outbound and not _provider_supports_outbound(
        request.config.provider
    ):
        raise HTTPException(
            status_code=400,
            detail="This provider receives calls only; it cannot be the outbound default.",
        )

    credentials = _credentials_from_payload(request.config)
    credentials = await _run_preprocess_hook(request.config.provider, credentials)

    try:
        row = await db_client.create_telephony_configuration(
            organization_id=user.selected_organization_id,
            name=request.name,
            provider=request.config.provider,
            credentials=credentials,
            is_default_outbound=request.is_default_outbound,
        )
    except TelephonyConfigurationConflictError as e:
        if "uq_telephony_configurations_org_name" in str(e):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"A telephony configuration named '{request.name}' already "
                    f"exists in this organization. Pick a different name."
                ),
            )
        raise HTTPException(
            status_code=409,
            detail="Telephony configuration violates a uniqueness constraint.",
        )

    await capture_tenant_event(
        distinct_id=str(user.provider_id),
        event=PostHogEvent.TELEPHONY_CONFIGURED,
        organization_id=user.selected_organization_id,
        properties={
            "provider": request.config.provider,
        },
    )

    return await _detail_response(row)


@router.get(
    "/telephony-configs/{config_id}", response_model=TelephonyConfigurationDetail
)
async def get_telephony_configuration_by_id(
    config_id: int, user: UserModel = Depends(require(Perm.SETTINGS_READ))
):
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    row = await db_client.get_telephony_configuration_for_org(
        config_id, user.selected_organization_id, active_only=False
    )
    if not row:
        raise HTTPException(status_code=404, detail="Telephony configuration not found")
    return await _detail_response(row)


@router.put(
    "/telephony-configs/{config_id}", response_model=TelephonyConfigurationDetail
)
async def update_telephony_configuration(
    config_id: int,
    request: TelephonyConfigurationUpdateRequest,
    user: UserModel = Depends(require(Perm.TELEPHONY_MANAGE)),
):
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    existing = await db_client.get_telephony_configuration_for_org(
        config_id, user.selected_organization_id, active_only=False
    )
    if not existing:
        raise HTTPException(status_code=404, detail="Telephony configuration not found")

    credentials = None
    if request.config is not None:
        if request.config.provider != existing.provider:
            raise HTTPException(
                status_code=400,
                detail="Provider cannot be changed; create a new configuration instead.",
            )
        credentials = _credentials_from_payload(request.config)
        preserve_masked_fields(
            existing.provider, credentials, existing.credentials or {}
        )
        if managed_numbers.managed_rental_spec(existing) and any(
            value != existing.credentials.get(key) for key, value in credentials.items()
        ):
            raise HTTPException(
                status_code=409,
                detail="Dograh manages these rental credentials. Create a separate configuration to use your own account.",
            )
        credentials = await _run_preprocess_hook(
            existing.provider,
            credentials,
            existing.credentials or {},
        )

        # The account id is one component of the routing key of every phone
        # number on this configuration, so changing it moves all of them at
        # once — hence the check spans the whole set rather than one address.
        # It no-ops when the account id is unchanged, so a rename or a secret
        # rotation is never blocked by a collision already present in the data.
        existing_numbers = await db_client.list_phone_numbers_for_config(config_id)
        try:
            await assert_no_inbound_routing_conflict(
                provider=existing.provider,
                credentials=credentials,
                addresses=[n.address_normalized for n in existing_numbers],
                organization_id=user.selected_organization_id,
                previous_credentials=existing.credentials or {},
                exclude_configuration_id=config_id,
            )
        except InboundRoutingConflictError as e:
            raise HTTPException(status_code=409, detail=str(e))

    row = await db_client.update_telephony_configuration(
        config_id=config_id,
        organization_id=user.selected_organization_id,
        name=request.name,
        credentials=credentials,
    )

    return await _detail_response(row)


@router.post(
    "/telephony-configs/{config_id}/set-default-outbound",
    response_model=TelephonyConfigurationDetail,
)
async def set_default_outbound(
    config_id: int, user: UserModel = Depends(require(Perm.TELEPHONY_MANAGE))
):
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    existing = await db_client.get_telephony_configuration_for_org(
        config_id, user.selected_organization_id, active_only=False
    )
    if not existing:
        raise HTTPException(status_code=404, detail="Telephony configuration not found")
    if not _provider_supports_outbound(existing.provider):
        raise HTTPException(
            status_code=400,
            detail="This provider receives calls only; it cannot be the outbound default.",
        )

    row = await db_client.set_default_telephony_configuration(
        config_id, user.selected_organization_id
    )
    if not row:
        raise HTTPException(status_code=404, detail="Telephony configuration not found")
    return await _detail_response(row)


@router.post(
    "/telephony-configs/{config_id}/reactivate",
    response_model=TelephonyConfigurationDetail,
)
async def reactivate_telephony_configuration(
    config_id: int, user: UserModel = Depends(require(Perm.TELEPHONY_MANAGE))
):
    """Clear the inactive flag so connection workers pick the config up again.

    A config is deactivated automatically when it keeps failing to connect, and
    workers never re-enable it on their own. This endpoint is the only way back,
    so the customer fixes their PBX and then explicitly retries.
    """
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    if hosted():
        existing = await db_client.get_telephony_configuration_for_org(
            config_id, user.selected_organization_id, active_only=False
        )
        if not existing:
            raise HTTPException(404, "Telephony configuration not found")
        await _check_telephony_endpoints(
            telephony_registry.get_optional(existing.provider), existing.credentials
        )

    updated = await db_client.set_telephony_configuration_active(
        config_id, user.selected_organization_id
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Telephony configuration not found")

    row = await db_client.get_telephony_configuration_for_org(
        config_id, user.selected_organization_id
    )
    if not row:
        raise HTTPException(status_code=404, detail="Telephony configuration not found")
    return await _detail_response(row)


@router.delete("/telephony-configs/{config_id}")
async def delete_telephony_configuration(
    config_id: int, user: UserModel = Depends(require(Perm.TELEPHONY_MANAGE))
):
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    try:
        deleted = await db_client.delete_telephony_configuration(
            config_id, user.selected_organization_id
        )
    except TelephonyConfigurationInUseError as e:
        raise HTTPException(status_code=409, detail=str(e))

    if not deleted:
        raise HTTPException(status_code=404, detail="Telephony configuration not found")
    return {"message": "Telephony configuration deleted"}


async def _detail_response(row) -> TelephonyConfigurationDetail:
    masked = _credentials_for_display(row.provider, row.credentials or {})
    numbers = await db_client.list_phone_numbers_for_config(row.id)
    active = [n for n in numbers if n.is_active]
    trunks = await _list_trunks_if_supported(row.provider, row.id)
    numbers_per_trunk: dict[int, int] = {}
    for number in numbers:
        if number.telephony_trunk_id is not None:
            numbers_per_trunk[number.telephony_trunk_id] = (
                numbers_per_trunk.get(number.telephony_trunk_id, 0) + 1
            )
    return TelephonyConfigurationDetail(
        id=row.id,
        name=row.name,
        provider=row.provider,
        connectivity=get_provider_connectivity(row.provider),
        is_default_outbound=row.is_default_outbound,
        inactive=row.inactive,
        inactive_since=row.inactive_since,
        inactive_reason=row.inactive_reason,
        credentials=masked,
        sip_connectivity=get_sip_connectivity_details(
            row.provider, row.credentials or {}
        ),
        supports_outbound=_provider_supports_outbound(row.provider),
        # Built from the stored (unmasked) credentials: the checklist reports
        # whether a field is set, never what it is.
        setup_checklist=get_setup_checklist(
            row.provider,
            row.credentials or {},
            active_phone_number_count=len(active),
            inbound_routed_phone_number_count=len(
                [n for n in active if n.inbound_workflow_id]
            ),
            enabled_trunk_count=len([t for t in trunks if t.enabled]),
            unassigned_active_phone_number_count=len(
                [n for n in active if n.telephony_trunk_id is None]
            ),
        ),
        supports_trunks=_provider_supports_trunks(row.provider),
        trunks=[
            _trunk_to_response(trunk, numbers_per_trunk.get(trunk.id, 0))
            for trunk in trunks
        ],
        supports_phone_number_sync=_provider_supports_phone_number_sync(row.provider),
        can_buy_phone_numbers=managed_numbers.number_purchase_spec(row) is not None,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


# ---------------------------------------------------------------------------
# Trunks (nested under a config)
# ---------------------------------------------------------------------------


def _provider_supports_trunks(provider: str) -> bool:
    spec = telephony_registry.get_optional(provider)
    return bool(spec and spec.supports_trunks)


def _provider_supports_outbound(provider: str) -> bool:
    """Unknown providers count as outbound-capable so a stale row keeps its UI."""
    spec = telephony_registry.get_optional(provider)
    return spec.supports_outbound if spec else True


def _provider_supports_phone_number_sync(provider: str) -> bool:
    spec = telephony_registry.get_optional(provider)
    return bool(spec and spec.supports_phone_number_sync)


async def _list_trunks_if_supported(provider: str, config_id: int):
    """Trunk rows for a provider that has them, and nothing for one that
    doesn't — so a Twilio detail response never pays for the query."""
    if not _provider_supports_trunks(provider):
        return []
    return await db_client.list_trunks_for_config(config_id)


def _trunk_to_response(trunk, phone_number_count: int = 0) -> TrunkResponse:
    return TrunkResponse(
        id=trunk.id,
        name=trunk.name,
        enabled=trunk.enabled,
        settings=dict(trunk.settings or {}),
        phone_number_count=phone_number_count,
        created_at=trunk.created_at,
        updated_at=trunk.updated_at,
    )


def _require_trunk_support(provider: str):
    spec = telephony_registry.get_optional(provider)
    if not spec or not spec.supports_trunks:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Dograh does not model trunks on {provider} configurations — "
                f"calls route through the provider account itself. Numbers on "
                f"this configuration need no trunk."
            ),
        )
    return spec


def _validated_trunk_settings(spec, settings: dict) -> dict:
    """Run the provider's trunk schema over the operator-supplied settings."""
    try:
        return spec.trunk_settings_cls(**(settings or {})).model_dump()
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=e.errors()) from e


async def _reject_duplicate_trunk_name(
    config_id: int, name: str, *, exclude_trunk_id: int | None = None
) -> None:
    """Name collisions are reported before anything is provisioned remotely,
    so a rejected save leaves no trunk behind on the provider's side."""
    for existing in await db_client.list_trunks_for_config(config_id):
        if existing.id != exclude_trunk_id and existing.name == name:
            raise HTTPException(
                status_code=409,
                detail=f"A trunk named '{name}' already exists on this configuration.",
            )


@router.get("/telephony-configs/{config_id}/trunks", response_model=TrunkListResponse)
async def list_telephony_trunks(
    config_id: int, user: UserModel = Depends(require(Perm.SETTINGS_READ))
):
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    cfg = await _ensure_config_belongs_to_org(config_id, user.selected_organization_id)
    trunks = await _list_trunks_if_supported(cfg.provider, config_id)
    numbers = await db_client.list_phone_numbers_for_config(config_id)
    counts: dict[int, int] = {}
    for number in numbers:
        if number.telephony_trunk_id is not None:
            counts[number.telephony_trunk_id] = (
                counts.get(number.telephony_trunk_id, 0) + 1
            )
    return TrunkListResponse(
        trunks=[_trunk_to_response(t, counts.get(t.id, 0)) for t in trunks]
    )


@router.post("/telephony-configs/{config_id}/trunks", response_model=TrunkResponse)
async def create_telephony_trunk(
    config_id: int,
    request: TrunkCreateRequest,
    user: UserModel = Depends(require(Perm.TELEPHONY_MANAGE)),
):
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    cfg = await _ensure_config_belongs_to_org(config_id, user.selected_organization_id)
    spec = _require_trunk_support(cfg.provider)
    settings = _validated_trunk_settings(spec, request.settings)
    name = request.name.strip()
    await _reject_duplicate_trunk_name(config_id, name)

    # Provision remotely first: a provider that refuses the trunk should leave
    # no row claiming it exists.
    external_id = None
    if spec.apply_trunk_on_save:
        external_id = await spec.apply_trunk_on_save(
            cfg.credentials or {},
            TrunkDesiredState(name=name, enabled=request.enabled, settings=settings),
        )

    try:
        trunk = await db_client.create_trunk(
            telephony_configuration_id=config_id,
            name=name,
            enabled=request.enabled,
            settings=settings,
            external_id=external_id,
        )
    except TelephonyTrunkConflictError:
        raise HTTPException(
            status_code=409,
            detail=f"A trunk named '{name}' already exists on this configuration.",
        )
    return _trunk_to_response(trunk)


@router.put(
    "/telephony-configs/{config_id}/trunks/{trunk_id}", response_model=TrunkResponse
)
async def update_telephony_trunk(
    config_id: int,
    trunk_id: int,
    request: TrunkUpdateRequest,
    user: UserModel = Depends(require(Perm.TELEPHONY_MANAGE)),
):
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    cfg = await _ensure_config_belongs_to_org(config_id, user.selected_organization_id)
    spec = _require_trunk_support(cfg.provider)
    existing = await db_client.get_trunk_for_config(trunk_id, config_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Trunk not found")

    name = request.name.strip() if request.name is not None else existing.name
    enabled = request.enabled if request.enabled is not None else existing.enabled
    settings = (
        _validated_trunk_settings(spec, request.settings)
        if request.settings is not None
        else dict(existing.settings or {})
    )
    if name != existing.name:
        await _reject_duplicate_trunk_name(config_id, name, exclude_trunk_id=trunk_id)

    external_id = existing.external_id
    if spec.apply_trunk_on_save:
        external_id = await spec.apply_trunk_on_save(
            cfg.credentials or {},
            TrunkDesiredState(
                name=name,
                enabled=enabled,
                settings=settings,
                external_id=existing.external_id,
            ),
        )

    try:
        trunk = await db_client.update_trunk(
            trunk_id=trunk_id,
            telephony_configuration_id=config_id,
            name=name,
            enabled=enabled,
            settings=settings,
            # Empty string clears; None would mean "leave alone", which would
            # strand the row if the provider stopped reporting an id.
            external_id=external_id or "",
        )
    except TelephonyTrunkConflictError:
        raise HTTPException(
            status_code=409,
            detail=f"A trunk named '{name}' already exists on this configuration.",
        )
    if not trunk:
        raise HTTPException(status_code=404, detail="Trunk not found")
    return _trunk_to_response(trunk)


@router.delete("/telephony-configs/{config_id}/trunks/{trunk_id}")
async def delete_telephony_trunk(
    config_id: int,
    trunk_id: int,
    user: UserModel = Depends(require(Perm.TELEPHONY_MANAGE)),
):
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    cfg = await _ensure_config_belongs_to_org(config_id, user.selected_organization_id)
    spec = _require_trunk_support(cfg.provider)
    existing = await db_client.get_trunk_for_config(trunk_id, config_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Trunk not found")

    # The FK would quietly null these out. Silently unassigning a number's
    # carrier is the mismatch this model exists to prevent, so make it a
    # decision the operator has to take.
    attached = await db_client.count_phone_numbers_for_trunk(trunk_id)
    if attached:
        raise HTTPException(
            status_code=409,
            detail=(
                f"{attached} phone number(s) dial out over '{existing.name}'. "
                f"Move them to another trunk before deleting it."
            ),
        )

    if spec.remove_trunk_on_delete:
        await spec.remove_trunk_on_delete(
            cfg.credentials or {},
            TrunkDesiredState(
                name=existing.name,
                enabled=existing.enabled,
                settings=dict(existing.settings or {}),
                external_id=existing.external_id,
            ),
        )

    await db_client.delete_trunk(trunk_id, config_id)
    return {"success": True}


# ---------------------------------------------------------------------------
# Phone numbers (nested under a config)
# ---------------------------------------------------------------------------


async def _ensure_config_belongs_to_org(config_id: int, organization_id: int):
    cfg = await db_client.get_telephony_configuration_for_org(
        config_id, organization_id, active_only=False
    )
    if not cfg:
        raise HTTPException(status_code=404, detail="Telephony configuration not found")
    return cfg


async def _ensure_trunk_belongs_to_config(trunk_id: int, config_id: int):
    """A number can only be authorised on a trunk of its own configuration —
    the FK alone would happily accept another organization's trunk id."""
    trunk = await db_client.get_trunk_for_config(trunk_id, config_id)
    if not trunk:
        raise HTTPException(
            status_code=404, detail="Trunk not found on this telephony configuration"
        )
    return trunk


async def _ensure_workflow_belongs_to_org(workflow_id: int, organization_id: int):
    workflow = await db_client.get_workflow(
        workflow_id, organization_id=organization_id
    )
    if not workflow:
        raise HTTPException(status_code=404, detail="Workflow not found")
    return workflow


@router.get(
    "/telephony-configs/{config_id}/phone-numbers",
    response_model=PhoneNumberListResponse,
)
async def list_phone_numbers(
    config_id: int, user: UserModel = Depends(require(Perm.SETTINGS_READ))
):
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")
    await _ensure_config_belongs_to_org(config_id, user.selected_organization_id)

    rows = await db_client.list_phone_numbers_with_workflow_name_for_config(config_id)
    return PhoneNumberListResponse(
        phone_numbers=[_phone_number_to_response(r, name) for r, name in rows]
    )


@router.post(
    "/telephony-configs/{config_id}/phone-numbers/sync",
    response_model=PhoneNumberSyncResponse,
)
async def sync_phone_numbers(
    config_id: int, user: UserModel = Depends(require(Perm.TELEPHONY_MANAGE))
):
    """Import the provider account's numbers onto this configuration.

    Adds rows for numbers the account holds and refreshes the ones already
    here. Nothing is removed: numbers the provider no longer lists come back
    as ``missing_at_provider`` for the operator to act on.
    """
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")
    cfg = await _ensure_config_belongs_to_org(config_id, user.selected_organization_id)

    provider = None
    try:
        provider = await get_telephony_provider_by_id(
            config_id, user.selected_organization_id
        )
        outcome = await sync_phone_numbers_from_provider(
            configuration=cfg,
            organization_id=user.selected_organization_id,
            provider=provider,
        )
    except PhoneNumberSyncUnsupportedError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except ProviderPhoneNumberLookupError as e:
        # The listing runs against the org's own provider account, so whatever
        # failed — their credentials or their provider — routes to the user.
        log_failure(
            classify_exception(
                e.__cause__ or e,
                source=ErrorSource.TELEPHONY,
                provider=getattr(provider, "PROVIDER_NAME", None),
                error_owner="user",
            ),
            organization_id=user.selected_organization_id,
            telephony_configuration_id=config_id,
        )
        raise HTTPException(status_code=502, detail=str(e)) from e

    return PhoneNumberSyncResponse(
        created=[_phone_number_to_response(r) for r in outcome.created],
        updated=[_phone_number_to_response(r) for r in outcome.updated],
        skipped=[
            PhoneNumberSyncSkipped(address=s.address, reason=s.reason)
            for s in outcome.skipped
        ],
        missing_at_provider=[
            _phone_number_to_response(r) for r in outcome.missing_at_provider
        ],
    )


@router.get(
    "/telephony-configs/{config_id}/whatsapp/templates",
    response_model=WhatsAppTemplatesResponse,
)
async def list_whatsapp_templates_for_config(
    config_id: int, user: UserModel = Depends(require(Perm.SETTINGS_READ))
):
    """Fetch approved WhatsApp message templates from Meta for a specific WhatsApp configuration."""
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")
    cfg = await _ensure_config_belongs_to_org(config_id, user.selected_organization_id)
    if cfg.provider != "whatsapp":
        raise HTTPException(
            status_code=400,
            detail=f"Configuration {config_id} is not a WhatsApp provider (found '{cfg.provider}')",
        )

    try:
        provider = await get_telephony_provider_by_id(
            config_id, user.selected_organization_id
        )
        templates = await provider.list_message_templates(status="APPROVED")
        waba_id = (cfg.credentials or {}).get("waba_id")

        phone_numbers: list[WhatsAppPhoneNumberItem] = []
        try:
            raw_numbers = await provider.list_provider_phone_numbers()
            provider_numbers: list[WhatsAppPhoneNumberItem] = []
            for p in raw_numbers:
                p_meta = p.metadata if isinstance(p.metadata, dict) else {}
                provider_numbers.append(
                    WhatsAppPhoneNumberItem(
                        phone_number_id=p_meta.get("phone_number_id")
                        or p.external_id
                        or p.address,
                        display_phone_number=p.address,
                        verified_name=p_meta.get("verified_name") or p.label,
                    )
                )
            phone_numbers = provider_numbers
        except Exception:
            phone_numbers = []
            db_numbers = await db_client.list_phone_numbers_for_config(config_id)
            for n in db_numbers:
                extra = n.extra_metadata if isinstance(n.extra_metadata, dict) else {}
                prov_meta = (
                    extra.get("provider")
                    if isinstance(extra.get("provider"), dict)
                    else {}
                )
                phone_numbers.append(
                    WhatsAppPhoneNumberItem(
                        phone_number_id=prov_meta.get("phone_number_id") or n.address,
                        display_phone_number=n.address,
                        verified_name=prov_meta.get("verified_name") or n.label,
                    )
                )

        return WhatsAppTemplatesResponse(
            templates=templates,
            phone_numbers=phone_numbers,
            waba_id=waba_id,
            config_id=config_id,
        )
    except Exception as e:
        log_failure(
            classify_exception(
                e,
                source=ErrorSource.TELEPHONY,
                provider="whatsapp",
                error_owner="user",
            ),
            organization_id=user.selected_organization_id,
            telephony_configuration_id=config_id,
        )
        safe_detail = "Failed to fetch WhatsApp templates"
        status_code = getattr(e, "status_code", None)
        err_str = str(e)
        if (
            status_code in (401, 402, 403)
            or "Authentication" in err_str
            or "unauthorized" in err_str.lower()
        ):
            safe_detail = "Failed to fetch WhatsApp templates: Authentication failed with Meta Graph API"
        raise HTTPException(status_code=502, detail=safe_detail) from e


@router.get(
    "/whatsapp/templates",
    response_model=WhatsAppTemplatesResponse,
)
async def list_whatsapp_templates(
    config_id: Optional[int] = Query(None, description="Optional WhatsApp config ID"),
    user: UserModel = Depends(require(Perm.SETTINGS_READ)),
):
    """Fetch approved WhatsApp message templates for the organization.

    If config_id is omitted, the first active WhatsApp configuration is used.
    """
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    cfg = None
    if config_id is not None:
        cfg = await _ensure_config_belongs_to_org(
            config_id, user.selected_organization_id
        )
    else:
        configs = await db_client.list_telephony_configurations_by_provider(
            user.selected_organization_id, "whatsapp", active_only=True
        )
        if configs:
            cfg = configs[0]

    if not cfg:
        return WhatsAppTemplatesResponse(templates=[])

    return await list_whatsapp_templates_for_config(cfg.id, user)


@router.get(
    "/telephony-configs/{config_id}/available-phone-numbers",
    response_model=AvailablePhoneNumbersResponse,
)
async def search_available_phone_numbers(
    config_id: int,
    country_iso: str = Query(default="US", min_length=2, max_length=2),
    number_type: str = Query(default="local", max_length=16),
    pattern: str | None = Query(
        default=None,
        pattern=r"^\d{1,10}$",
        description="Leading digits to match, e.g. an area code such as 415.",
    ),
    user: UserModel = Depends(require(Perm.TELEPHONY_MANAGE)),
):
    """Numbers the organization could rent on this managed configuration."""
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")
    cfg = await _ensure_config_belongs_to_org(config_id, user.selected_organization_id)

    try:
        numbers = await managed_numbers.search_numbers(
            cfg,
            organization_id=user.selected_organization_id,
            created_by=user.provider_id,
            country_iso=country_iso.upper(),
            number_type=number_type,
            pattern=pattern,
        )
    except managed_numbers.ManagedNumberError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e)) from e
    return AvailablePhoneNumbersResponse(
        numbers=[AvailablePhoneNumber.model_validate(n) for n in numbers]
    )


@router.post(
    "/telephony-configs/{config_id}/phone-numbers/purchase",
    response_model=PhoneNumberResponse,
)
async def purchase_phone_number(
    config_id: int,
    request: PhoneNumberPurchaseRequest,
    user: UserModel = Depends(require(Perm.TELEPHONY_MANAGE)),
):
    """Rent a number and add it to this managed configuration.

    MPS charges the organization's credits. Retrying with the same
    ``idempotency_key`` returns the same number without charging again.
    """
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")
    cfg = await _ensure_config_belongs_to_org(config_id, user.selected_organization_id)

    try:
        row = await managed_numbers.buy_number(
            cfg,
            organization_id=user.selected_organization_id,
            created_by=user.provider_id,
            number=request.number,
            idempotency_key=request.idempotency_key,
            label=request.label,
        )
    except managed_numbers.ManagedNumberError as e:
        # Only a confirmed terminal failure permits a fresh purchase identity.
        detail = (
            {"error": e.code, "message": str(e)}
            if e.code in ("purchase_failed", "purchase_in_progress")
            else str(e)
        )
        raise HTTPException(status_code=e.status_code, detail=detail) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return _phone_number_to_response(row)


@router.post(
    "/telephony-configs/{config_id}/phone-numbers",
    response_model=PhoneNumberResponse,
)
async def create_phone_number(
    config_id: int,
    request: PhoneNumberCreateRequest,
    user: UserModel = Depends(require(Perm.TELEPHONY_MANAGE)),
):
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")
    cfg = await _ensure_config_belongs_to_org(config_id, user.selected_organization_id)

    if request.inbound_workflow_id is not None:
        await _ensure_workflow_belongs_to_org(
            request.inbound_workflow_id, user.selected_organization_id
        )

    if request.telephony_trunk_id is not None:
        await _ensure_trunk_belongs_to_config(request.telephony_trunk_id, config_id)

    # The inbound routing key must stay unambiguous across every org — the rule,
    # and every path that has to honour it, live in services/telephony/inbound_routing.
    try:
        await assert_no_inbound_routing_conflict(
            provider=cfg.provider,
            credentials=cfg.credentials,
            addresses=[canonical_address(request.address, request.country_code)],
            organization_id=user.selected_organization_id,
        )
    except InboundRoutingConflictError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    await _ensure_provider_phone_number(
        config_id,
        user.selected_organization_id,
        request.address,
        request.country_code,
    )

    try:
        row = await db_client.create_phone_number(
            organization_id=user.selected_organization_id,
            telephony_configuration_id=config_id,
            address=request.address,
            country_code=request.country_code,
            label=request.label,
            inbound_workflow_id=request.inbound_workflow_id,
            telephony_trunk_id=request.telephony_trunk_id,
            is_active=request.is_active,
            is_default_caller_id=request.is_default_caller_id,
            # The provider key is written only by Dograh (provider-reported
            # details, rentals); an operator cannot supply it.
            extra_metadata={
                key: value
                for key, value in request.extra_metadata.items()
                if key != PROVIDER_METADATA_KEY
            },
        )
    except TelephonyPhoneNumberConflictError:
        raise HTTPException(
            status_code=409,
            detail="A phone number with this address already exists in the org.",
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    response = _phone_number_to_response(row)
    if request.inbound_workflow_id is not None:
        response.provider_sync = await _sync_inbound_for_phone_number(
            config_id,
            user.selected_organization_id,
            row.address,
            attach=row.is_active,
        )
    return response


@router.get(
    "/telephony-configs/{config_id}/phone-numbers/{phone_number_id}",
    response_model=PhoneNumberResponse,
)
async def get_phone_number(
    config_id: int,
    phone_number_id: int,
    user: UserModel = Depends(require(Perm.SETTINGS_READ)),
):
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")
    await _ensure_config_belongs_to_org(config_id, user.selected_organization_id)

    row = await db_client.get_phone_number_for_config(phone_number_id, config_id)
    if not row:
        raise HTTPException(status_code=404, detail="Phone number not found")
    return _phone_number_to_response(row)


@router.put(
    "/telephony-configs/{config_id}/phone-numbers/{phone_number_id}",
    response_model=PhoneNumberResponse,
)
async def update_phone_number(
    config_id: int,
    phone_number_id: int,
    request: PhoneNumberUpdateRequest,
    user: UserModel = Depends(require(Perm.TELEPHONY_MANAGE)),
):
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")
    await _ensure_config_belongs_to_org(config_id, user.selected_organization_id)

    existing = await db_client.get_phone_number_for_config(phone_number_id, config_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Phone number not found")

    if request.inbound_workflow_id is not None:
        await _ensure_workflow_belongs_to_org(
            request.inbound_workflow_id, user.selected_organization_id
        )

    if request.telephony_trunk_id is not None:
        await _ensure_trunk_belongs_to_config(request.telephony_trunk_id, config_id)

    row = await db_client.update_phone_number(
        phone_number_id=phone_number_id,
        telephony_configuration_id=config_id,
        label=request.label,
        inbound_workflow_id=request.inbound_workflow_id,
        telephony_trunk_id=request.telephony_trunk_id,
        is_active=request.is_active,
        country_code=request.country_code,
        extra_metadata=(
            {
                key: value
                for key, value in request.extra_metadata.items()
                if key != PROVIDER_METADATA_KEY
            }
            if request.extra_metadata is not None
            else None
        ),
        clear_inbound_workflow=request.clear_inbound_workflow,
        clear_trunk=request.clear_trunk,
    )
    if not row:
        raise HTTPException(status_code=404, detail="Phone number not found")

    response = _phone_number_to_response(row)

    # Sync the provider application or address with the inbound
    # calling webhook address
    response.provider_sync = await _sync_inbound_for_phone_number(
        config_id,
        user.selected_organization_id,
        row.address,
        attach=row.inbound_workflow_id is not None and row.is_active,
    )
    return response


@router.post(
    "/telephony-configs/{config_id}/phone-numbers/{phone_number_id}/set-default-caller",
    response_model=PhoneNumberResponse,
)
async def set_default_caller_id(
    config_id: int,
    phone_number_id: int,
    user: UserModel = Depends(require(Perm.TELEPHONY_MANAGE)),
):
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")
    await _ensure_config_belongs_to_org(config_id, user.selected_organization_id)

    row = await db_client.set_default_caller_id(phone_number_id, config_id)
    if not row:
        raise HTTPException(status_code=404, detail="Phone number not found")
    return _phone_number_to_response(row)


@router.delete("/telephony-configs/{config_id}/phone-numbers/{phone_number_id}")
async def delete_phone_number(
    config_id: int,
    phone_number_id: int,
    user: UserModel = Depends(require(Perm.TELEPHONY_MANAGE)),
):
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")
    cfg = await _ensure_config_belongs_to_org(config_id, user.selected_organization_id)

    existing = await db_client.get_phone_number_for_config(phone_number_id, config_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Phone number not found")

    # A rented number goes back first: once its row is gone nothing could
    # release it, and it would keep billing.
    released = False
    if managed_numbers.rental_of(existing):
        try:
            released = await managed_numbers.release_number(
                cfg,
                existing,
                organization_id=user.selected_organization_id,
                created_by=user.provider_id,
            )
        except managed_numbers.ManagedNumberError as e:
            raise HTTPException(status_code=e.status_code, detail=str(e)) from e

    provider_sync = await _sync_inbound_for_phone_number(
        config_id,
        user.selected_organization_id,
        existing.address,
        attach=False,
    )
    if not provider_sync.ok:
        raise HTTPException(
            status_code=502,
            detail=(
                provider_sync.message
                or "Provider rejected the phone-number detach request"
            ),
        )

    deleted = await db_client.delete_phone_number(phone_number_id, config_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Phone number not found")

    return {
        "message": "Phone number released" if released else "Phone number deleted",
        "provider_sync": provider_sync.model_dump(),
    }


class LangfuseCredentialsRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    host: str = Field(min_length=1)
    public_key: str = Field(min_length=1)
    secret_key: str = Field(min_length=1)
    # Required: Langfuse v4 trace links are project-scoped, and the legacy
    # /trace/<id> form 404s without it.
    project_id: str = Field(min_length=1)


class LangfuseCredentialsResponse(BaseModel):
    host: str = ""
    public_key: str = ""
    secret_key: str = ""
    project_id: str = ""
    configured: bool = False


@router.get("/langfuse-credentials", response_model=LangfuseCredentialsResponse)
async def get_langfuse_credentials(
    user: UserModel = Depends(require(Perm.SETTINGS_READ)),
):
    """Get Langfuse credentials for the user's organization with masked sensitive fields."""
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    config = await db_client.get_configuration(
        user.selected_organization_id,
        OrganizationConfigurationKey.LANGFUSE_CREDENTIALS.value,
    )

    if not config or not config.value:
        return LangfuseCredentialsResponse()

    return LangfuseCredentialsResponse(
        host=config.value.get("host", ""),
        public_key=mask_key(config.value.get("public_key", "")),
        secret_key=mask_key(config.value.get("secret_key", "")),
        project_id=config.value.get("project_id", ""),
        configured=True,
    )


@router.post("/langfuse-credentials")
async def save_langfuse_credentials(
    request: LangfuseCredentialsRequest,
    user: UserModel = Depends(require(Perm.CREDENTIALS_MANAGE)),
):
    """Save Langfuse credentials for the user's organization."""
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    existing_config = await db_client.get_configuration(
        user.selected_organization_id,
        OrganizationConfigurationKey.LANGFUSE_CREDENTIALS.value,
    )

    config_value = {
        "host": normalize_langfuse_host(request.host),
        "public_key": request.public_key,
        "secret_key": request.secret_key,
        "project_id": request.project_id,
    }

    try:
        await resolve_destination(config_value["host"], Destination.HTTP)
    except DestinationResolutionError as exc:
        raise HTTPException(
            422, "Could not resolve the Langfuse hostname. Check the hostname or retry."
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            422, "Langfuse host must use a public HTTP(S) destination"
        ) from exc

    if hosted() and existing_config and existing_config.value:
        previous = existing_config.value
        if normalize_langfuse_host(previous.get("host")) != config_value["host"] and (
            is_mask_of(request.public_key, previous.get("public_key", ""))
            or is_mask_of(request.secret_key, previous.get("secret_key", ""))
        ):
            raise HTTPException(
                422, "Re-enter the Langfuse keys when changing the host"
            )

    # Preserve masked fields
    if existing_config and existing_config.value:
        if is_mask_of(request.public_key, existing_config.value.get("public_key", "")):
            config_value["public_key"] = existing_config.value["public_key"]
        if is_mask_of(request.secret_key, existing_config.value.get("secret_key", "")):
            config_value["secret_key"] = existing_config.value["secret_key"]

    await db_client.upsert_configuration(
        user.selected_organization_id,
        OrganizationConfigurationKey.LANGFUSE_CREDENTIALS.value,
        config_value,
    )

    # Broadcast to all workers so every process updates its in-memory exporter
    await get_worker_sync_manager().broadcast(
        WorkerSyncEventType.LANGFUSE_CREDENTIALS,
        action="update",
        org_id=user.selected_organization_id,
    )

    return {"message": "Langfuse credentials saved successfully"}


@router.delete("/langfuse-credentials")
async def delete_langfuse_credentials(
    user: UserModel = Depends(require(Perm.CREDENTIALS_MANAGE)),
):
    """Delete Langfuse credentials for the user's organization."""
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    deleted = await db_client.delete_configuration(
        user.selected_organization_id,
        OrganizationConfigurationKey.LANGFUSE_CREDENTIALS.value,
    )

    if not deleted:
        raise HTTPException(status_code=404, detail="No Langfuse credentials found")

    # Broadcast to all workers so every process removes its in-memory exporter
    await get_worker_sync_manager().broadcast(
        WorkerSyncEventType.LANGFUSE_CREDENTIALS,
        action="delete",
        org_id=user.selected_organization_id,
    )

    return {"message": "Langfuse credentials deleted successfully"}


class RetryConfigResponse(BaseModel):
    enabled: bool
    max_retries: int
    retry_delay_seconds: int
    retry_on_busy: bool
    retry_on_no_answer: bool
    retry_on_voicemail: bool


class TimeSlotResponse(BaseModel):
    day_of_week: int
    start_time: str
    end_time: str


class ScheduleConfigResponse(BaseModel):
    enabled: bool
    timezone: str
    slots: List[TimeSlotResponse]


class CircuitBreakerConfigResponse(BaseModel):
    enabled: bool = False
    failure_threshold: float = 0.5
    window_seconds: int = 120
    min_calls_in_window: int = 5


class LastCampaignSettingsResponse(BaseModel):
    retry_config: Optional[RetryConfigResponse] = None
    max_concurrency: Optional[int] = None
    rate_limit_per_second: int = 1
    schedule_config: Optional[ScheduleConfigResponse] = None
    circuit_breaker: Optional[CircuitBreakerConfigResponse] = None


class CampaignDefaultsResponse(BaseModel):
    concurrent_call_limit: int
    from_numbers_count: int
    default_retry_config: RetryConfigResponse
    last_campaign_settings: Optional[LastCampaignSettingsResponse] = None


@router.get("/campaign-defaults", response_model=CampaignDefaultsResponse)
async def get_campaign_defaults(
    user: UserModel = Depends(require(Perm.CAMPAIGNS_READ)),
):
    """Get campaign limits for the user's organization.

    Returns the organization's concurrent call limit and default retry configuration.
    """
    if not user.selected_organization_id:
        raise HTTPException(status_code=400, detail="No organization selected")

    # Get concurrent call limit
    concurrent_limit = DEFAULT_ORG_CONCURRENCY_LIMIT
    try:
        config = await db_client.get_configuration(
            user.selected_organization_id,
            OrganizationConfigurationKey.CONCURRENT_CALL_LIMIT.value,
        )
        if config and config.value:
            concurrent_limit = int(
                config.value.get("value", DEFAULT_ORG_CONCURRENCY_LIMIT)
            )
    except Exception:
        pass

    # Phone-number count from the org's default telephony config (used by the
    # campaign UI to validate max_concurrency against caller-id supply).
    from_numbers_count = 0
    try:
        default_cfg = await db_client.get_default_telephony_configuration(
            user.selected_organization_id
        )
        if default_cfg:
            addresses = await db_client.list_active_normalized_addresses_for_config(
                default_cfg.id
            )
            from_numbers_count = len(addresses)
    except Exception:
        pass

    # Get last campaign settings for pre-population
    last_campaign_settings = None
    try:
        last_campaign = await db_client.get_latest_campaign(
            user.selected_organization_id
        )
        if last_campaign:
            retry = None
            if last_campaign.retry_config:
                retry = RetryConfigResponse(**last_campaign.retry_config)

            max_conc = None
            sched = None
            cb = CircuitBreakerConfigResponse()
            if last_campaign.orchestrator_metadata:
                max_conc = last_campaign.orchestrator_metadata.get("max_concurrency")
                sc = last_campaign.orchestrator_metadata.get("schedule_config")
                if sc:
                    sched = ScheduleConfigResponse(
                        enabled=sc.get("enabled", False),
                        timezone=sc.get("timezone", "UTC"),
                        slots=[
                            TimeSlotResponse(**slot) for slot in sc.get("slots", [])
                        ],
                    )
                cb_data = last_campaign.orchestrator_metadata.get("circuit_breaker")
                if cb_data:
                    cb = CircuitBreakerConfigResponse(**cb_data)
                else:
                    cb = CircuitBreakerConfigResponse()

            last_campaign_settings = LastCampaignSettingsResponse(
                retry_config=retry,
                max_concurrency=max_conc,
                rate_limit_per_second=last_campaign.rate_limit_per_second,
                schedule_config=sched,
                circuit_breaker=cb,
            )
    except Exception:
        pass

    return CampaignDefaultsResponse(
        concurrent_call_limit=concurrent_limit,
        from_numbers_count=from_numbers_count,
        default_retry_config=RetryConfigResponse(**DEFAULT_CAMPAIGN_RETRY_CONFIG),
        last_campaign_settings=last_campaign_settings,
    )
