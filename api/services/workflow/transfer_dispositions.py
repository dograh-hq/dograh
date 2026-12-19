"""System disposition codes for transfer-abandonment cleanup.

Leaf module (no imports) so it can be referenced from the engine, the pipecat
event handlers, the telephony callback routes and the disposition catalog
without creating an import cycle.

These are *system* dispositions, not business outcomes: they describe a transfer
that did not complete because one leg left before both were bridged. They are
added to ``SYSTEM_DISPOSITION_CODES`` and to the terminal-extraction skip set so
the post-call disposition classifier never overwrites them.
"""

# Caller hung up while a transfer was in flight (covers caller-drops-before the
# destination answered, and caller-drops-after-answer during the bridge). The
# destination leg is cancelled/hung up by the cleanup.
CALLER_ABANDONED_DURING_TRANSFER = "caller_abandoned_during_transfer"

# Destination dropped after answering but before the two legs were bridged,
# leaving the caller alone. The caller leg is hung up by the cleanup.
TRANSFER_DESTINATION_DROPPED = "transfer_destination_dropped"

TRANSFER_CLEANUP_DISPOSITIONS: tuple[str, ...] = (
    CALLER_ABANDONED_DURING_TRANSFER,
    TRANSFER_DESTINATION_DROPPED,
)
