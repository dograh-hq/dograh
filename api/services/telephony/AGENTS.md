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
- For per-call status URLs, use `attempt_callback_url` at placement and
  `WebhookRun.verify_status` after authenticating the callback. Recovery
  requires a terminal event and a carrier record confirming the call ID,
  destination and terminal state via `parse_call_record`.
- Use the indexed voice recovery deadline for interactive calls. Campaigns
  own their dispatch and retry policy. Keep provider-specific branching out of shared
  admission, timeout selection and completion jobs.
