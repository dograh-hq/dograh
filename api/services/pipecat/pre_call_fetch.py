"""Pre-call HTTP data fetch for StartCall node.

Executes an HTTP request before a voice call starts to enrich the
call context with data from external systems (CRM, ERP, etc.).
"""

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Optional

import httpx
from loguru import logger

from api.db import db_client
from api.errors.failure import (
    DograhFailure,
    ErrorSource,
    ErrorType,
    classify_exception,
    classify_http_response,
    log_failure,
    redact_failure_message,
)
from api.services.workflow.dto import DEFAULT_PRE_CALL_FETCH_BODY
from api.services.workflow.initial_context import merge_external_initial_context
from api.utils.credential_auth import build_auth_header
from api.utils.template_renderer import (
    render_body_template,
    render_template,
    render_url_template,
)
from api.utils.url_security import user_http_client, validate_outbound_headers

PRE_CALL_FETCH_TIMEOUT_SECONDS = 10


@dataclass(frozen=True)
class PreCallFetchResult:
    initial_context: dict = field(default_factory=dict)
    # The hook's `model_overrides` exactly as returned, or None when absent.
    # It is validated where it is applied, after the caller is connected, so
    # a malformed value is rejected there rather than failing the fetch.
    model_overrides: Any = None
    outcome: str = "unavailable"


def _extract_model_overrides(response_data: dict) -> Any:
    container = response_data.get("call_inbound")
    if not isinstance(container, dict):
        container = response_data
    return container.get("model_overrides")


def _extract_initial_context(response_data: Dict[str, Any]) -> Dict[str, Any]:
    """Pull the context variables out of a pre-call fetch response.

    The canonical key is ``initial_context``. The legacy ``dynamic_variables``
    key is still accepted for backward compatibility, so existing endpoints
    keep working; ``initial_context`` takes precedence when both are present.

    Either key may appear at the top level or nested under ``call_inbound``:
        {"call_inbound": {"initial_context": {...}}} | {"initial_context": {...}}
        {"call_inbound": {"dynamic_variables": {...}}} | {"dynamic_variables": {...}}
    """
    container = response_data.get("call_inbound")
    if not isinstance(container, dict):
        container = response_data

    for key in ("initial_context", "dynamic_variables"):
        value = container.get(key)
        if isinstance(value, dict):
            # Pre-call fetch may enrich or override call-level context, including
            # the greeting. Only reserved run-owned metadata is discarded.
            return merge_external_initial_context({}, value)

    return {}


def _render_context(
    call_context_vars: Dict[str, Any],
    workflow_id: int,
    workflow_run_id: Optional[int],
) -> Dict[str, Any]:
    """Variables available to the request templates.

    The call's initial context (telephony numbers, API-trigger context,
    campaign CSV columns) plus the agent and run ids
    (``PRE_CALL_FETCH_VARIABLES``), which always win so the default body
    cannot be redirected by a context key of the same name.
    """
    context = call_context_vars.copy()
    context.update(agent_id=workflow_id, workflow_run_id=workflow_run_id)
    return context


def _default_body(workflow_run_id: Optional[int]) -> Dict[str, Any]:
    """The default payload; it has no ``workflow_run_id`` when the run has none."""
    if workflow_run_id is not None:
        return DEFAULT_PRE_CALL_FETCH_BODY
    call_inbound = {
        key: value
        for key, value in DEFAULT_PRE_CALL_FETCH_BODY["call_inbound"].items()
        if key != "workflow_run_id"
    }
    return {**DEFAULT_PRE_CALL_FETCH_BODY, "call_inbound": call_inbound}


def _build_request(
    *,
    url: str,
    method: Optional[str],
    custom_headers: Optional[Iterable[Any]],
    body_template: Optional[dict],
    render_context: Dict[str, Any],
    host_context: Dict[str, Any],
    workflow_run_id: Optional[int],
) -> tuple[str, str, Optional[Any], httpx.Headers]:
    """Render the request from the node's templates.

    Raises ``ValueError`` (or the renderer's own error) when the configuration
    cannot produce a request, such as an unsupported method or a URL whose path
    or host is missing a value.
    """
    http_method = method or "POST"
    if http_method not in ("GET", "POST"):
        raise ValueError(f"Unsupported pre-call fetch method {http_method!r}")

    request_url = render_url_template(
        url,
        render_context,
        allow_missing_in_query=True,
        host_context=host_context,
    )

    payload = None
    if http_method == "POST":
        payload = render_body_template(
            body_template
            if body_template is not None
            else _default_body(workflow_run_id),
            render_context,
        )

    # Header names are case-insensitive: httpx.Headers makes a later
    # "Authorization" replace a custom "authorization" instead of sending both.
    headers = httpx.Headers()
    if payload is not None:
        headers["Content-Type"] = "application/json"
    for key, value in _header_pairs(custom_headers):
        headers[key] = str(render_template(value, render_context))
    return http_method, request_url, payload, headers


def _header_pairs(custom_headers: Optional[Iterable[Any]]) -> list[tuple[str, str]]:
    pairs = []
    for header in custom_headers or []:
        if isinstance(header, dict):
            key, value = header.get("key"), header.get("value")
        else:
            key, value = getattr(header, "key", None), getattr(header, "value", None)
        if key and value:
            pairs.append((str(key), str(value)))
    return pairs


async def execute_pre_call_fetch(
    *,
    url: str,
    credential_uuid: Optional[str],
    call_context_vars: Dict[str, Any],
    workflow_id: int,
    organization_id: int,
) -> Dict[str, Any]:
    """Compatibility wrapper for callers that only consume context enrichment."""
    result = await execute_pre_call_fetch_result(
        url=url,
        credential_uuid=credential_uuid,
        call_context_vars=call_context_vars,
        workflow_id=workflow_id,
        organization_id=organization_id,
    )
    return result.initial_context


async def execute_pre_call_fetch_result(
    *,
    url: str,
    credential_uuid: Optional[str],
    call_context_vars: Dict[str, Any],
    workflow_id: int,
    organization_id: int,
    workflow_run_id: int | None = None,
    method: Optional[str] = None,
    custom_headers: Optional[Iterable[Any]] = None,
    body_template: Optional[dict] = None,
) -> PreCallFetchResult:
    """Execute the Start-node HTTP request that fetches data before a call.

    The URL, custom header values and JSON body are templates rendered against
    the call's initial context plus ``agent_id`` and ``workflow_run_id``.
    Missing variables render as empty strings in the body, header values and
    the URL query; a missing value in the URL path or host skips the fetch. A
    node without a custom body sends :data:`DEFAULT_PRE_CALL_FETCH_BODY`,
    without ``workflow_run_id`` when the run has none; GET requests send no
    body. The response JSON is returned as a dict to be merged
    into initial_context.

    Returns:
        Context and the raw model-override envelope on success, an unavailable
        outcome on network failure or a configuration that cannot render.
    """
    render_context = _render_context(call_context_vars, workflow_id, workflow_run_id)

    # A configuration problem must not block the call: log it and continue
    # without fetched data, as for any other fetch failure.
    try:
        http_method, request_url, payload, headers = _build_request(
            url=url,
            method=method,
            custom_headers=custom_headers,
            body_template=body_template,
            render_context=render_context,
            host_context=call_context_vars,
            workflow_run_id=workflow_run_id,
        )
    except Exception as e:
        log_failure(
            DograhFailure(
                source=ErrorSource.INTEGRATION,
                type=ErrorType.CONFIG_ERROR,
                code="pre-call-fetch-invalid-request",
                internal_message=f"Pre-call fetch request could not be built: {e}",
                external_message=(
                    "The pre-call fetch request could not be built from its "
                    "configuration."
                ),
                provider="pre-call-fetch",
                error_owner="user",
                retryable=False,
            ),
            organization_id=organization_id,
            workflow_id=workflow_id,
        )
        return PreCallFetchResult()

    # The credential and the idempotency key are applied after the custom
    # headers so a custom header cannot replace either.
    if credential_uuid:
        try:
            credential = await db_client.get_credential_by_uuid(
                credential_uuid, organization_id
            )
            if credential:
                headers.update(build_auth_header(credential))
            else:
                log_failure(
                    DograhFailure(
                        source=ErrorSource.INTEGRATION,
                        type=ErrorType.CONFIG_ERROR,
                        code="pre-call-fetch-credential-not-found",
                        internal_message="Pre-call fetch credential was not found",
                        external_message="The credential configured for pre-call fetch no longer exists.",
                        provider="pre-call-fetch",
                        error_owner="user",
                        retryable=False,
                    ),
                    organization_id=organization_id,
                    workflow_id=workflow_id,
                )
        except Exception as e:
            log_failure(
                classify_exception(
                    e,
                    source=ErrorSource.INTEGRATION,
                    provider="pre-call-fetch",
                    error_owner="user",
                ),
                organization_id=organization_id,
                workflow_id=workflow_id,
            )

    if workflow_run_id is not None:
        headers["Idempotency-Key"] = f"dograh-pre-call-{workflow_run_id}"

    # Log the configured URL, not the rendered one: rendered query values
    # can carry contact data from the campaign row.
    logger.info(f"Pre-call fetch: {http_method} {redact_failure_message(url)}")

    try:
        validate_outbound_headers(headers)
        async with user_http_client(timeout=PRE_CALL_FETCH_TIMEOUT_SECONDS) as client:
            response = await client.request(
                http_method, request_url, headers=headers, json=payload
            )

            try:
                response_data = response.json()
            except Exception:
                response_data = {}

            if response.is_success:
                if not isinstance(response_data, dict):
                    log_failure(
                        DograhFailure(
                            source=ErrorSource.INTEGRATION,
                            type=ErrorType.CONFIG_ERROR,
                            code="pre-call-fetch-invalid-response",
                            internal_message="Pre-call fetch response was not a JSON object",
                            external_message="The pre-call fetch endpoint returned an invalid response.",
                            provider="pre-call-fetch",
                            error_owner="user",
                            retryable=False,
                        ),
                        organization_id=organization_id,
                        workflow_id=workflow_id,
                    )
                    return PreCallFetchResult()

                # Extract the variables to merge into initial_context. Prefers
                # the canonical `initial_context` key, falling back to the
                # legacy `dynamic_variables` key for backward compatibility.
                initial_context_vars = _extract_initial_context(response_data)

                logger.info(
                    f"Pre-call fetch: success ({response.status_code}), "
                    f"initial_context keys: {list(initial_context_vars.keys())}"
                )
                return PreCallFetchResult(
                    initial_context=initial_context_vars,
                    model_overrides=_extract_model_overrides(response_data),
                    outcome="completed",
                )
            else:
                log_failure(
                    classify_http_response(
                        response.status_code,
                        f"Pre-call fetch returned HTTP {response.status_code}: "
                        f"{response.text[:200]}",
                        source=ErrorSource.INTEGRATION,
                        provider="pre-call-fetch",
                        error_owner="user",
                    ),
                    organization_id=organization_id,
                    workflow_id=workflow_id,
                )
                return PreCallFetchResult()

    except httpx.TimeoutException as e:
        log_failure(
            classify_exception(
                e,
                source=ErrorSource.INTEGRATION,
                provider="pre-call-fetch",
                error_owner="user",
            ),
            organization_id=organization_id,
            workflow_id=workflow_id,
        )
        return PreCallFetchResult()
    except httpx.RequestError as e:
        log_failure(
            classify_exception(
                e,
                source=ErrorSource.INTEGRATION,
                provider="pre-call-fetch",
                error_owner="user",
            ),
            organization_id=organization_id,
            workflow_id=workflow_id,
        )
        return PreCallFetchResult()
    except Exception as e:
        log_failure(
            classify_exception(
                e,
                source=ErrorSource.INTEGRATION,
                provider="pre-call-fetch",
                error_owner="user",
            ),
            organization_id=organization_id,
            workflow_id=workflow_id,
        )
        return PreCallFetchResult()
