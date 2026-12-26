"""End answered calls whose media stream never starts.

A carrier can open the media socket and then never send the ``start`` frame.
No agent can join without it, so the caller would sit in silence until they
gave up.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from loguru import logger

from api.db import db_client
from api.enums import WorkflowRunState
from api.errors.failure import DograhFailure, ErrorSource, ErrorType, log_failure

if TYPE_CHECKING:
    from fastapi import WebSocket

# Carriers send ``start`` within about a second of answer.
STREAM_START_TIMEOUT_SECONDS = 5.0
# Limit on each cleanup step, so a stalled one cannot prolong the silence.
CLEANUP_TIMEOUT_SECONDS = 5.0


class StreamStartTimeout(Exception):
    """The carrier never sent ``awaiting``, the next handshake frame."""

    def __init__(self, awaiting: str, waited: float):
        super().__init__(f"no '{awaiting}' frame after {waited:.1f}s")
        self.awaiting = awaiting
        self.waited = waited


async def receive_handshake_frame(
    websocket: "WebSocket", *, awaiting: str, opened_at: float
) -> str:
    """Receive one handshake frame, within one deadline for the whole handshake.

    ``opened_at`` is the ``time.monotonic()`` at which the handler took the
    socket. Only for carriers that open it once the call is answered; one that
    opens it while the callee's phone rings needs a deadline from the answer.
    """
    remaining = opened_at + STREAM_START_TIMEOUT_SECONDS - time.monotonic()
    try:
        return await asyncio.wait_for(websocket.receive_text(), timeout=remaining)
    except TimeoutError:
        raise StreamStartTimeout(awaiting, time.monotonic() - opened_at) from None


async def end_unstarted_run(
    websocket: "WebSocket",
    workflow_run_id: int,
    timeout: StreamStartTimeout,
    *,
    provider: str,
    hang_up: Callable[[str], Awaitable[bool]],
) -> None:
    """:func:`end_unstarted_call` for the call recorded on the run."""
    call_id = None
    # Without the call ID nothing can hang up, so one failed read is retried.
    for _ in range(2):
        try:
            state = await asyncio.wait_for(
                db_client.get_workflow_run_answer_state(workflow_run_id),
                timeout=CLEANUP_TIMEOUT_SECONDS,
            )
        except Exception as e:
            logger.warning(
                f"[run {workflow_run_id}] Could not read the call ID after a "
                f"stream start timeout: {e!r}"
            )
            continue
        if state:
            run_state, gathered_context, _ = state
            if run_state != WorkflowRunState.INITIALIZED.value:
                # The call is over, or its agent is running on another socket.
                await close_unstarted_socket(websocket)
                return
            call_id = (gathered_context or {}).get("call_id")
        break
    await end_unstarted_call(
        websocket,
        workflow_run_id,
        timeout,
        provider=provider,
        call_id=call_id,
        hang_up=hang_up,
    )


async def end_unstarted_call(
    websocket: "WebSocket",
    workflow_run_id: int,
    timeout: StreamStartTimeout,
    *,
    provider: str,
    call_id: str | None,
    hang_up: Callable[[str], Awaitable[bool]],
) -> None:
    """Report the failure, hang up the call and close its socket.

    The resulting hangup callback is what marks the run and fires its
    post-call integrations.
    """
    message = (
        f"{provider} sent no '{timeout.awaiting}' frame within "
        f"{timeout.waited:.1f}s of an answered call"
    )
    logger.warning(f"[run {workflow_run_id}] {message}; hanging up call_id={call_id}")
    log_failure(
        DograhFailure(
            source=ErrorSource.TELEPHONY,
            type=ErrorType.PROVIDER_ERROR,
            code="stream-start-timeout",
            internal_message=message,
            external_message=(
                "The carrier answered the call but did not start the media "
                "stream, so the agent could not join."
            ),
            provider=provider,
            retryable=True,
        ),
        workflow_run_id=workflow_run_id,
        awaiting_frame=timeout.awaiting,
    )

    try:
        if not call_id or not await asyncio.wait_for(
            hang_up(call_id), timeout=CLEANUP_TIMEOUT_SECONDS
        ):
            logger.warning(
                f"[run {workflow_run_id}] Could not hang up {provider} call "
                f"after stream start timeout"
            )
    except Exception as e:
        logger.warning(
            f"[run {workflow_run_id}] Hangup after {provider} stream start "
            f"timeout failed: {e!r}"
        )
    finally:
        await close_unstarted_socket(websocket)


async def close_unstarted_socket(websocket: "WebSocket") -> None:
    try:
        await websocket.close(code=4408, reason="Stream start timeout")
    except Exception:
        # The hangup usually makes the carrier close the socket first.
        pass
