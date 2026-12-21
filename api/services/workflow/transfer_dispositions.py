"""System disposition codes for transfer-abandonment cleanup.

Leaf module (no imports) so it can be referenced from the engine, the transfer
tool handler, the telephony callback routes and the disposition catalog without
creating an import cycle.

This is a *system* disposition, not a business outcome: it marks a transfer that
did not complete because a leg left before the two were bridged. It is added to
``SYSTEM_DISPOSITION_CODES`` and, via ``TRANSFER_CLEANUP_DISPOSITIONS``,
suppresses post-call disposition reclassification so the classifier never
overwrites it. Variable extraction still runs -- a real conversation happened
before the transfer.
"""

# Caller hung up while the transfer was still pending -- the destination had not
# answered yet (caller-drops-during-ring). Recorded by the transfer tool handler
# on a caller_hangup failure; the orphaned destination leg is cancelled by the
# cleanup. A caller who drops *after* the destination answers is not covered
# here: the handler has already returned transfer_call by then (known gap).
CALLER_ABANDONED_DURING_TRANSFER = "caller_abandoned_during_transfer"

TRANSFER_CLEANUP_DISPOSITIONS: tuple[str, ...] = (
    CALLER_ABANDONED_DURING_TRANSFER,
)
