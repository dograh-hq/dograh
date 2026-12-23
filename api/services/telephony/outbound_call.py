"""Persist the provider identity of an accepted interactive outbound call."""

from loguru import logger

from api.services.telephony.base import CallInitiationResult


async def save_outbound_call(
    db,
    run_id: int,
    result: CallInitiationResult,
    gathered_context: dict,
    initial_context: dict,
    *,
    organization_id: int,
    config_id: int,
) -> None:
    # A successful dial may already have live media. Never report it as a
    # rejection or invite a second dial just because optional metadata failed.
    call_id = gathered_context.get("call_id") or result.call_id
    try:
        await db.update_workflow_run(
            run_id=run_id,
            organization_id=organization_id,
            gathered_context={**gathered_context, "call_id": call_id},
            initial_context=initial_context,
        )
    except Exception:
        logger.warning("Retrying just the provider binding for outbound run {}", run_id)
        try:
            await db.update_workflow_run(
                run_id=run_id,
                organization_id=organization_id,
                only_if_unfinished=True,
                initial_context={"telephony_configuration_id": config_id},
                gathered_context={"call_id": call_id},
            )
        except Exception:
            # A callback can still bind it. If none arrives, the existing
            # startup deadline covers runs that never acquired media.
            logger.exception("Could not save outbound call binding for run {}", run_id)
