"""GENERATED — do not edit by hand.

Regenerate with `python -m dograh_sdk.codegen` against the target
Dograh backend. Source of truth: the backend's model-backed node-spec
catalog served from `/api/v1/node-types`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal, Optional

from dograh_sdk.typed._base import TypedNode


@dataclass(kw_only=True)
class StartCall_Extraction_variablesRow:
    """
    Each entry declares one variable to capture, with its name, data type,
    and extraction hint. Call outcomes are configured separately in workflow
    settings.
    """

    name: str
    """
    snake_case identifier used downstream.
    """
    type: Literal['string', 'number', 'boolean'] = 'string'
    """
    Data type of the extracted value.
    """
    prompt: Optional[str] = None
    """
    Per-variable hint describing what to look for.
    """
@dataclass(kw_only=True)
class StartCall_Pre_call_fetch_headersRow:
    """
    Additional HTTP headers sent with the pre-call request. Values support
    {{template_variables}}.
    """

    key: str
    """
    HTTP header name (e.g., 'X-Source').
    """
    value: str
    """
    Header value (supports {{template_variables}}).
    """

@dataclass(kw_only=True)
class StartCall(TypedNode):
    """
    Entry point of the workflow — plays a greeting and opens the
    conversation.  LLM hint: The entry point of every workflow (exactly one
    required). Plays an optional greeting, can fetch context from an
    external API before the call begins, and executes the first
    conversational turn. The pre-call fetch URL, header values and JSON body
    accept {{template_variables}} from the call's initial context (including
    campaign CSV columns), plus `agent_id` and `workflow_run_id`; a missing
    variable renders as an empty string.
    """

    type: ClassVar[str] = 'startCall'

    prompt: str
    """
    Agent system prompt for the opening turn. Supports
    {{template_variables}} from pre-call fetch and the initial context.
    """

    name: str = 'Start Call'
    """
    Short identifier shown in the canvas and call logs.
    """

    greeting_type: Literal['text', 'audio'] = 'text'
    """
    Whether the optional greeting is spoken via TTS from text or played from
    a pre-recorded audio file.
    """

    greeting: Optional[str] = None
    """
    Text spoken via TTS at the start of the call. Supports
    {{template_variables}}. Leave empty to skip the greeting.
    """

    greeting_recording_id: Optional[str] = None
    """
    Pre-recorded audio file played at the start of the call. Required when
    Greeting Type is Pre-recorded Audio.
    """

    allow_greeting_interrupt: bool = True
    """
    Let the caller interrupt the opening greeting. When off, caller speech
    is retained until the greeting finishes. Applies to cascade and realtime
    openings. Realtime uses provider or local speech detection according to
    the adapter when interruptions are allowed.
    """

    greeting_interrupt_min_words: int = 2
    """
    Cascade only: interrupt when the caller's transcription contains at
    least this many words. Realtime providers do not support this word
    threshold; they use provider or local speech detection according to the
    adapter.
    """

    ignore_greeting_speech: bool = False
    """
    Realtime only: when the greeting cannot be interrupted, drop what the
    caller said before and during it instead of answering it once the
    greeting ends.
    Useful for outbound calls, where the caller's first words ("Hello?") are
    not an answer to the greeting. The dropped speech is not transcribed.
    """

    allow_interrupt: bool = False
    """
    Allow the caller to interrupt responses after the opening greeting.
    """

    add_global_prompt: bool = True
    """
    When true and a Global node exists, prepends the global prompt to this
    node's prompt at runtime.
    """

    delayed_start: bool = False
    """
    Listen before the opening in cascade and realtime calls. If the caller
    speaks first, respond to them instead. Enabled voicemail handling can
    resolve a human answer sooner.
    """

    delayed_start_duration: float = 1.2
    """
    Seconds to listen for a silent answer before opening. 0–10. With
    voicemail handling, replaces its default 1.2-second window.
    """

    extraction_enabled: bool = False
    """
    When true, runs an LLM extraction pass for this node.
    """

    extraction_prompt: Optional[str] = None
    """
    Overall instructions guiding variable extraction.
    """

    extraction_variables: list[StartCall_Extraction_variablesRow] = field(default_factory=list)
    """
    Each entry declares one variable to capture, with its name, data type,
    and extraction hint. Call outcomes are configured separately in workflow
    settings.
    """

    tool_uuids: list[str] = field(default_factory=list)
    """
    Tools the agent can invoke during the opening turn.
    """

    document_uuids: list[str] = field(default_factory=list)
    """
    Documents the agent can reference.
    """

    pre_call_fetch_mode: Literal['disabled', 'always', 'inbound', 'outbound'] = 'disabled'
    """
    Controls when an HTTP request is made to enrich the call context before
    the Start node opens.
    """

    pre_call_fetch_method: Literal['POST', 'GET'] = 'POST'
    """
    HTTP verb used for the pre-call request.
    """

    pre_call_fetch_url: Optional[str] = None
    """
    URL the pre-call request is sent to. Supports {{template_variables}},
    e.g. `?zone={{zone_id}}`; values are URL-encoded and missing ones render
    empty.
    """

    pre_call_fetch_credential_uuid: Optional[str] = None
    """
    Optional credential attached to the pre-call request.
    """

    pre_call_fetch_headers: list[StartCall_Pre_call_fetch_headersRow] = field(default_factory=list)
    """
    Additional HTTP headers sent with the pre-call request. Values support
    {{template_variables}}.
    """

    pre_call_fetch_body: dict[str, Any] = field(default_factory=lambda: {'event': 'call_inbound', 'call_inbound': {'agent_id': '{{agent_id}}', 'workflow_run_id': '{{workflow_run_id}}', 'from_number': '{{caller_number}}', 'to_number': '{{called_number}}'}})
    """
    JSON body of the POST request. Values support {{template_variables}}
    from the call's initial context, such as campaign CSV columns, plus
    `{{agent_id}}` and `{{workflow_run_id}}`. A value that is exactly one
    variable keeps its type; missing variables render as empty strings.
    """

