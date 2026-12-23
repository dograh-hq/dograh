# Managed number rollout

## Implemented in Dograh

- [x] Provision a Plivo subaccount and Application for each eligible hosted
      workspace. Keep customer-provided accounts separate.
- [x] Search and rent US local voice numbers. Show recurring charges, store the
      purchase key across retries, and release the rental before removing it.
- [x] Match the called number against active configurations and require exactly
      one valid account-specific Plivo V3 signature before choosing a workflow.
- [x] Poll rental status every five minutes. Disable released numbers and
      clear their default caller ID without requiring a callback from MPS.

## Before deploying Dograh

- [ ] Verify that MPS serves `PUT /api/v1/cloudonix/domains/self` for hosted
      and self-hosted installations. Cloudonix provisioning runs independently
      of the Plivo flag when a workspace first claims its provider lease.

## Before enabling a hosted deployment

- [ ] Deploy the MPS migrations and managed number API first. Configure the
      carrier account, encryption, regional forwarding and renewal reminders.
      Review existing rentals before enabling automatic billing on core.
- [ ] Enable MANAGED_PLIVO_ENABLED on Dograh and verify the public HTTPS
      endpoint and WebSocket URL. Keep the flag off for self-hosted installs.
- [ ] Validate a live purchase, inbound and outbound audio, carrier cost
      settlement, a reminder, and release with a designated test account.
      Verify that a second organization listing the number receives no run.
- [ ] Verify that an unpaid renewal disables the caller ID on the next sync.
      Check any purchase with an unresolved carrier response before retrying
      with a new key. Only a confirmed failure permits a new attempt.

See the [Plivo setup guide](docs/integrations/telephony/plivo.mdx).

## Shared call lifecycle

- [ ] Apply Alembic revision `68d28d77bef4` before switching off the previous
      sweep so pending interactive calls have an indexed recovery deadline.

- [x] Give outbound attempts a common identity, distinguish unknown outcomes
      from rejections and require verified evidence before binding a late call.
- [x] Recover uncertain interactive calls through the indexed voice deadline.
      Preserve pending calls during the rollout and keep campaign retry ownership.
- [x] Share inbound admission, duplicate prevention, quota and slot cleanup
      across HTTP, Dial, WhatsApp and ARI.
- [x] Filter configurations by account in the database and bound early media lookups.
- [x] Exercise callback, cancellation, duplicate and timeout races in tests.
