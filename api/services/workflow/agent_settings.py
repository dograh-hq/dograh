"""Read and change an agent's voice, speech and model settings.

Nothing here introduces a new place to store settings. An agent's settings are
the ``workflow_configurations`` document of its working definition (the draft
when one exists, else the published version):

* call behaviour — call length, turn taking, the transcriber's dictionary,
  background noise — lives there directly and falls back to the platform
  defaults of ``WorkflowConfigurationDefaults``;
* models live in the organization's catalog (provider connections and named
  model configurations). The document only carries
  ``model_configuration_override``: empty to follow the organization default,
  a ``model_configuration_uuid`` to follow a named configuration, or a patch
  of services and settings layered on top of either.

Reads resolve that binding with the same resolver a call uses, and writes go
through the same steps as ``PUT /workflow/{id}``: validate against
``WorkflowConfigurationDefaults``, apply the external-PBX policy, resolve the
model binding, then save a draft with ``db_client.update_workflow``.

Fields are addressed by flat paths: ``max_call_duration``,
``ambient_noise_configuration.volume``, ``model_configuration``,
``tts.connection``, ``tts.voice``, ``llm.model`` and so on.
"""

from __future__ import annotations

import asyncio
import re
from copy import deepcopy
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from fastapi import HTTPException
from pydantic import ValidationError

from api.db import db_client
from api.schemas.workflow_configurations import WorkflowConfigurationDefaults
from api.services.configuration.ai_model_configuration import (
    WORKFLOW_MODEL_CONFIGURATION_V2_OVERRIDE_KEY,
)
from api.services.configuration.model_connections import (
    DEFAULT_KEY,
    connection_provider,
    model_connection_catalog,
    resolve_model_configuration,
)
from api.services.configuration.voice_catalog import get_connection_voices
from api.services.configuration.voice_catalog_adapters import VOICE_CATALOGS
from api.services.workflow.configuration_policy import (
    ExternalPBXConfigurationDisabledError,
    WorkflowConfigurationNotFoundError,
    apply_external_pbx_mapping_policy,
)

OVERRIDE_KEY = "model_configuration_override"
BINDING_FIELD = "model_configuration"
FOLLOW_DEFAULT = "default"
CUSTOM_BINDING = "custom"

SOURCE_AGENT = "agent"
SOURCE_ORGANISATION = "organisation default"
SOURCE_SHARED = "shared model configuration"
SOURCE_PLATFORM = "platform default"

# Display order, and the label each service goes by in the settings form.
ROLE_LABELS = {
    "llm": "LLM",
    "tts": "Voice (TTS)",
    "stt": "Transcriber (STT)",
    "realtime": "Realtime model",
    "embeddings": "Embeddings",
}
# Embeddings are tied to the knowledge-base indexes already built, so they are
# shown but changed only in the UI, where that compatibility is explained.
EDITABLE_ROLES = ("llm", "tts", "stt", "realtime")
_PATCH_KEYS = ("mode", "llm", "llm_fallback", "stt", "tts", "realtime", "embeddings")

# Call-behaviour settings exposed to the builder: flat path -> label.
CALL_SETTINGS: dict[str, str] = {
    "max_call_duration": "Maximum call duration (seconds)",
    "max_user_idle_timeout": "Hang up after caller silence (seconds)",
    "turn_start_strategy": "Interruption detection",
    "turn_start_min_words": "Words needed to interrupt the agent",
    "turn_stop_strategy": "End-of-turn detection",
    "smart_turn_stop_secs": "Incomplete-turn timeout (seconds)",
    "dictionary": "Dictionary (words the transcriber should listen for)",
    "context_compaction_enabled": "Summarise context on node transitions",
    "tts_cache_enabled": "Reuse generated speech for repeated phrases",
    "ambient_noise_configuration.enabled": "Background noise",
    "ambient_noise_configuration.volume": "Background noise volume",
}

MODELS_PAGE_HINT = "Change it in the agent's Settings (Models) in the UI."
DRAFT_NOTICE = (
    "Changes are saved to the agent's draft. Test calls use the draft; publish "
    "the agent for live inbound and campaign calls to use them."
)
VOICE_KINDS = ("llm", "tts", "stt", "voice")
MAX_INLINE_OPTIONS = 12
MAX_LISTING_LIMIT = 100

_MODEL_ERROR_RE = re.compile(
    r"^Invalid (?P<role>\w+) configuration(?:; review fields: (?P<fields>.+))?$"
)


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


@dataclass
class _AgentState:
    workflow: Any
    version: str  # "draft" | "published" | "legacy"
    version_number: int | None
    configurations: dict
    connections: dict[str, Any]
    named: dict[str, Any]
    default_uuid: str | None


@dataclass
class _Described:
    """An agent's settings as flat fields, plus what explains them."""

    fields: list[dict]
    notes: list[str] = field(default_factory=list)
    # role -> account provider id of the service the agent resolves to.
    providers: dict[str, str] = field(default_factory=dict)
    # role -> the fully defaulted settings that service resolves to.
    settings: dict[str, dict] = field(default_factory=dict)

    def by_path(self) -> dict[str, dict]:
        return {item["field"]: item for item in self.fields}


def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(status_code=422, detail=detail)


async def _load_state(organization_id: int, workflow_id: int) -> _AgentState:
    workflow = await db_client.get_workflow(
        workflow_id, organization_id=organization_id
    )
    if workflow is None:
        raise HTTPException(status_code=404, detail=f"Agent {workflow_id} not found")

    # The same working copy the editor and the workflow tools read: a draft is
    # what is being edited, the published version is what it starts from.
    draft = await db_client.get_draft_version(workflow_id)
    released = workflow.released_definition
    if draft is not None:
        version, source = "draft", draft
    elif released is not None:
        version, source = "published", released
    else:
        version, source = "legacy", workflow

    connections = await db_client.list_provider_connections(organization_id)
    named = await db_client.list_named_model_configurations(organization_id)
    default_row = await db_client.get_configuration(organization_id, DEFAULT_KEY)
    return _AgentState(
        workflow=workflow,
        version=version,
        version_number=getattr(source, "version_number", None),
        configurations=deepcopy(source.workflow_configurations or {}),
        connections={row.uuid: row for row in connections},
        named={row.uuid: row for row in named},
        default_uuid=(
            str(default_row.value) if default_row and default_row.value else None
        ),
    )


@lru_cache(maxsize=1)
def _catalog() -> dict:
    """Per role and provider, the settings schema the registry validates."""
    return model_connection_catalog()["services"]


@lru_cache(maxsize=1)
def _call_settings_schema() -> dict:
    return WorkflowConfigurationDefaults.model_json_schema()


# ---------------------------------------------------------------------------
# Schema helpers
# ---------------------------------------------------------------------------


def _constraints(prop: dict | None) -> dict:
    """What a JSON-schema property accepts, in a form a model can act on."""
    if not prop:
        return {}
    branches = [prop, *[b for b in prop.get("anyOf", []) if isinstance(b, dict)]]
    found: dict[str, Any] = {}
    for branch in branches:
        if "enum" in branch:
            found["options"] = list(branch["enum"])
            found["custom_allowed"] = False
        for bound, name in (
            ("minimum", "min"),
            ("exclusiveMinimum", "greater_than"),
            ("maximum", "max"),
            ("exclusiveMaximum", "less_than"),
        ):
            if bound in branch:
                found[name] = branch[bound]
    if "options" not in found and prop.get("examples"):
        # Suggestions rather than a closed list: the schema accepts any value,
        # and the UI offers free input wherever it says so.
        found["options"] = list(prop["examples"])
        found["custom_allowed"] = True
    return found


def _describe_constraints(constraints: dict) -> str:
    parts = []
    if "options" in constraints:
        shown = constraints["options"][:40]
        suffix = (
            " (other values are accepted)" if constraints.get("custom_allowed") else ""
        )
        more = "" if len(shown) == len(constraints["options"]) else ", …"
        parts.append(
            f"allowed values: {', '.join(repr(v) for v in shown)}{more}{suffix}"
        )
    bounds = []
    if "min" in constraints:
        bounds.append(f"at least {constraints['min']}")
    if "greater_than" in constraints:
        bounds.append(f"greater than {constraints['greater_than']}")
    if "max" in constraints:
        bounds.append(f"at most {constraints['max']}")
    if "less_than" in constraints:
        bounds.append(f"less than {constraints['less_than']}")
    if bounds:
        parts.append(f"must be {' and '.join(bounds)}")
    return "; ".join(parts)


def _field_extras(constraints: dict) -> dict:
    """Constraints worth repeating on every field: short option lists, bounds."""
    extras = {
        key: constraints[key]
        for key in ("min", "greater_than", "max", "less_than")
        if key in constraints
    }
    options = constraints.get("options")
    if options and len(options) <= MAX_INLINE_OPTIONS:
        extras["options"] = options
        if constraints.get("custom_allowed"):
            extras["custom_allowed"] = True
    return extras


def _call_setting_property(path: str) -> dict | None:
    schema = _call_settings_schema()
    prop: dict | None = None
    properties = schema.get("properties", {})
    for part in path.split("."):
        prop = properties.get(part)
        if prop is None:
            return None
        reference = prop.get("$ref") or next(
            (item["$ref"] for item in prop.get("allOf", []) if "$ref" in item), None
        )
        if reference:
            properties = (
                schema.get("$defs", {})
                .get(reference.rsplit("/", 1)[-1], {})
                .get("properties", {})
            )
    return prop


def _get_path(document: dict, path: str) -> Any:
    value: Any = document
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def _has_path(document: dict, path: str) -> bool:
    value: Any = document
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value or value[part] is None:
            return False
        value = value[part]
    return True


def _set_path(document: dict, path: str, value: Any) -> None:
    *parents, leaf = path.split(".")
    target = document
    for part in parents:
        if not isinstance(target.get(part), dict):
            target[part] = {}
        target = target[part]
    target[leaf] = value


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def describe_call_settings(configurations: dict | None) -> dict[str, Any]:
    """The effective call-behaviour settings of one configuration document.

    Unset keys read as the platform defaults, exactly as the runtime applies
    them. Used for an agent's current settings and for the definition a past
    call ran with.
    """
    try:
        effective = WorkflowConfigurationDefaults.model_validate(
            configurations or {}
        ).model_dump(mode="json")
    except ValidationError:
        # A stored document the schema no longer accepts still ran as written.
        effective = dict(configurations or {})
    return {path: _get_path(effective, path) for path in CALL_SETTINGS}


def _call_setting_fields(configurations: dict) -> list[dict]:
    values = describe_call_settings(configurations)
    return [
        {
            "field": path,
            "label": label,
            "value": values[path],
            "source": (
                SOURCE_AGENT if _has_path(configurations, path) else SOURCE_PLATFORM
            ),
            "editable": True,
            **_field_extras(_constraints(_call_setting_property(path))),
        }
        for path, label in CALL_SETTINGS.items()
    ]


def _override(configurations: dict) -> dict:
    override = configurations.get(OVERRIDE_KEY)
    return override if isinstance(override, dict) else {}


def _binding_value(override: dict, state: _AgentState) -> str:
    """Which configuration the agent's models come from.

    A patch that sets the mode is a whole configuration of the agent's own
    (what the settings form stores for "custom"). A patch without it only
    adjusts some settings of the configuration the agent still follows; those
    show up as fields whose source is the agent.
    """
    if "mode" in override:
        return CUSTOM_BINDING
    uuid = override.get("model_configuration_uuid")
    if uuid:
        row = state.named.get(str(uuid))
        return row.name if row else str(uuid)
    return FOLLOW_DEFAULT


def _binding_options(state: _AgentState) -> list[str]:
    return [FOLLOW_DEFAULT, *[row.name for row in state.named.values()]]


def _inherited_source(override: dict) -> str:
    return (
        SOURCE_SHARED
        if override.get("model_configuration_uuid")
        else SOURCE_ORGANISATION
    )


def _service_source(override: dict, role: str, key: str | None) -> str:
    """Whether one service value is the agent's own or inherited.

    A service the agent names an account for is the agent's as a whole. One
    that it only patches is the agent's for the settings in the patch.
    """
    selection = override.get(role)
    if isinstance(selection, dict):
        if selection.get("provider_connection_uuid"):
            return SOURCE_AGENT
        if key is not None and key in (selection.get("settings") or {}):
            return SOURCE_AGENT
    return _inherited_source(override)


async def _describe(
    organization_id: int,
    state: _AgentState,
    configurations: dict,
    *,
    strict: bool = False,
) -> _Described:
    """Flatten a configuration document into fields.

    A binding that does not resolve is reported in ``notes`` so a read still
    returns the call settings; ``strict`` re-raises it instead, for writes.
    """
    override = _override(configurations)
    described = _Described(fields=[])
    default_row = state.named.get(state.default_uuid or "")

    binding = _binding_value(override, state)
    described.fields.append(
        {
            "field": BINDING_FIELD,
            "label": "Model configuration the agent follows",
            "value": binding,
            "source": (
                SOURCE_ORGANISATION if binding == FOLLOW_DEFAULT else SOURCE_AGENT
            ),
            "editable": True,
            "options": _binding_options(state),
        }
    )
    patched = [key for key in _PATCH_KEYS if key in override and key != "mode"]
    if binding == CUSTOM_BINDING:
        described.notes.append("The agent has its own model configuration.")
    else:
        followed = (
            f"the organisation default model configuration"
            f"{f' ({default_row.name!r})' if default_row else ''}"
            if binding == FOLLOW_DEFAULT
            else f"the model configuration {binding!r}"
        )
        described.notes.append(
            f"The agent follows {followed}"
            + (
                f", with its own settings for: {', '.join(patched)}."
                if patched
                else "."
            )
        )
    if override.get("model_configuration_uuid") and (
        str(override["model_configuration_uuid"]) not in state.named
    ):
        described.notes.append(
            "The model configuration this agent follows is archived or missing."
        )
    if not override and (
        configurations.get("model_overrides")
        or configurations.get(WORKFLOW_MODEL_CONFIGURATION_V2_OVERRIDE_KEY)
    ):
        described.notes.append(
            "This agent carries retired inline model settings that are no longer "
            "read; it runs on the organisation default until a model "
            "configuration is chosen."
        )

    try:
        resolved = await resolve_model_configuration(
            organization_id, workflow_override=override or None
        )
    except HTTPException as exc:
        if strict:
            raise
        detail = exc.detail if isinstance(exc.detail, str) else "see the Models page"
        described.notes.append(
            f"No usable model configuration resolves for this agent ({detail}). "
            f"Set `{BINDING_FIELD}` to one of {_binding_options(state)}, or "
            f"finish model setup on the Models page."
        )
        described.fields.extend(_call_setting_fields(configurations))
        return described

    snapshot = resolved.snapshot
    described.fields.append(
        {
            "field": "mode",
            "label": "Pipeline mode",
            "value": snapshot["mode"],
            "source": (
                SOURCE_AGENT if "mode" in override else _inherited_source(override)
            ),
            "editable": False,
        }
    )
    for role, role_label in ROLE_LABELS.items():
        service = snapshot["services"].get(role)
        if service is None:
            continue
        connection = state.connections.get(service["provider_connection_uuid"])
        provider_id = connection_provider(
            connection.provider if connection else service["provider"]
        )
        schema = _catalog().get(role, {}).get(provider_id, {})
        properties = schema.get("settings_schema", {}).get("properties", {})
        editable = role in EDITABLE_ROLES
        described.providers[role] = provider_id
        described.settings[role] = dict(service.get("settings") or {})
        described.fields.append(
            {
                "field": f"{role}.connection",
                "label": f"{role_label}: provider connection",
                "value": {
                    "uuid": service["provider_connection_uuid"],
                    "name": connection.name if connection else None,
                    "provider": provider_id,
                },
                "source": _service_source(override, role, None),
                "editable": editable,
            }
        )
        for key, prop in properties.items():
            described.fields.append(
                {
                    "field": f"{role}.{key}",
                    "label": f"{role_label}: {prop.get('title') or key}",
                    "value": described.settings[role].get(key),
                    "source": _service_source(override, role, key),
                    "editable": editable,
                    **_field_extras(_constraints(prop)),
                }
            )

    fallback_rules = (snapshot.get("llm_fallback") or {}).get("rules") or []
    if fallback_rules:
        described.fields.append(
            {
                "field": "llm_fallback",
                "label": "LLM fallbacks",
                "value": [
                    {
                        "provider": rule["target"].get("provider"),
                        "model": (rule["target"].get("settings") or {}).get("model"),
                    }
                    for rule in fallback_rules
                ],
                "source": (
                    SOURCE_AGENT
                    if "llm_fallback" in override
                    else _inherited_source(override)
                ),
                "editable": False,
            }
        )

    described.fields.extend(_call_setting_fields(configurations))
    return described


async def get_agent_settings(*, organization_id: int, workflow_id: int) -> dict:
    """An agent's effective voice, speech and model settings as flat fields."""
    state = await _load_state(organization_id, workflow_id)
    described = await _describe(organization_id, state, state.configurations)
    return {
        "workflow_id": state.workflow.id,
        "name": state.workflow.name,
        "version": state.version,
        "version_number": state.version_number,
        "settings": described.fields,
        "notes": [
            *described.notes,
            "Use list_voices_and_models for the providers, models and voices "
            "this organisation can use.",
        ],
    }


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


@dataclass
class _Plan:
    state: _AgentState
    configurations: dict
    changes: list[dict]
    warnings: list[str]


def _match_named(state: _AgentState, value: Any) -> str | None:
    """The override that follows the configuration `value` names."""
    text = str(value).strip() if value is not None else ""
    if text.casefold() in ("", FOLLOW_DEFAULT):
        return None
    matches = [row for row in state.named.values() if text == row.uuid] or [
        row for row in state.named.values() if text.casefold() == row.name.casefold()
    ]
    if len(matches) == 1:
        return matches[0].uuid
    if matches:
        raise _unprocessable(
            f"Invalid value for {BINDING_FIELD}: {value!r} names more than one "
            f"model configuration. Pass its uuid instead: "
            f"{', '.join(row.uuid for row in matches)}"
        )
    raise _unprocessable(
        f"Unknown value {value!r} for {BINDING_FIELD}. Allowed values: "
        f"{', '.join(repr(option) for option in _binding_options(state))}"
    )


def _supports_role(connection: Any, role: str) -> bool:
    return connection_provider(connection.provider) in _catalog().get(role, {})


def _match_connection(state: _AgentState, role: str, value: Any) -> Any:
    candidates = [
        row for row in state.connections.values() if _supports_role(row, role)
    ]
    text = str(value).strip() if value is not None else ""
    matches = [
        row
        for row in candidates
        if text == row.uuid or text.casefold() == row.name.casefold()
    ] or [
        row
        for row in candidates
        if text.casefold() == connection_provider(row.provider).casefold()
    ]
    if len(matches) == 1:
        return matches[0]
    allowed = ", ".join(
        f"{row.name!r} ({connection_provider(row.provider)}, uuid {row.uuid})"
        for row in candidates
    )
    problem = "matches more than one connection" if matches else "is not a connection"
    raise _unprocessable(
        f"Invalid value for {role}.connection: {value!r} {problem} that provides "
        f"{ROLE_LABELS[role]}. Allowed values: {allowed or 'none connected yet'}. "
        f"Pass a connection uuid or name."
    )


async def _resolve_or_explain(
    organization_id: int,
    state: _AgentState,
    configurations: dict,
    requested: list[str],
    providers: dict[str, str],
    *,
    strict: bool = True,
) -> _Described:
    """Describe a candidate document, turning a resolver refusal into a 422."""
    try:
        return await _describe(organization_id, state, configurations, strict=strict)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, str) else "Invalid configuration"
        match = _MODEL_ERROR_RE.match(detail)
        if match and match["role"] in ROLE_LABELS:
            role = match["role"]
            names = [name.strip() for name in (match["fields"] or "").split(",")]
            properties = (
                _catalog()
                .get(role, {})
                .get(providers.get(role, ""), {})
                .get("settings_schema", {})
                .get("properties", {})
            )
            explained = []
            for name in filter(None, names):
                rule = _describe_constraints(_constraints(properties.get(name)))
                explained.append(f"{role}.{name}" + (f" ({rule})" if rule else ""))
            detail = (
                f"Invalid value for {', '.join(explained)}"
                if explained
                else f"Invalid {role} settings"
            )
        raise HTTPException(
            status_code=404 if exc.status_code == 404 else 422,
            detail=f"{detail}. Requested: {', '.join(requested)}.",
        ) from None


def _validate_document(configurations: dict) -> dict:
    """Validate with the schema the API uses and return the sparse document."""
    try:
        validated = WorkflowConfigurationDefaults.model_validate(configurations)
    except ValidationError as exc:
        problems = []
        for error in exc.errors(include_url=False, include_input=False):
            path = ".".join(str(part) for part in error["loc"])
            rule = _describe_constraints(_constraints(_call_setting_property(path)))
            problems.append(f"{path}: {error['msg']}" + (f" ({rule})" if rule else ""))
        raise _unprocessable(f"Invalid value for {'; '.join(problems)}") from None
    # exclude_unset keeps the stored document sparse: keys nobody set stay
    # absent so the runtime defaults keep applying to them.
    document = validated.model_dump(mode="json", exclude_unset=True)
    # Model settings live in the catalog. Retired inline keys are dropped
    # rather than re-imported, as the API's save does.
    document.pop(WORKFLOW_MODEL_CONFIGURATION_V2_OVERRIDE_KEY, None)
    document.pop("model_overrides", None)
    return document


async def _plan_update(organization_id: int, workflow_id: int, changes: Any) -> _Plan:
    if not isinstance(changes, dict) or not changes:
        raise _unprocessable(
            "changes must be a non-empty object mapping field paths from "
            'get_agent_settings to new values, for example {"tts.voice": "..."}'
        )
    state = await _load_state(organization_id, workflow_id)
    before = await _describe(organization_id, state, state.configurations)
    known = before.by_path()

    configurations = deepcopy(state.configurations)
    override = deepcopy(_override(configurations))
    warnings: list[str] = []
    requested = [str(path) for path in changes]

    service_changes: list[tuple[str, str, Any]] = []
    for path, value in changes.items():
        path = str(path)
        role, _, key = path.partition(".")
        if path == BINDING_FIELD or path in CALL_SETTINGS:
            continue
        if role in ROLE_LABELS and key:
            if role not in EDITABLE_ROLES:
                raise _unprocessable(
                    f"Field {path!r} cannot be changed with update_agent_settings. "
                    f"{MODELS_PAGE_HINT}"
                )
            service_changes.append((role, key, value))
            continue
        if path in known and not known[path]["editable"]:
            raise _unprocessable(
                f"Field {path!r} cannot be changed with update_agent_settings. "
                f"{MODELS_PAGE_HINT}"
            )
        editable = [item["field"] for item in before.fields if item["editable"]]
        raise _unprocessable(
            f"Unknown field {path!r}. Editable fields: {', '.join(editable)}"
        )

    # 1. Call-behaviour settings.
    for path in CALL_SETTINGS:
        if path in changes:
            _set_path(configurations, path, changes[path])

    # 2. Which configuration the agent follows. Choosing one replaces any
    #    custom settings: the agent then runs exactly what it names.
    override_touched = False
    if BINDING_FIELD in changes:
        uuid = _match_named(state, changes[BINDING_FIELD])
        if any(key in override for key in _PATCH_KEYS):
            warnings.append(
                f"Setting {BINDING_FIELD} replaces the agent's custom model settings."
            )
        override = {"model_configuration_uuid": uuid} if uuid else {}
        override_touched = True

    # 3. Provider accounts, before the settings that depend on the provider.
    current = before
    connection_changes = [
        (role, value) for role, key, value in service_changes if key == "connection"
    ]
    if override_touched and (service_changes or connection_changes):
        configurations[OVERRIDE_KEY] = override
        current = await _resolve_or_explain(
            organization_id, state, configurations, requested, before.providers
        )
    for role, value in connection_changes:
        _require_active_role(current, role, f"{role}.connection")
        connection = _match_connection(state, role, value)
        selection = dict(override.get(role) or {})
        same_provider = connection_provider(
            connection.provider
        ) == current.providers.get(role)
        if not same_provider:
            selection["settings"] = {}
            warnings.append(
                f"Changing {role}.connection to another provider resets the other "
                f"{role} settings to that provider's defaults."
            )
        elif "mode" in override:
            # A custom configuration takes a named service as given, so keep
            # the settings the agent runs on today instead of resetting them.
            selection["settings"] = {
                **current.settings.get(role, {}),
                **(selection.get("settings") or {}),
            }
        selection["provider_connection_uuid"] = connection.uuid
        override[role] = selection
        override_touched = True
    if connection_changes:
        configurations[OVERRIDE_KEY] = override
        current = await _resolve_or_explain(
            organization_id, state, configurations, requested, current.providers
        )

    # 4. Service settings, checked against the provider the agent ends up on.
    for role, key, value in service_changes:
        if key == "connection":
            continue
        path = f"{role}.{key}"
        _require_active_role(current, role, path)
        provider_id = current.providers[role]
        properties = (
            _catalog()
            .get(role, {})
            .get(provider_id, {})
            .get("settings_schema", {})
            .get("properties", {})
        )
        if key not in properties:
            fields = [f"{role}.connection", *[f"{role}.{name}" for name in properties]]
            raise _unprocessable(
                f"Unknown field {path!r} for provider {provider_id!r}. "
                f"Editable {role} fields: {', '.join(fields)}"
            )
        selection = dict(override.get(role) or {})
        selection["settings"] = {**(selection.get("settings") or {}), key: value}
        override[role] = selection
        override_touched = True

    if override_touched:
        configurations[OVERRIDE_KEY] = override
    document = _validate_document(configurations)
    after = await _resolve_or_explain(
        organization_id,
        state,
        document,
        requested,
        current.providers,
        # As in the API's save: the binding has to resolve only when the
        # document carries one, so a call setting can still be changed on an
        # agent whose organisation has not finished model setup.
        strict=document.get(OVERRIDE_KEY) is not None,
    )

    old, new = before.by_path(), after.by_path()
    diff = [
        {
            "field": path,
            "label": (new.get(path) or old[path])["label"],
            "from": old[path]["value"] if path in old else None,
            "to": new[path]["value"] if path in new else None,
        }
        for path in dict.fromkeys([*old, *new])
        if (old.get(path) or {}).get("value") != (new.get(path) or {}).get("value")
    ]
    changed_paths = {item["field"] for item in diff}
    for path in requested:
        if path not in changed_paths:
            warnings.append(f"{path} is already {changes[path]!r}; nothing to change.")
    if (
        any(path.partition(".")[0] in ROLE_LABELS for path in changed_paths)
        and BINDING_FIELD not in changes
        and not any(key in _override(state.configurations) for key in _PATCH_KEYS)
    ):
        warnings.append(
            "The agent will keep these model settings as its own; later edits to "
            "the shared model configuration will not change them."
        )
    return _Plan(state=state, configurations=document, changes=diff, warnings=warnings)


def _require_active_role(described: _Described, role: str, path: str) -> None:
    if not described.providers:
        raise _unprocessable(
            f"Field {path!r} cannot be changed yet: no model configuration "
            f"resolves for this agent. Set `{BINDING_FIELD}` first, or finish "
            f"model setup on the Models page."
        )
    if role not in described.providers:
        active = [item["field"] for item in described.fields if item["editable"]]
        raise _unprocessable(
            f"Unknown field {path!r}: the agent has no {ROLE_LABELS[role]} service "
            f"in its current mode. Editable fields: {', '.join(active)}"
        )


async def preview_agent_settings_update(
    *, organization_id: int, workflow_id: int, changes: dict
) -> dict:
    """Validate a settings change and report what it would do; saves nothing.

    Raises ``HTTPException`` 404 for an agent outside the organization and 422
    for an unknown field, a field that cannot be edited here, or an invalid
    value; the detail names the field and what it accepts.
    """
    plan = await _plan_update(organization_id, workflow_id, changes)
    return {
        "valid": True,
        "changes": plan.changes,
        "warnings": [*plan.warnings, *([DRAFT_NOTICE] if plan.changes else [])],
    }


async def apply_agent_settings_update(
    *,
    organization_id: int,
    workflow_id: int,
    changes: dict,
    expected_changes: list[dict] | None = None,
) -> dict:
    """Validate a settings change and save it to the agent's draft.

    Same validation and errors as ``preview_agent_settings_update``. The save
    is the one the settings form uses: the configuration document is replaced
    on the agent's draft, leaving the published version untouched.

    ``expected_changes`` is the ``changes`` list of the preview someone
    approved. The save is refused with a 409 when it would now change anything
    else, so nobody approves one change and gets another.
    """
    plan = await _plan_update(organization_id, workflow_id, changes)
    if not plan.changes:
        return {"updated": False, "changes": [], "warnings": plan.warnings}
    if expected_changes is not None and plan.changes != expected_changes:
        raise HTTPException(
            status_code=409,
            detail=(
                "The agent's settings changed since this change was previewed, "
                "so it would no longer do what the preview showed. Nothing was "
                "saved. Call update_agent_settings again for the changes as "
                "they are now."
            ),
        )

    try:
        document = await apply_external_pbx_mapping_policy(
            plan.configurations,
            workflow_id=workflow_id,
            organization_id=organization_id,
        )
    except WorkflowConfigurationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ExternalPBXConfigurationDisabledError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    try:
        await db_client.update_workflow(
            workflow_id=workflow_id,
            name=None,
            workflow_definition=None,
            template_context_variables=None,
            workflow_configurations=document,
            organization_id=organization_id,
            # The change was applied to this document. If someone saved the
            # settings since, the save is refused, not laid over their change.
            expected_workflow_configurations=plan.state.configurations,
        )
    except ValueError as exc:
        # Settings saved, or a catalog reference removed, since validation.
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "updated": True,
        "changes": plan.changes,
        "warnings": [*plan.warnings, DRAFT_NOTICE],
    }


# ---------------------------------------------------------------------------
# Providers, models and voices
# ---------------------------------------------------------------------------


def _matches(query: str | None, *values: Any) -> bool:
    if not query:
        return True
    needle = query.casefold()
    return any(needle in str(value).casefold() for value in values if value)


async def list_voices_and_models(
    *,
    organization_id: int,
    kind: str | None = None,
    provider: str | None = None,
    query: str | None = None,
    limit: int = 30,
    created_by: str | None = None,
) -> dict:
    """Providers, models and voices the organization has a connection for.

    Models and languages come from the configuration registry. Voices come
    from the registry where it lists them, and otherwise from the voice
    catalog the settings form already reads through the organization's saved
    connection (or Dograh's managed catalog). ``created_by`` identifies the
    caller to that managed catalog on self-hosted deployments.
    """
    if kind is not None and kind not in VOICE_KINDS:
        raise _unprocessable(
            f"kind must be one of {list(VOICE_KINDS)} or omitted; got {kind!r}"
        )
    limit = max(1, min(limit, MAX_LISTING_LIMIT))
    roles = (
        ["llm", "tts", "stt"] if kind is None else ["tts" if kind == "voice" else kind]
    )
    connections = await db_client.list_provider_connections(organization_id)

    notes: list[str] = []
    providers: list[dict] = []
    models: list[dict] = []
    voice_sources: list[tuple[dict, dict]] = []
    for role in roles:
        connected: dict[str, list[Any]] = {}
        for row in connections:
            provider_id = connection_provider(row.provider)
            if provider_id in _catalog().get(role, {}):
                connected.setdefault(provider_id, []).append(row)
        if not connected:
            notes.append(
                f"No connected provider offers {ROLE_LABELS[role]}. Add a provider "
                f"connection on the Models page."
            )
            continue
        selected = {
            provider_id: rows
            for provider_id, rows in connected.items()
            if provider is None
            or provider.casefold()
            in (
                provider_id.casefold(),
                _catalog()[role][provider_id]["title"].casefold(),
            )
        }
        if not selected:
            notes.append(
                f"No connected {ROLE_LABELS[role]} provider matches {provider!r}. "
                f"Connected: {', '.join(sorted(connected))}."
            )
            continue
        for provider_id, rows in selected.items():
            schema = _catalog()[role][provider_id]
            properties = schema["settings_schema"].get("properties", {})
            model_rule = _constraints(properties.get("model"))
            language_rule = _constraints(
                properties.get("language") or properties.get("locale")
            )
            entry = {
                "kind": role,
                "provider": provider_id,
                "name": schema["title"],
                "connections": [{"uuid": row.uuid, "name": row.name} for row in rows],
                "default_model": (properties.get("model") or {}).get("default"),
                "custom_model_allowed": bool(model_rule.get("custom_allowed", True)),
                "languages": language_rule.get("options", []),
            }
            providers.append(entry)
            if kind == "voice":
                voice_sources.append((entry, properties))
                continue
            for model in model_rule.get("options", []):
                if _matches(query, model, provider_id, schema["title"]):
                    models.append(
                        {
                            "kind": role,
                            "provider": provider_id,
                            "model": model,
                            "is_default": model == entry["default_model"],
                        }
                    )

    voices: list[dict] = []
    if kind == "voice":
        listings = await asyncio.gather(
            *(
                _provider_voices(organization_id, entry, properties, query, created_by)
                for entry, properties in voice_sources
            )
        )
        for found, note in listings:
            voices.extend(found)
            if note:
                notes.append(note)
    elif kind is None or kind == "tts":
        notes.append('Pass kind="voice" to list the voices of a TTS provider.')

    for name, rows in (("models", models), ("voices", voices)):
        if len(rows) > limit:
            notes.append(
                f"Showing {limit} of {len(rows)} {name}; narrow with `query` or "
                f"`provider`, or raise `limit` (max {MAX_LISTING_LIMIT})."
            )
    return {
        "providers": providers,
        "models": models[:limit],
        "voices": voices[:limit],
        "notes": notes,
    }


async def _provider_voices(
    organization_id: int,
    entry: dict,
    properties: dict,
    query: str | None,
    created_by: str | None,
) -> tuple[list[dict], str | None]:
    """Voices for one TTS provider, and a note when they cannot be listed."""
    provider_id, title = entry["provider"], entry["name"]

    def row(voice_id: str, **extra: Any) -> dict:
        return {
            "provider": provider_id,
            "voice_id": voice_id,
            **{key: value for key, value in extra.items() if value},
        }

    try:
        if provider_id in VOICE_CATALOGS:
            response = await get_connection_voices(
                provider_id,
                organization_id,
                entry["connections"][0]["uuid"],
                q=query,
            )
            listed = response.voices
        elif provider_id == "dograh":
            from api.schemas.voices import VoiceInfo
            from api.services.mps_service_key_client import mps_service_key_client

            payload = await mps_service_key_client.get_voices(
                provider="dograh",
                q=query,
                organization_id=organization_id,
                created_by=created_by,
            )
            listed = [VoiceInfo(**voice) for voice in payload.get("voices", [])]
        else:
            listed = None
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, str) else "request failed"
        return [], f"Could not list {title} voices: {detail}"
    except Exception:  # noqa: BLE001 - a listing failure must not fail the tool
        # Provider and catalog errors can carry account detail; say only that
        # the listing failed.
        return [], (
            f"Could not list {title} voices right now. Pick the voice in the "
            f"agent's Settings (Models) in the UI."
        )

    if listed is not None:
        return [
            row(
                voice.voice_id,
                name=voice.name,
                language=voice.language,
                gender=voice.gender,
                accent=voice.accent,
                description=voice.description,
            )
            for voice in listed
        ], None

    suggestions = _constraints(properties.get("voice")).get("options", [])
    static = [row(voice) for voice in suggestions if _matches(query, voice)]
    if suggestions:
        return static, None
    return [], (
        f"{title} voices cannot be listed here: pick the voice in the agent's "
        f"Settings (Models) in the UI, or pass a voice id from {title} as "
        f"`tts.voice`."
    )
