"""Main QA analysis orchestrator — per-node and whole-call fallback."""

import asyncio
import json
from typing import Any

from loguru import logger
from pipecat.processors.aggregators.llm_context import LLMContext

from api.db.models import WorkflowRunModel
from api.errors.failure import (
    classify_exception,
    failure_metadata_for_processor,
    log_failure,
    mark_failure_reported,
)
from api.services.gen_ai import parse_llm_response
from api.services.workflow.dto import QANodeData
from api.services.workflow.qa.conversation import (
    build_conversation_structure,
    format_transcript,
    split_events_by_node,
)
from api.services.workflow.qa.llm_config import create_qa_llm_service
from api.services.workflow.qa.metrics import compute_call_metrics
from api.services.workflow.qa.node_summary import (
    CONVERSATION_SUMMARY_SYSTEM_PROMPT,
    ensure_node_summaries,
    get_node_summary_text,
)
from api.services.workflow.qa.tracing import (
    add_qa_span_to_trace,
    setup_langfuse_parent_context,
)
from api.utils.template_renderer import render_template

_QA_LLM_ATTEMPTS = 3


def _is_qa_tag(tag: Any) -> bool:
    """A tag is a string or an object whose "tag" is a string."""
    return isinstance(tag, str) or (
        isinstance(tag, dict) and isinstance(tag.get("tag"), str)
    )


def _qa_tags(value: Any) -> list:
    """Coerce the reply's "tags" field to the list of tags later steps iterate.

    The QA prompt is user-editable, so the model can return null, a single
    tag string or a single tag object instead of a list, or malformed items
    such as {"tag": ["X"]}. Iterating null crashes tag aggregation in
    run_integrations, iterating a string yields one tag per character, and
    a non-string "tag" cannot be added to the run's tag set.
    """
    if isinstance(value, list):
        return [tag for tag in value if _is_qa_tag(tag)]
    if _is_qa_tag(value):
        return [value]
    return []


async def _run_llm_inference(
    llm,
    messages: list[dict],
    system_prompt: str,
    *,
    workflow_run_id: int | None = None,
    failure_log_level: str = "ERROR",
) -> str | None:
    """Run a one-shot LLM inference using the pipecat service.

    Transient provider failures (capacity 503s, timeouts) are retried with
    backoff — QA runs post-call, so latency is cheap and a retry usually
    erases the failure entirely. The final failure is classified and reported
    here, once, so callers only note how they degraded.
    """
    context = LLMContext()
    context.set_messages(messages)
    for attempt in range(1, _QA_LLM_ATTEMPTS + 1):
        try:
            return await llm.run_inference(context, system_instruction=system_prompt)
        except Exception as exc:
            metadata = failure_metadata_for_processor(llm)
            failure = classify_exception(
                exc,
                source=metadata.source,
                provider=metadata.provider,
                error_owner=metadata.error_owner,
            )
            if failure.retryable and attempt < _QA_LLM_ATTEMPTS:
                await asyncio.sleep(2**attempt)
                continue
            log_failure(
                failure,
                level=failure_log_level,
                workflow_run_id=workflow_run_id,
                qa_attempts=attempt,
            )
            mark_failure_reported(exc)
            raise


async def _generate_conversation_summary(
    llm,
    model: str,
    transcript: str,
    parent_ctx,
    node_name: str,
) -> str:
    """Generate a summary of the conversation so far (before the current node).

    Traced to Langfuse as conversation-summary-before-{node_name}.
    """
    messages = [
        {"role": "user", "content": f"## Conversation\n{transcript}"},
    ]

    try:
        summary = parse_llm_response(
            # A missing summary only degrades QA context for later nodes, so
            # its failure is reported at WARNING rather than ERROR.
            await _run_llm_inference(
                llm,
                messages,
                CONVERSATION_SUMMARY_SYSTEM_PROMPT,
                failure_log_level="WARNING",
            ),
            expected="text",
        )

        span_name = f"conversation-summary-before-{node_name}"
        add_qa_span_to_trace(
            parent_ctx,
            model,
            messages,
            summary,
            span_name,
            CONVERSATION_SUMMARY_SYSTEM_PROMPT,
        )

        return summary
    except Exception as e:
        logger.warning(
            f"Failed to generate conversation summary before {node_name}: {e}"
        )
        return ""


async def run_per_node_qa_analysis(
    qa_data: QANodeData,
    workflow_run: WorkflowRunModel,
    workflow_run_id: int,
    workflow_definition: dict,
    definition_id: int | None,
) -> dict[str, Any]:
    """Run per-node QA analysis on a completed workflow run.

    Splits the call by node, generates per-node summaries and conversation
    context, then evaluates each node segment individually.

    Falls back to whole-call QA if events lack node_id.

    Returns:
        Dict with node_results, model
    """
    logs = workflow_run.logs or {}
    rtf_events = logs.get("realtime_feedback_events", [])
    if not rtf_events:
        logger.warning(f"No realtime_feedback_events for run {workflow_run_id}")
        return {"error": "no_transcript", "node_results": {}}

    # Try to split by node
    node_splits = split_events_by_node(rtf_events)
    if not node_splits:
        # Fall back to whole-call QA
        logger.info(
            f"Events lack node_id for run {workflow_run_id}, falling back to whole-call QA"
        )
        return await _run_whole_call_qa_analysis(qa_data, workflow_run, workflow_run_id)

    system_prompt = qa_data.qa_system_prompt or ""
    if not system_prompt:
        logger.warning("No system prompt defined for QA Node")
        return {"error": "no_system_prompt", "node_results": {}}

    resolved_llm = await create_qa_llm_service(qa_data, workflow_run)
    if resolved_llm is None:
        logger.warning(
            f"No LLM configuration available for QA analysis on run {workflow_run_id}"
        )
        return {"error": "no_api_key", "node_results": {}}
    llm, model = resolved_llm

    # Ensure node summaries
    node_summaries = await ensure_node_summaries(
        workflow_definition, definition_id, workflow_run, qa_data
    )

    # Set up Langfuse tracing
    parent_ctx = setup_langfuse_parent_context(workflow_run)

    node_results: dict[str, Any] = {}
    first_event_by_node: dict[str | None, int] = {}
    for event_index, event in enumerate(rtf_events):
        first_event_by_node.setdefault(event.get("node_id"), event_index)

    for node_id, node_name, node_events in node_splits:
        # Build this node's conversation and transcript
        node_conversation = build_conversation_structure(node_events)
        node_transcript = format_transcript(node_conversation)
        if not node_transcript:
            continue

        # Compute per-node metrics
        node_metrics = compute_call_metrics(node_events)

        # Get node summary
        node_summary = get_node_summary_text(node_summaries, node_id)

        # Use the original timeline, including earlier nodes that only called tools.
        previous_conversation_summary = ""
        first_event_index = first_event_by_node[node_id]
        if first_event_index > 0:
            prior_events = rtf_events[:first_event_index]
            prior_transcript = format_transcript(
                build_conversation_structure(prior_events)
            )
            if prior_transcript:
                previous_conversation_summary = await _generate_conversation_summary(
                    llm,
                    model,
                    prior_transcript,
                    parent_ctx,
                    node_name,
                )

        # Substitute placeholders in the user's system prompt
        template_context = {
            "node_summary": node_summary,
            "previous_conversation_summary": previous_conversation_summary,
            "transcript": node_transcript,
            "metrics": json.dumps(node_metrics, indent=2),
        }
        system_content = await asyncio.to_thread(
            render_template, system_prompt, template_context
        )

        messages = [
            {"role": "user", "content": f"## Transcript\n{node_transcript}"},
        ]

        # Call QA LLM
        try:
            raw_response = await _run_llm_inference(
                llm, messages, system_content, workflow_run_id=workflow_run_id
            )
        except Exception as e:
            logger.warning(
                f"QA analysis degraded for node '{node_name}' on run {workflow_run_id}: {e}"
            )
            node_results[node_id] = {
                "node_name": node_name,
                "error": str(e),
                "tags": [],
                "summary": "",
                "score": None,
            }
            continue

        # Trace
        span_name = f"qa-node-{node_name}"
        add_qa_span_to_trace(
            parent_ctx, model, messages, raw_response, span_name, system_content
        )

        # Parse response
        node_result: dict[str, Any] = {
            "node_name": node_name,
            "raw_response": raw_response,
        }
        try:
            parsed = parse_llm_response(raw_response, expected="json")
            # The model can return a list (e.g. when it emits a
            # top-level JSON array); coerce non-dict results so the .get()
            # lookups below don't raise AttributeError.
            if not isinstance(parsed, dict):
                logger.warning(
                    f"QA LLM returned non-object JSON for node '{node_name}' "
                    f"on run {workflow_run_id}; got {type(parsed).__name__}, "
                    "using empty QA result"
                )
                parsed = {}
            node_result["tags"] = _qa_tags(parsed.get("tags"))
            node_result["summary"] = parsed.get("summary", "")
            node_result["score"] = parsed.get("call_quality_score")
            node_result["overall_sentiment"] = parsed.get("overall_sentiment")
        except (json.JSONDecodeError, ValueError):
            node_result["tags"] = []
            node_result["summary"] = ""
            node_result["score"] = None

        node_results[node_id] = node_result

    return {
        "node_results": node_results,
        "model": model,
    }


async def _run_whole_call_qa_analysis(
    qa_data: QANodeData,
    workflow_run: WorkflowRunModel,
    workflow_run_id: int,
) -> dict[str, Any]:
    """Run whole-call QA analysis (fallback when events lack node_id).

    Returns results wrapped in the per-node format for consistency.
    """
    logs = workflow_run.logs or {}
    rtf_events = logs.get("realtime_feedback_events", [])
    if not rtf_events:
        logger.warning(f"No realtime_feedback_events for run {workflow_run_id}")
        return {"error": "no_transcript", "node_results": {}}

    conversation = build_conversation_structure(rtf_events)
    transcript = format_transcript(conversation)
    if not transcript:
        logger.warning(f"Empty transcript for run {workflow_run_id}")
        return {"error": "empty_transcript", "node_results": {}}

    # Compute call metrics
    usage_info = workflow_run.usage_info or {}
    call_duration = usage_info.get("call_duration_seconds")
    metrics = compute_call_metrics(rtf_events, call_duration)

    # Resolve LLM config
    system_prompt = qa_data.qa_system_prompt or ""
    if not system_prompt:
        logger.warning("No system prompt defined for QA Node")
        return {"error": "no_system_prompt", "node_results": {}}

    resolved_llm = await create_qa_llm_service(qa_data, workflow_run)
    if resolved_llm is None:
        logger.warning(
            f"No LLM configuration available for QA analysis on run {workflow_run_id}"
        )
        return {"error": "no_api_key", "node_results": {}}
    llm, model = resolved_llm

    # Build messages — substitute all placeholders with sensible defaults
    template_context = {
        "node_summary": "",
        "previous_conversation_summary": "",
        "transcript": transcript,
        "metrics": json.dumps(metrics, indent=2),
    }
    system_content = await asyncio.to_thread(
        render_template, system_prompt, template_context
    )
    messages = [
        {"role": "user", "content": f"## Transcript\n{transcript}"},
    ]

    try:
        raw_response = await _run_llm_inference(
            llm, messages, system_content, workflow_run_id=workflow_run_id
        )
    except Exception as e:
        logger.warning(f"QA analysis degraded for run {workflow_run_id}: {e}")
        return {"error": str(e), "node_results": {}}

    # Parse response
    node_result: dict[str, Any] = {
        "node_name": "whole_call",
        "raw_response": raw_response,
    }
    try:
        parsed = parse_llm_response(raw_response, expected="json")
        # The model can return a list (e.g. when it emits a
        # top-level JSON array); coerce non-dict results so the .get()
        # lookups below don't raise AttributeError.
        if not isinstance(parsed, dict):
            logger.warning(
                f"QA LLM returned non-object JSON for whole-call QA on run "
                f"{workflow_run_id}; got {type(parsed).__name__}, using empty "
                "QA result"
            )
            parsed = {}
        node_result["tags"] = _qa_tags(parsed.get("tags"))
        node_result["summary"] = parsed.get("summary", "")
        node_result["score"] = parsed.get("call_quality_score")
        node_result["overall_sentiment"] = parsed.get("overall_sentiment")
    except (json.JSONDecodeError, ValueError):
        node_result["tags"] = []
        node_result["summary"] = ""
        node_result["score"] = None

    # Langfuse tracing
    parent_ctx = setup_langfuse_parent_context(workflow_run)
    add_qa_span_to_trace(
        parent_ctx, model, messages, raw_response, "qa-analysis", system_content
    )

    return {
        "node_results": {"whole_call": node_result},
        "model": model,
    }
