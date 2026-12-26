# Telephony

Shared telephony code lives here. Provider-specific code lives in `providers/`;
read `providers/AGENTS.md` before changing a provider package.

- Keep cross-provider contracts, registry/factory wiring, shared status/transfer handling, and org-scoped config resolution in this folder.
- Keep provider-specific transports, serializers, config models, and webhook handlers in `providers/`.
- Resolve providers through the shared telephony helpers in this folder; do not instantiate provider classes directly from routes, tasks, or unrelated services.
- Keep telephony config lookups tenant-safe and respect any run-scoped telephony configuration carried on a workflow run.
- Keep provider-specific HTTP routes in provider packages; shared route glue belongs in `api/routes/`.

## Call lifecycle

- Authenticate provider events and normalize their metadata inside the adapter.
  Pass verified inbound calls to `admit_inbound_call` for capacity, run creation,
  duplicate prevention, quota checks and failed setup cleanup.
- Use `OutboundAttempt` for outbound placement. An adapter that can return
  verifiable attempt metadata may consume `attempt_id` explicitly. A run ID
  or media frame alone cannot establish a missing call binding.
- With per-call status URLs, send `attempt_callback_url` at placement and
  call `WebhookRun.verify_status` after authenticating the callback. To bind
  an uncertain placement through this path, require a terminal event, a
  matching attempt token and a `parse_call_record` result confirming the
  carrier call ID, destination and terminal state.
- For account-wide events, `resolve_early_outbound_call` accepts the attempt
  marker retrieved from the carrier record for the authenticated event.
  For an already bound call, the deadline sweep uses `call_has_ended` when
  it needs carrier confirmation.
- Use the indexed voice recovery deadline for interactive calls. Campaigns
  own their dispatch and retry policy. Keep provider-specific branching out
  of shared admission, timeout selection and completion jobs.
