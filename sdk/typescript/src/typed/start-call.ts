// GENERATED — do not edit by hand.
//
// Regenerate with `npm run codegen` against the target Dograh backend.
// Source of truth: the backend's model-backed node-spec catalog served
// from `/api/v1/node-types`.

/**
 * Each entry declares one variable to capture, with its name, data type, and extraction hint. Call outcomes are configured separately in workflow settings.
 */
export interface StartCallExtraction_variablesRow {
    /**
     * snake_case identifier used downstream.
     */
    name: string;
    /**
     * Data type of the extracted value.
     */
    type: "string" | "number" | "boolean";
    /**
     * Per-variable hint describing what to look for.
     */
    prompt?: string;
}
/**
 * Additional HTTP headers sent with the pre-call request. Values support {{template_variables}}.
 */
export interface StartCallPre_call_fetch_headersRow {
    /**
     * HTTP header name (e.g., 'X-Source').
     */
    key: string;
    /**
     * Header value (supports {{template_variables}}).
     */
    value: string;
}

/**
 * Entry point of the workflow — plays a greeting and opens the conversation.
 *
 * LLM hint: The entry point of every workflow (exactly one required). Plays an optional greeting, can fetch context from an external API before the call begins, and executes the first conversational turn. The pre-call fetch URL, header values and JSON body accept {{template_variables}} from the call's initial context (including campaign CSV columns), plus `agent_id` and `workflow_run_id`; a missing variable renders as an empty string.
 */
export interface StartCall {
    type: "startCall";
    /**
     * Short identifier shown in the canvas and call logs.
     */
    name?: string;
    /**
     * Whether the optional greeting is spoken via TTS from text or played from a pre-recorded audio file.
     */
    greeting_type?: "text" | "audio";
    /**
     * Text spoken via TTS at the start of the call. Supports {{template_variables}}. Leave empty to skip the greeting.
     */
    greeting?: string;
    /**
     * Pre-recorded audio file played at the start of the call. Required when Greeting Type is Pre-recorded Audio.
     *
     * LLM hint: Value is the numeric database `id` as a string. Use the `list_recordings` MCP tool to discover available recordings.
     */
    greeting_recording_id?: string;
    /**
     * Let the caller interrupt the opening greeting. When off, caller speech is retained until the greeting finishes. Applies to cascade and realtime openings. Realtime uses provider or local speech detection according to the adapter when interruptions are allowed.
     */
    allow_greeting_interrupt?: boolean;
    /**
     * Cascade only: interrupt when the caller's transcription contains at least this many words. Realtime providers do not support this word threshold; they use provider or local speech detection according to the adapter.
     */
    greeting_interrupt_min_words?: number;
    /**
     * Realtime only: when the greeting cannot be interrupted, drop what the caller said before and during it instead of answering it once the greeting ends. Useful for outbound calls, where the caller's first words ("Hello?") are not an answer to the greeting. The dropped speech is not transcribed.
     */
    ignore_greeting_speech?: boolean;
    /**
     * Agent system prompt for the opening turn. Supports {{template_variables}} from pre-call fetch and the initial context.
     */
    prompt: string;
    /**
     * Allow the caller to interrupt responses after the opening greeting.
     */
    allow_interrupt?: boolean;
    /**
     * When true and a Global node exists, prepends the global prompt to this node's prompt at runtime.
     */
    add_global_prompt?: boolean;
    /**
     * Listen before the opening in cascade and realtime calls. If the caller speaks first, respond to them instead. Enabled voicemail handling can resolve a human answer sooner.
     */
    delayed_start?: boolean;
    /**
     * Seconds to listen for a silent answer before opening. 0–10. With voicemail handling, replaces its default 1.2-second window.
     */
    delayed_start_duration?: number;
    /**
     * When true, runs an LLM extraction pass for this node.
     */
    extraction_enabled?: boolean;
    /**
     * Overall instructions guiding variable extraction.
     */
    extraction_prompt?: string;
    /**
     * Each entry declares one variable to capture, with its name, data type, and extraction hint. Call outcomes are configured separately in workflow settings.
     */
    extraction_variables?: Array<StartCallExtraction_variablesRow>;
    /**
     * Tools the agent can invoke during the opening turn.
     *
     * LLM hint: List of tool UUIDs from `list_tools`.
     */
    tool_uuids?: string[];
    /**
     * Documents the agent can reference.
     *
     * LLM hint: List of document UUIDs from `list_documents`.
     */
    document_uuids?: string[];
    /**
     * Controls when an HTTP request is made to enrich the call context before the Start node opens.
     */
    pre_call_fetch_mode?: "disabled" | "always" | "inbound" | "outbound";
    /**
     * HTTP verb used for the pre-call request.
     */
    pre_call_fetch_method?: "POST" | "GET";
    /**
     * URL the pre-call request is sent to. Supports {{template_variables}}, e.g. `?zone={{zone_id}}`; values are URL-encoded and missing ones render empty.
     */
    pre_call_fetch_url?: string;
    /**
     * Optional credential attached to the pre-call request.
     *
     * LLM hint: Credential UUID from `list_credentials`.
     */
    pre_call_fetch_credential_uuid?: string;
    /**
     * Additional HTTP headers sent with the pre-call request. Values support {{template_variables}}.
     */
    pre_call_fetch_headers?: Array<StartCallPre_call_fetch_headersRow>;
    /**
     * JSON body of the POST request. Values support {{template_variables}} from the call's initial context, such as campaign CSV columns, plus `{{agent_id}}` and `{{workflow_run_id}}`. A value that is exactly one variable keeps its type; missing variables render as empty strings.
     */
    pre_call_fetch_body?: Record<string, unknown>;
}

/** Factory — sets `type` for you so you don't repeat the discriminator. */
export function startCall(input: Omit<StartCall, "type">): StartCall {
    return { type: "startCall", ...input };
}
