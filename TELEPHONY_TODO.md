# Managed telephony v1

## Implemented

- [x] Provider-independent rental manager and a Plivo transport adapter. Core
      owns the ledger; authenticated deployment selects the carrier account.
- [x] Serialize provisioning/rental operations across processes. Collect purchase
      credits atomically; refund confirmed failures once. Preserve unknown outcomes.
- [x] Persist purchase parameters and main/subaccount identity for recovery.
- [x] Core worker renews once per period, emails reminders during the three days
      before renewal, and releases unpaid numbers without a grace period.
- [x] Retry failed carrier cleanup. Separate jobs prevent one failing account from
      blocking maintenance of other accounts.
- [x] Provider-neutral API includes terminal rentals and pagination. Dograh polls
      every five minutes, disables released numbers, and clears default caller ID.
      Provider refreshes preserve rental metadata; edits cannot revive a release.
- [x] Persist purchase retry identity in the browser and restore pending purchases.
- [x] Core polls completed carrier calls, including calls absent from Dograh's
      workflow records. Verified USD cost is charged at 100 credits/USD, no markup.
      Provider/account/call identity prevents duplicate debits; corrections append
      adjustments. No call preauthorization or duration budget. Negative balances
      are possible. Existing platform/model billing stays separate.
- [x] PostgreSQL concurrency/ledger/migration tests and provider, worker, reminder,
      tenant isolation, polling and UI recovery tests.

## Rollout

- [ ] Review existing rentals and enable `MANAGED_TELEPHONY_BILLING_ENABLED=true`
      on core, then restart the core worker. Default is false: installing this
      change alone does not start automatic debits, reminders or carrier releases.
      Dograh polling runs independently. Configure Resend and Stack for reminders.
- [ ] Verify a real purchase, inbound/outbound call, carrier CDR and release with
      a designated test account. Automated tests never purchase carrier resources.

## Operational policy and limits

- Rental price is fixed for that rental. Renewals use its stored paid-through
  timestamp; the first period is one calendar month from purchase. Jobs run every
  five minutes, so renewal/release is eventually processed, not instantaneous.
  A carrier's date-only renewal field does not establish its exact billing cutoff;
  carrier costs can accrue during delayed cleanup. No promise of cost-free grace.
- Call collection begins when the first enabled worker visits an account, not at
  its historic creation date. It waits ten minutes for completed records, revisits
  seven days for corrections, and catches up one day per job after outages. Older
  corrections and outages beyond carrier CDR retention need operator reconciliation.
- A lost purchase response followed by carrier 404 stays pending and retains the
  debit; it is not safe evidence that a delayed request cannot still succeed.
  Ambiguous provisioning behaves similarly. Operators must resolve persistently
  unknown operations against carrier records before retrying/refunding manually.
- Existing WIP rental rows lack pinned main-account IDs and purchase parameters.
  Keep their deployment carrier mapping unchanged through migration; unresolved
  old purchases are inspected rather than sent again.
- No MPS-to-Dograh callbacks, regional ledgers, or new payment system.

## Future scope

- [ ] Additional adapters (Vobiz, Telnyx, Cloudonix), their country/type UI and
      compliance requirements. Plivo US local numbers are the only offering now.
- [ ] Non-USD conversion policy; explicit customer rate cards/markup if desired.
- [ ] Optional call budgets/preauthorization, not part of this version.
