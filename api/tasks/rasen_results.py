"""Copy what Rasen kept for a call onto the Dograh run."""

from datetime import timedelta

from loguru import logger
from pipecat.utils.run_context import set_current_org_id, set_current_run_id

from api.db import db_client
from api.enums import WorkflowRunMode
from api.services.configuration.registry import ServiceProviders
from api.services.configuration.run_model_configuration import (
    get_effective_ai_model_configuration_for_run,
)
from api.services.pipecat.realtime.rasen_api import RasenAPI, RasenAPIError
from api.tasks.function_names import FunctionNames

# Rasen normally finishes the summary within a minute of the call.
RETRY_DELAY = timedelta(seconds=20)
MAX_ATTEMPTS = 15
_SETTLED = {"ready", "failed", "unavailable", "absent", "not_requested"}


async def enqueue_rasen_results(workflow_run_id: int, attempt: int = 1) -> None:
    from api.tasks.arq import enqueue_job

    await enqueue_job(
        FunctionNames.FETCH_RASEN_RESULTS,
        workflow_run_id,
        attempt,
        _job_id=f"rasen-results-{workflow_run_id}-{attempt}",
        _defer_by=RETRY_DELAY,
    )


async def fetch_rasen_results(_ctx, workflow_run_id: int, attempt: int = 1) -> None:
    set_current_run_id(str(workflow_run_id))
    run, organization_id = await db_client.get_workflow_run_with_context(
        workflow_run_id
    )
    call_id = ((run.annotations if run else None) or {}).get("rasen_call_id")
    if not call_id or organization_id is None:
        return
    if run.mode == WorkflowRunMode.TEXTCHAT.value:
        return  # its annotations come from the client, so they prove nothing
    set_current_org_id(organization_id)
    configuration = await get_effective_ai_model_configuration_for_run(
        organization_id=organization_id, workflow_run=run
    )
    realtime = configuration.realtime
    if realtime is None or realtime.provider != ServiceProviders.RASEN_REALTIME.value:
        return
    api = RasenAPI(realtime.api_key, realtime.base_url)
    last = attempt >= MAX_ATTEMPTS
    try:
        call = await api.request("GET", f"/calls/{call_id}")
        # Rasen can lose the metadata of a call, so only another run id is refused.
        owner = (call.get("metadata") or {}).get("dograh_run_id")
        if owner not in (None, str(workflow_run_id)):
            logger.warning(f"Rasen call {call_id} is not of run {workflow_run_id}")
            return
        done = bool(call["terminal"]) and all(
            call.get(state) in _SETTLED
            for state in ("summary_state", "transcript_state")
        )
        if not done and not last:
            await enqueue_rasen_results(workflow_run_id, attempt + 1)
            return
        features = (call.get("realtime") or {}).get("features") or {}
        result = {
            "rasen_call_id": call_id,
            "rasen_agent_id": call.get("agent_id"),
            "rasen_agent_version_id": call.get("published_version_id"),
            "rasen_end_reason": call.get("end_reason"),
            "rasen_transcript": call.get("transcript_state"),
            "rasen_summary_state": call.get("summary_state"),
            "rasen_recording": {True: "on", False: "off"}.get(
                features.get("recording"), "unknown"
            ),
        }
    except RasenAPIError as exc:
        logger.warning(
            f"Rasen results for run {workflow_run_id}, attempt {attempt}: {exc}"
        )
        # A rejected key does not recover by itself; other failures can.
        if not last and exc.status not in (401, 403, 404, 410):
            await enqueue_rasen_results(workflow_run_id, attempt + 1)
        return
    if call.get("summary_state") == "ready":
        try:
            summary = await api.request("GET", f"/calls/{call_id}/summary")
            result["rasen_summary"] = summary.get("summary")
        except RasenAPIError as exc:
            if not last and exc.status not in (401, 403, 404, 410):
                logger.warning(f"Rasen summary of run {workflow_run_id}: {exc}")
                await enqueue_rasen_results(workflow_run_id, attempt + 1)
                return
            # Keep what is known; the summary stays unread.
            result["rasen_summary_state"] = "unread"
    await db_client.update_workflow_run(workflow_run_id, annotations=result)
