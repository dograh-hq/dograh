import asyncio
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import openai
import pytest
from loguru import logger
from pipecat.processors.aggregators.llm_context import LLMSpecificMessage
from pipecat.utils.enums import EndTaskReason

from api.db.models import OrganizationModel, UserModel, organization_users_association
from api.errors.failure import ErrorOwner, ErrorSource, annotate_failure_metadata
from api.schemas.ai_model_configuration import EffectiveAIModelConfiguration
from api.services.pipecat.pre_call_fetch import PreCallFetchResult
from api.services.workflow.disposition_extraction import DispositionExtractionService
from api.services.workflow.pipecat_engine import PipecatEngine
from api.services.workflow.run_creation import prepare_workflow_run_inputs
from api.services.workflow.text_chat_runner import (
    _deserialize_text_chat_checkpoint_messages,
    _serialize_text_chat_checkpoint_messages,
    freeze_text_chat_final_extraction,
)
from api.services.workflow.text_chat_session_service import (
    TextChatSessionRevisionConflictError,
    append_text_chat_user_message,
    complete_text_chat_session,
)
from api.tasks.function_names import FunctionNames
from api.tasks.workflow_completion import process_workflow_completion
from api.tests.integrations._run_pipeline_helpers import USER_CONFIGURATION
from api.tests.support.model_catalog import seed_default_model_configuration
from pipecat.tests import MockLLMService


@pytest.mark.asyncio
async def test_text_chat_persists_prompt_cache_events_across_turns(
    db_session,
    async_session,
    test_client_factory,
):
    from pipecat.frames.frames import MetricsFrame

    from api.services.pipecat.gemini_prompt_cache import PromptCacheMetricsData

    class CacheReportingLLM(MockLLMService):
        def __init__(self, mode):
            super().__init__(
                mock_chunks=self.create_text_chunks("Hello."), chunk_delay=0
            )
            self.cache_mode = mode

        async def get_chat_completions(self, context):
            await self.push_frame(
                MetricsFrame(
                    data=[
                        PromptCacheMetricsData(
                            processor="test-llm",
                            model="test-model",
                            node_id="start",
                            cache_mode=self.cache_mode,
                        )
                    ]
                )
            )
            return await super().get_chat_completions(context)

    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition={
            "nodes": [
                {
                    "id": "start",
                    "type": "startCall",
                    "position": {"x": 0, "y": 0},
                    "data": {
                        "name": "Start",
                        "prompt": "Be helpful.",
                        "is_start": True,
                        "add_global_prompt": False,
                    },
                }
            ],
            "edges": [],
        },
        suffix="cache-events",
    )
    modes = ["inline_not_ready", "explicit", "inline_fallback"]
    async with test_client_factory(user) as client:
        with (
            patch(
                "api.services.workflow.text_chat_runner.create_llm_service",
                side_effect=[CacheReportingLLM(mode) for mode in modes],
            ),
            patch(
                "api.services.workflow.text_chat_runner.db_client.has_active_recordings",
                new=AsyncMock(return_value=False),
            ),
        ):
            response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions", json={}
            )
            assert response.status_code == 200
            session = response.json()
            for text in ("Hello", "And now?"):
                response = await client.post(
                    f"/api/v1/workflow/{workflow.id}/text-chat/sessions/{session['workflow_run_id']}/messages",
                    json={"text": text, "expected_revision": session["revision"]},
                )
                assert response.status_code == 200
                session = response.json()
    run = await db_session.get_workflow_run(
        session["workflow_run_id"], organization_id=user.selected_organization_id
    )
    assert [event["cache_mode"] for event in run.usage_info["prompt_cache"]] == modes
    assert [
        turn["usage"]["prompt_cache"][0]["cache_mode"]
        for turn in session["session_data"]["turns"]
    ] == modes


def _log_texts(logs: dict | None, event_type: str) -> list[str]:
    events = (logs or {}).get("realtime_feedback_events") or []
    return [
        event.get("payload", {}).get("text", "")
        for event in events
        if event.get("type") == event_type
    ]


def test_text_chat_checkpoint_messages_round_trip_google_thought_signature():
    signature = bytes.fromhex("12340a32010c39d6c7f38fd8b8eb6ab0")
    messages = [
        {"role": "assistant", "content": "Hello."},
        {
            "role": "user",
            "content": "Hi",
        },
        LLMSpecificMessage(
            llm="google",
            message={
                "type": "thought_signature",
                "signature": signature,
                "bookmark": {"text": "Hello."},
            },
        ),
    ]

    encoded = _serialize_text_chat_checkpoint_messages(messages)

    json.dumps(encoded)
    assert encoded[-1] == {
        "__specific__": True,
        "llm": "google",
        "is_metadata": False,
        "message": {
            "type": "thought_signature",
            "signature": {
                "__type__": "bytes",
                "__data__": "EjQKMgEMOdbH84/YuOtqsA==",
            },
            "bookmark": {"text": "Hello."},
        },
    }

    restored = _deserialize_text_chat_checkpoint_messages(encoded)

    assert restored[:2] == messages[:2]
    assert isinstance(restored[-1], LLMSpecificMessage)
    assert restored[-1].llm == "google"
    assert restored[-1].message["signature"] == signature
    assert restored[-1].message["bookmark"] == {"text": "Hello."}


async def _create_user_and_workflow(
    db_session,
    async_session,
    *,
    workflow_definition: dict,
    suffix: str,
    workflow_configurations: dict | None = None,
):
    org = OrganizationModel(provider_id=f"textchat-org-{suffix}")
    async_session.add(org)
    await async_session.flush()

    user = UserModel(
        provider_id=f"textchat-user-{suffix}",
        selected_organization_id=org.id,
    )
    async_session.add(user)
    await async_session.flush()
    await async_session.execute(
        organization_users_association.insert().values(
            user_id=user.id,
            organization_id=org.id,
        )
    )

    user_configuration = EffectiveAIModelConfiguration.model_validate(
        USER_CONFIGURATION
    )
    await seed_default_model_configuration(db_session, org.id, user_configuration)

    workflow = await db_session.create_workflow(
        name=f"Text Chat Workflow {suffix}",
        workflow_definition=workflow_definition,
        user_id=user.id,
        organization_id=org.id,
    )
    if workflow_configurations is not None:
        # Text chats pin the draft, so the configurations go there.
        await db_session.save_workflow_draft(
            workflow.id,
            workflow_definition=workflow_definition,
            workflow_configurations=workflow_configurations,
        )

    return user, workflow


_CALL_DISPOSITIONS = {
    "call_dispositions": [
        {"code": "issue_resolved", "description": "The customer's issue was solved."},
        {"code": "not_interested", "description": "The customer declined."},
    ]
}


class _CompletionWorkerLLM:
    """Answers the completion worker's variable and disposition requests."""

    def __init__(self, variables: dict, disposition: str):
        self._variables = variables
        self._disposition = disposition
        self.requests: list[str] = []
        self.prompts: list[str] = []

    async def run_inference(self, context, system_instruction=None, **_kwargs):
        self.prompts.append(
            "\n".join(str(message.get("content")) for message in context.get_messages())
        )
        if "call_disposition" in (system_instruction or ""):
            self.requests.append("disposition")
            return json.dumps({"call_disposition": self._disposition})
        self.requests.append("variables")
        return json.dumps(self._variables)

    async def cleanup(self):
        pass


async def _run_completion_worker(run_id: int, llm: _CompletionWorkerLLM) -> None:
    """Run the completion job up to integrations, which are stubbed out."""
    with (
        patch(
            "api.services.workflow.final_extraction.create_llm_service",
            return_value=llm,
        ),
        patch(
            "api.tasks.workflow_completion.run_integrations_post_workflow_run",
            AsyncMock(),
        ),
        patch(
            "api.tasks.workflow_completion."
            "report_completed_workflow_run_platform_usage",
            AsyncMock(),
        ),
        patch(
            "api.tasks.workflow_completion.sync_external_pbx_call_record",
            AsyncMock(),
        ),
    ):
        await process_workflow_completion(None, run_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint_suffix", ["", "/stream"])
async def test_text_chat_session_creation_requires_selected_organization(
    endpoint_suffix,
):
    from httpx import ASGITransport, AsyncClient

    from api.app import app
    from api.services.auth.depends import get_user

    user = UserModel(provider_id="textchat-user-no-selected-org")

    async def mock_get_user():
        return user

    original_override = app.dependency_overrides.get(get_user)
    app.dependency_overrides[get_user] = mock_get_user

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                f"/api/v1/workflow/123/text-chat/sessions{endpoint_suffix}", json={}
            )
    finally:
        if original_override:
            app.dependency_overrides[get_user] = original_override
        else:
            app.dependency_overrides.pop(get_user, None)

    assert response.status_code == 400
    assert response.json() == {"detail": "No organization selected"}


@pytest.mark.asyncio
async def test_user_can_end_text_chat_session(
    db_session,
    async_session,
    test_client_factory,
):
    workflow_definition = {
        "nodes": [
            {
                "id": "start",
                "type": "startCall",
                "position": {"x": 0, "y": 0},
                "data": {
                    "name": "Start",
                    "prompt": "You are a helpful assistant.",
                    "is_start": True,
                },
            }
        ],
        "edges": [],
    }
    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=workflow_definition,
        suffix="user-end",
    )
    workflow_run = await db_session.create_workflow_run(
        name="User-ended text chat",
        workflow_id=workflow.id,
        mode="textchat",
        user_id=user.id,
        organization_id=user.selected_organization_id,
    )
    text_session = await db_session.ensure_workflow_run_text_session(
        workflow_run.id,
        session_data={
            "version": 1,
            "status": "idle",
            "cursor_turn_id": None,
            "turns": [],
            "discarded_future": [],
            "simulator": {"enabled": False, "config": {}},
        },
        checkpoint={},
    )
    enqueue = AsyncMock()

    async with test_client_factory(user) as client:
        with patch("api.tasks.arq.enqueue_job", enqueue):
            response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions/"
                f"{workflow_run.id}/end",
                json={"expected_revision": text_session.revision},
            )

    assert response.status_code == 200
    payload = response.json()
    assert payload["is_completed"] is True
    assert payload["state"] == "completed"
    assert payload["session_data"]["status"] == "completed"
    assert payload["gathered_context"]["call_disposition"] == "user_hangup"
    enqueue.assert_awaited_once_with(
        FunctionNames.PROCESS_WORKFLOW_COMPLETION,
        workflow_run.id,
        _job_id=f"workflow-completion-{workflow_run.id}",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint_suffix", ["", "/stream"])
async def test_text_chat_session_creation_executes_initial_assistant_turn(
    db_session,
    async_session,
    test_client_factory,
    endpoint_suffix,
):
    workflow_definition = {
        "nodes": [
            {
                "id": "start",
                "type": "startCall",
                "position": {"x": 0, "y": 0},
                "data": {
                    "name": "Start",
                    "prompt": "You are a helpful assistant.",
                    "is_start": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            },
            {
                "id": "end",
                "type": "endCall",
                "position": {"x": 0, "y": 200},
                "data": {
                    "name": "End",
                    "prompt": "Wrap up the conversation.",
                    "is_end": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            },
        ],
        "edges": [
            {
                "id": "start-end",
                "source": "start",
                "target": "end",
                "data": {"label": "End Call", "condition": "When the task is done."},
            }
        ],
    }

    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=workflow_definition,
        suffix="bootstrap",
    )
    draft = await db_session.save_workflow_draft(
        workflow_id=workflow.id,
        workflow_definition=workflow_definition,
        template_context_variables={
            "name": "draft",
            "draft_only": "kept",
            "workflow_run_id": "stale-run-id",
        },
    )

    llm = MockLLMService(
        mock_steps=[
            MockLLMService.create_text_chunks("Hello from the workflow tester.")
        ],
        chunk_delay=0.001,
    )

    async with test_client_factory(user) as client:
        with (
            patch(
                "api.services.workflow.text_chat_runner.create_llm_service",
                return_value=llm,
            ) as create_llm,
            patch(
                "api.services.workflow.text_chat_runner.db_client.has_active_recordings",
                new=AsyncMock(return_value=False),
            ),
        ):
            create_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions{endpoint_suffix}",
                json={"initial_context": {"name": "explicit"}},
            )
            assert create_response.status_code == 200
            # Chat replies are read, so the guard must keep their markup.
            assert create_llm.call_args.kwargs["spoken_output"] is False
            if endpoint_suffix:
                updates = [
                    json.loads(line[6:])
                    for line in create_response.text.splitlines()
                    if line.startswith("data: ")
                ]
                assert updates[0]["type"] == "session"
                assert updates[-1]["type"] == "complete"
                assert any(
                    item.get("event", {}).get("type") == "bot_speech"
                    for item in updates
                )
                created = updates[-1]["session"]
            else:
                created = create_response.json()
            run_response = await client.get(
                f"/api/v1/workflow/{workflow.id}/runs/{created['workflow_run_id']}"
            )
            assert run_response.status_code == 200
            run_payload = run_response.json()

    turns = created["session_data"]["turns"]
    assert created["revision"] == 2
    assert created["session_data"]["status"] == "idle"
    assert len(turns) == 1
    assert turns[0]["status"] == "completed"
    assert turns[0]["user_message"] is None
    assert turns[0]["assistant_message"]["text"] == "Hello from the workflow tester."
    assert turns[0]["checkpoint_after_turn"]["current_node_id"] == "start"
    assert created["checkpoint"]["current_node_id"] == "start"
    assert created["state"] == "running"
    assert "Start" in (created["gathered_context"] or {}).get("nodes_visited", [])
    workflow_run = await db_session.get_workflow_run_by_id(created["workflow_run_id"])
    assert workflow_run is not None
    assert workflow_run.definition_id == draft.id
    assert workflow_run.initial_context == {
        "name": "explicit",
        "draft_only": "kept",
        "workflow_run_id": workflow_run.id,
        "runtime_configuration": {
            "llm_provider": "openai",
            "llm_model": "gpt-4.1",
            "llm_fallback": {"version": 1, "rules": []},
        },
    }
    assert "call_duration_seconds" in workflow_run.usage_info
    assert _log_texts(run_payload["logs"], "rtf-bot-text") == [
        "Hello from the workflow tester."
    ]


@pytest.mark.asyncio
async def test_text_chat_pre_call_fetch_hydrates_initial_context_once(
    db_session,
    async_session,
    test_client_factory,
):
    workflow_definition = {
        "nodes": [
            {
                "id": "start",
                "type": "startCall",
                "position": {"x": 0, "y": 0},
                "data": {
                    "name": "Start",
                    "prompt": "Help {{customer_name}} on the {{account_tier}} plan.",
                    "is_start": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                    "greeting_type": "text",
                    "greeting": "Welcome {{customer_name}} ({{account_tier}}).",
                    "pre_call_fetch_mode": "always",
                    "pre_call_fetch_url": "https://example.com/customer",
                    "pre_call_fetch_credential_uuid": "credential-uuid",
                },
            },
            {
                "id": "end",
                "type": "endCall",
                "position": {"x": 0, "y": 200},
                "data": {
                    "name": "End",
                    "prompt": "Wrap up the conversation.",
                    "is_end": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            },
        ],
        "edges": [
            {
                "id": "start-end",
                "source": "start",
                "target": "end",
                "data": {"label": "End Call", "condition": "When the task is done."},
            }
        ],
    }

    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=workflow_definition,
        suffix="pre-call-fetch",
    )
    pre_call_fetch = AsyncMock(
        return_value=PreCallFetchResult(
            initial_context={
                "workflow_run_id": "fetched-run-id",
                "customer_name": "Fetched",
                "account_tier": "gold",
                "runtime_configuration": {
                    "llm_provider": "fetched-provider",
                    "llm_model": "fetched-model",
                },
                "mps_correlation_id": "fetched-correlation-id",
            },
            outcome="completed",
        )
    )
    llm_responses = [
        MockLLMService(mock_steps=[], chunk_delay=0.001),
        MockLLMService(
            mock_steps=[MockLLMService.create_text_chunks("How can I help?")],
            chunk_delay=0.001,
        ),
    ]

    async with test_client_factory(user) as client:
        with (
            patch(
                "api.services.workflow.text_chat_runner.create_llm_service",
                side_effect=llm_responses,
            ),
            patch(
                "api.services.workflow.text_chat_runner.execute_pre_call_fetch_result",
                new=pre_call_fetch,
            ),
            patch(
                "api.services.managed_model_services.ensure_mps_correlation_id",
                new=AsyncMock(return_value="run-correlation-id"),
            ),
            patch(
                "api.services.workflow.text_chat_runner.db_client.has_active_recordings",
                new=AsyncMock(return_value=False),
            ),
        ):
            create_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions",
                json={
                    "initial_context": {
                        "workflow_run_id": "external-run-id",
                        "customer_name": "Explicit",
                        "page_url": "https://dograh.com/pricing",
                    }
                },
            )
            assert create_response.status_code == 200
            created = create_response.json()

            message_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions/"
                f"{created['workflow_run_id']}/messages",
                json={
                    "text": "Hello",
                    "expected_revision": created["revision"],
                },
            )
            assert message_response.status_code == 200

    assert (
        created["session_data"]["turns"][0]["assistant_message"]["text"]
        == "Welcome Fetched (gold)."
    )
    assert (
        message_response.json()["session_data"]["turns"][1]["assistant_message"]["text"]
        == "How can I help?"
    )
    pre_call_fetch.assert_awaited_once()
    fetch_kwargs = pre_call_fetch.await_args.kwargs
    assert fetch_kwargs["url"] == "https://example.com/customer"
    assert fetch_kwargs["credential_uuid"] == "credential-uuid"
    assert fetch_kwargs["workflow_id"] == workflow.id
    assert fetch_kwargs["organization_id"] == user.selected_organization_id
    assert (
        fetch_kwargs["call_context_vars"]["workflow_run_id"]
        == created["workflow_run_id"]
    )
    assert fetch_kwargs["call_context_vars"]["customer_name"] == "Explicit"
    assert fetch_kwargs["call_context_vars"]["page_url"] == "https://dograh.com/pricing"
    # The models are only final after the fetch, so they are not in the request.
    assert "runtime_configuration" not in fetch_kwargs["call_context_vars"]
    assert (
        fetch_kwargs["call_context_vars"]["mps_correlation_id"] == "run-correlation-id"
    )

    workflow_run = await db_session.get_workflow_run_by_id(created["workflow_run_id"])
    assert workflow_run is not None
    assert workflow_run.initial_context == {
        "workflow_run_id": workflow_run.id,
        "customer_name": "Fetched",
        "account_tier": "gold",
        "page_url": "https://dograh.com/pricing",
        "runtime_configuration": {
            "llm_provider": "openai",
            "llm_model": "gpt-4.1",
            "llm_fallback": {"version": 1, "rules": []},
        },
        "mps_correlation_id": "run-correlation-id",
    }


@pytest.mark.asyncio
async def test_text_chat_message_executes_assistant_turn(
    db_session,
    async_session,
    test_client_factory,
):
    workflow_definition = {
        "nodes": [
            {
                "id": "start",
                "type": "startCall",
                "position": {"x": 0, "y": 0},
                "data": {
                    "name": "Start",
                    "prompt": "You are a helpful assistant.",
                    "is_start": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                    "greeting_type": "text",
                    "greeting": "Welcome to the workflow tester.",
                },
            },
            {
                "id": "end",
                "type": "endCall",
                "position": {"x": 0, "y": 200},
                "data": {
                    "name": "End",
                    "prompt": "Wrap up the conversation.",
                    "is_end": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            },
        ],
        "edges": [
            {
                "id": "start-end",
                "source": "start",
                "target": "end",
                "data": {"label": "End Call", "condition": "When the task is done."},
            }
        ],
    }

    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=workflow_definition,
        suffix="basic",
    )

    llm_responses = [
        MockLLMService(mock_steps=[], chunk_delay=0.001),
        MockLLMService(
            mock_steps=[
                MockLLMService.create_text_chunks("Hello from the workflow tester.")
            ],
            chunk_delay=0.001,
        ),
    ]

    async with test_client_factory(user) as client:
        with (
            patch(
                "api.services.workflow.text_chat_runner.create_llm_service",
                side_effect=llm_responses,
            ),
            patch(
                "api.services.workflow.text_chat_runner.db_client.has_active_recordings",
                new=AsyncMock(return_value=False),
            ),
        ):
            create_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions",
                json={},
            )
            assert create_response.status_code == 200
            created = create_response.json()

            message_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions/{created['workflow_run_id']}/messages",
                json={
                    "text": "Hi there",
                    "expected_revision": created["revision"],
                },
            )
            assert message_response.status_code == 200
            run_response = await client.get(
                f"/api/v1/workflow/{workflow.id}/runs/{created['workflow_run_id']}"
            )
            assert run_response.status_code == 200
            run_payload = run_response.json()

    payload = message_response.json()
    turns = payload["session_data"]["turns"]
    assert payload["revision"] == 4
    assert payload["session_data"]["status"] == "idle"
    assert len(turns) == 2
    assert turns[0]["user_message"] is None
    assert turns[0]["assistant_message"]["text"] == "Welcome to the workflow tester."
    assert turns[1]["status"] == "completed"
    assert turns[1]["user_message"]["text"] == "Hi there"
    assert turns[1]["assistant_message"]["text"] == "Hello from the workflow tester."
    assert turns[1]["checkpoint_after_turn"]["current_node_id"] == "start"
    assert payload["checkpoint"]["current_node_id"] == "start"
    assert payload["state"] == "running"
    assert "Start" in (payload["gathered_context"] or {}).get("nodes_visited", [])
    workflow_run = await db_session.get_workflow_run_by_id(created["workflow_run_id"])
    assert workflow_run is not None
    assert "call_duration_seconds" in workflow_run.usage_info
    assert _log_texts(run_payload["logs"], "rtf-user-transcription") == ["Hi there"]
    assert _log_texts(run_payload["logs"], "rtf-bot-text") == [
        "Welcome to the workflow tester.",
        "Hello from the workflow tester.",
    ]


@pytest.mark.asyncio
async def test_text_chat_executes_deferred_tool_calls_after_text_response(
    db_session,
    async_session,
    test_client_factory,
):
    workflow_definition = {
        "nodes": [
            {
                "id": "start",
                "type": "startCall",
                "position": {"x": 0, "y": 0},
                "data": {
                    "name": "Start",
                    "prompt": "You are at the start node.",
                    "is_start": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                    "greeting_type": "text",
                    "greeting": "Welcome to the workflow tester.",
                    "extraction_enabled": True,
                    "extraction_prompt": "Extract the customer's details.",
                    "extraction_variables": [
                        {
                            "name": "customer_age",
                            "type": "string",
                            "prompt": "The customer's age.",
                        }
                    ],
                },
            },
            {
                "id": "agent1",
                "type": "agentNode",
                "position": {"x": 0, "y": 200},
                "data": {
                    "name": "Agent One",
                    "prompt": "You are in agent one.",
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            },
        ],
        "edges": [
            {
                "id": "start-agent1",
                "source": "start",
                "target": "agent1",
                "data": {
                    "label": "Go To Agent One",
                    "condition": "Move to agent one.",
                },
            }
        ],
    }

    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=workflow_definition,
        suffix="mixed-tool-turn",
    )

    llm_responses = [
        MockLLMService(mock_steps=[], chunk_delay=0.001),
        MockLLMService(
            mock_steps=[
                MockLLMService.create_mixed_chunks(
                    "Let me transfer you.",
                    "go_to_agent_one",
                    {},
                    tool_call_id="call_agent_one",
                ),
                MockLLMService.create_text_chunks("Agent one here."),
            ],
            chunk_delay=0.001,
        ),
    ]
    extraction_completed = asyncio.Event()

    async def slow_extraction(*_args, **_kwargs):
        # Longer than the text runner's idle-settle window. Background extraction
        # would be omitted from the checkpoint before this returns.
        await asyncio.sleep(0.35)
        extraction_completed.set()
        return {"customer_age": "45"}

    async with test_client_factory(user) as client:
        with (
            patch(
                "api.services.workflow.text_chat_runner.create_llm_service",
                side_effect=llm_responses,
            ),
            patch(
                "api.services.workflow.text_chat_runner.db_client.has_active_recordings",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "api.services.workflow.pipecat_engine_variable_extractor."
                "VariableExtractionManager._perform_extraction",
                new=slow_extraction,
            ),
        ):
            create_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions",
                json={},
            )
            assert create_response.status_code == 200
            session = create_response.json()

            message_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions/{session['workflow_run_id']}/messages",
                json={
                    "text": "Please transfer me",
                    "expected_revision": session["revision"],
                },
            )
            assert message_response.status_code == 200
            run_response = await client.get(
                f"/api/v1/workflow/{workflow.id}/runs/{session['workflow_run_id']}"
            )
            assert run_response.status_code == 200

    payload = message_response.json()
    run_payload = run_response.json()
    assistant_text = payload["session_data"]["turns"][1]["assistant_message"]["text"]

    assert "Let me transfer you." in assistant_text
    assert "Agent one here." in assistant_text
    assert extraction_completed.is_set()
    assert payload["checkpoint"]["current_node_id"] == "agent1"
    assert payload["checkpoint"]["gathered_context"]["customer_age"] == "45"
    assert payload["checkpoint"]["gathered_context"]["extracted_variables"] == {
        "customer_age": "45"
    }
    assert payload["gathered_context"]["extracted_variables"] == {"customer_age": "45"}
    assert run_payload["gathered_context"]["extracted_variables"] == {
        "customer_age": "45"
    }
    assert any(
        event["type"] == "tool_call_started"
        and event["payload"]["function_name"] == "go_to_agent_one"
        for event in payload["session_data"]["turns"][1]["events"]
    )
    node_transition_names = [
        event["payload"]["node_name"]
        for event in run_payload["logs"]["realtime_feedback_events"]
        if event["type"] == "rtf-node-transition"
    ]
    assert node_transition_names == ["Start", "Agent One"]
    function_call_event_names = [
        event["type"]
        for event in run_payload["logs"]["realtime_feedback_events"]
        if event["type"] in {"rtf-function-call-start", "rtf-function-call-end"}
    ]
    assert function_call_event_names == [
        "rtf-function-call-start",
        "rtf-function-call-end",
    ]


@pytest.mark.asyncio
async def test_text_chat_end_transition_persists_synchronous_variable_extraction(
    db_session,
    async_session,
    test_client_factory,
):
    workflow_definition = {
        "nodes": [
            {
                "id": "start",
                "type": "startCall",
                "position": {"x": 0, "y": 0},
                "data": {
                    "name": "Start",
                    "prompt": "Help the customer.",
                    "is_start": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                    "greeting_type": "text",
                    "greeting": "Welcome to the workflow tester.",
                    "extraction_enabled": True,
                    "extraction_prompt": "Extract the customer's details.",
                    "extraction_variables": [
                        {
                            "name": "customer_age",
                            "type": "string",
                            "prompt": "The customer's age.",
                        }
                    ],
                },
            },
            {
                "id": "end",
                "type": "endCall",
                "position": {"x": 0, "y": 200},
                "data": {
                    "name": "End",
                    "prompt": "Thank the customer and end the conversation.",
                    "is_end": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            },
        ],
        "edges": [
            {
                "id": "start-end",
                "source": "start",
                "target": "end",
                "data": {
                    "label": "End The Call",
                    "condition": "When the customer asks to end the conversation.",
                },
            }
        ],
    }
    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=workflow_definition,
        suffix="end-with-extraction",
    )

    llm_responses = [
        MockLLMService(mock_steps=[], chunk_delay=0.001),
        MockLLMService(
            mock_steps=[
                MockLLMService.create_function_call_chunks(
                    "end_the_call",
                    {},
                    tool_call_id="call_end",
                ),
                MockLLMService.create_text_chunks("Thank you for chatting!"),
            ],
            chunk_delay=0.001,
        ),
    ]
    extraction_completed = asyncio.Event()

    async def slow_extraction(*_args, **_kwargs):
        await asyncio.sleep(0.35)
        extraction_completed.set()
        return {"customer_age": "45"}

    enqueue = AsyncMock()
    upload_artifacts = AsyncMock()

    async with test_client_factory(user) as client:
        with (
            patch(
                "api.services.workflow.text_chat_runner.create_llm_service",
                side_effect=llm_responses,
            ),
            patch(
                "api.services.workflow.text_chat_runner.db_client.has_active_recordings",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "api.services.workflow.pipecat_engine_variable_extractor."
                "VariableExtractionManager._perform_extraction",
                new=slow_extraction,
            ),
            patch("api.tasks.arq.enqueue_job", enqueue),
            patch(
                "api.services.workflow.text_chat_session_service."
                "upload_workflow_run_artifacts",
                upload_artifacts,
            ),
        ):
            create_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions",
                json={},
            )
            assert create_response.status_code == 200
            session = create_response.json()

            message_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions/"
                f"{session['workflow_run_id']}/messages",
                json={
                    "text": "I am 45. End the call.",
                    "expected_revision": session["revision"],
                },
            )
            assert message_response.status_code == 200
            run_response = await client.get(
                f"/api/v1/workflow/{workflow.id}/runs/{session['workflow_run_id']}"
            )
            assert run_response.status_code == 200

    payload = message_response.json()
    run_payload = run_response.json()
    final_turn = payload["session_data"]["turns"][-1]

    assert extraction_completed.is_set()
    assert payload["is_completed"] is True
    assert payload["state"] == "completed"
    assert payload["session_data"]["status"] == "completed"
    assert final_turn["assistant_message"]["text"] == "Thank you for chatting!"
    assert any(event["type"] == "session_end" for event in final_turn["events"])
    assert payload["checkpoint"]["gathered_context"]["extracted_variables"] == {
        "customer_age": "45"
    }
    assert run_payload["gathered_context"]["extracted_variables"] == {
        "customer_age": "45"
    }
    assert (
        run_payload["gathered_context"]["call_disposition"]
        == EndTaskReason.END_CALL.value
    )
    enqueue.assert_awaited_once_with(
        FunctionNames.PROCESS_WORKFLOW_COMPLETION,
        session["workflow_run_id"],
        _job_id=f"workflow-completion-{session['workflow_run_id']}",
    )
    upload_artifacts.assert_awaited_once()


def _end_node_workflow_definition() -> dict:
    return {
        "nodes": [
            {
                "id": "start",
                "type": "startCall",
                "position": {"x": 0, "y": 0},
                "data": {
                    "name": "Start",
                    "prompt": "Help the customer.",
                    "is_start": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                    "greeting_type": "text",
                    "greeting": "Welcome to the workflow tester.",
                },
            },
            {
                "id": "end",
                "type": "endCall",
                "position": {"x": 0, "y": 200},
                "data": {
                    "name": "End",
                    "prompt": "Thank the customer and end the conversation.",
                    "is_end": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            },
        ],
        "edges": [
            {
                "id": "start-end",
                "source": "start",
                "target": "end",
                "data": {
                    "label": "End The Call",
                    "condition": "When the customer asks to end the conversation.",
                },
            }
        ],
    }


def _ending_turn_llm() -> MockLLMService:
    """A reply that moves the chat to its end node and says goodbye."""
    return MockLLMService(
        mock_steps=[
            MockLLMService.create_function_call_chunks(
                "end_the_call", {}, tool_call_id="call_end"
            ),
            MockLLMService.create_text_chunks("Glad that's sorted. Bye!"),
        ],
        chunk_delay=0.001,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("slow_disposal", [False, True])
async def test_text_chat_end_node_defers_disposition_to_completion_worker(
    db_session,
    async_session,
    test_client_factory,
    slow_disposal,
):
    """A chat ending at an end node classifies its outcome after the turn.

    The turn tears its pipeline -- and the conversation's LLM client -- down as
    soon as the closing reply settles, so the disposition cannot be requested
    from inside it. The turn freezes the request instead, and the completion
    worker runs it with a client of its own before integrations read the run.

    With ``slow_disposal`` a tool call is still finishing when the reply
    settles, so the turn must wait for disposal or it persists no handoff.
    """
    real_finish_tool_calls = PipecatEngine.finish_tool_calls
    disposal_slowed = asyncio.Event()

    async def finish_tool_calls(engine):
        if slow_disposal and engine.is_call_disposed():
            await asyncio.sleep(0.5)
            disposal_slowed.set()
        await real_finish_tool_calls(engine)

    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=_end_node_workflow_definition(),
        suffix=f"end-node-disposition-{slow_disposal}",
        workflow_configurations=_CALL_DISPOSITIONS,
    )

    llm_responses = [
        MockLLMService(mock_steps=[], chunk_delay=0.001),
        _ending_turn_llm(),
    ]
    in_turn_disposition = AsyncMock(return_value=None)

    async with test_client_factory(user) as client:
        with (
            patch(
                "api.services.workflow.text_chat_runner.create_llm_service",
                side_effect=llm_responses,
            ),
            patch(
                "api.services.workflow.text_chat_runner.db_client.has_active_recordings",
                new=AsyncMock(return_value=False),
            ),
            patch.object(DispositionExtractionService, "extract", in_turn_disposition),
            patch.object(PipecatEngine, "finish_tool_calls", finish_tool_calls),
            patch("api.tasks.arq.enqueue_job", AsyncMock()),
            patch(
                "api.services.workflow.text_chat_session_service."
                "upload_workflow_run_artifacts",
                AsyncMock(),
            ),
        ):
            create_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions", json={}
            )
            assert create_response.status_code == 200
            session = create_response.json()
            message_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions/"
                f"{session['workflow_run_id']}/messages",
                json={
                    "text": "That fixed it, thanks. End the chat.",
                    "expected_revision": session["revision"],
                },
            )
            assert message_response.status_code == 200
    assert message_response.json()["is_completed"] is True
    in_turn_disposition.assert_not_awaited()
    # The slow case really did finish disposal after the reply settled.
    assert disposal_slowed.is_set() is slow_disposal

    run_id = session["workflow_run_id"]
    run = await db_session.get_workflow_run_by_id(run_id)
    assert run.gathered_context["call_disposition"] == EndTaskReason.END_CALL.value
    completion = run.extra["workflow_completion"]
    assert completion["status"] == "pending"
    assert completion["final_extraction"]["status"] == "pending"
    frozen = run.logs["final_extraction"]
    assert [option["code"] for option in frozen["disposition"]["options"]] == [
        "issue_resolved",
        "not_interested",
    ]
    assert frozen["disposition"]["fallback"] == EndTaskReason.END_CALL.value
    assert frozen["requests"] == []
    assert {
        "role": "user",
        "content": "That fixed it, thanks. End the chat.",
    } in run.logs["conversation"]

    llm = _CompletionWorkerLLM(variables={}, disposition="issue_resolved")
    await _run_completion_worker(run_id, llm)

    assert llm.requests == ["disposition"]
    run = await db_session.get_workflow_run_by_id(run_id)
    assert run.gathered_context["call_disposition"] == "issue_resolved"
    assert run.gathered_context["mapped_call_disposition"] == "issue_resolved"
    assert "issue_resolved" in run.gathered_context["call_tags"]
    assert run.extra["workflow_completion"]["status"] == "done"
    assert run.extra["workflow_completion"]["final_extraction"]["status"] == "done"


@pytest.mark.asyncio
async def test_text_chat_disposal_past_the_turn_budget_keeps_the_chat_open(
    db_session,
    async_session,
    test_client_factory,
):
    """A turn whose disposal outlives its budget fails instead of completing.

    Completing it would persist the chat without a call status, a disposition
    or a final extraction for the worker. Failed instead, the chat stays open
    and ending it freezes everything as any user-ended chat does -- including
    the failed turn's message, which never reached the checkpoint.
    """
    release_disposal = asyncio.Event()
    real_finish_tool_calls = PipecatEngine.finish_tool_calls
    stuck_engines = []

    async def finish_tool_calls(engine):
        if engine.is_call_disposed():
            stuck_engines.append(engine)
            await release_disposal.wait()
        await real_finish_tool_calls(engine)

    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=_end_node_workflow_definition(),
        suffix="disposal-timeout",
        workflow_configurations=_CALL_DISPOSITIONS,
    )
    llm_responses = [
        MockLLMService(mock_steps=[], chunk_delay=0.001),
        MockLLMService(
            mock_steps=[MockLLMService.create_text_chunks("Try restarting it.")],
            chunk_delay=0.001,
        ),
        _ending_turn_llm(),
    ]

    try:
        async with test_client_factory(user) as client:
            with (
                patch(
                    "api.services.workflow.text_chat_runner.create_llm_service",
                    side_effect=llm_responses,
                ),
                patch(
                    "api.services.workflow.text_chat_runner.db_client.has_active_recordings",
                    new=AsyncMock(return_value=False),
                ),
                patch(
                    "api.services.workflow.text_chat_runner.TEXT_CHAT_TURN_TIMEOUT_SECONDS",
                    0.5,
                ),
                patch.object(PipecatEngine, "finish_tool_calls", finish_tool_calls),
                patch("api.tasks.arq.enqueue_job", AsyncMock()),
                patch(
                    "api.services.workflow.text_chat_session_service."
                    "upload_workflow_run_artifacts",
                    AsyncMock(),
                ),
            ):
                response = await client.post(
                    f"/api/v1/workflow/{workflow.id}/text-chat/sessions", json={}
                )
                assert response.status_code == 200
                session = response.json()
                run_id = session["workflow_run_id"]
                base = f"/api/v1/workflow/{workflow.id}/text-chat/sessions/{run_id}"
                response = await client.post(
                    f"{base}/messages",
                    json={
                        "text": "My router keeps dropping.",
                        "expected_revision": session["revision"],
                    },
                )
                assert response.status_code == 200
                session = response.json()

                # The ending turn's disposal is stuck past the turn's budget.
                response = await client.post(
                    f"{base}/messages",
                    json={
                        "text": "That fixed it, thanks. End the chat.",
                        "expected_revision": session["revision"],
                    },
                )
                assert response.status_code == 500
                assert stuck_engines

                run = await db_session.get_workflow_run_by_id(run_id)
                assert run.is_completed is False
                failed = await db_session.get_workflow_run_text_session(
                    run_id, organization_id=user.selected_organization_id
                )
                assert failed.session_data["turns"][-1]["status"] == "failed"

                response = await client.post(
                    f"{base}/end", json={"expected_revision": failed.revision}
                )
                assert response.status_code == 200
    finally:
        release_disposal.set()
        for engine in stuck_engines:
            await asyncio.wait_for(engine.wait_for_call_shutdown(), timeout=5)

    run = await db_session.get_workflow_run_by_id(run_id)
    assert run.is_completed is True
    assert run.gathered_context["call_disposition"] == "user_hangup"
    assert run.extra["workflow_completion"]["final_extraction"]["status"] == "pending"
    assert run.logs["final_extraction"]["disposition"]["fallback"] == "user_hangup"
    assert {"role": "user", "content": "My router keeps dropping."} in run.logs[
        "conversation"
    ]
    assert run.logs["conversation"][-1] == {
        "role": "user",
        "content": "That fixed it, thanks. End the chat.",
    }

    llm = _CompletionWorkerLLM(variables={}, disposition="issue_resolved")
    await _run_completion_worker(run_id, llm)

    assert llm.requests == ["disposition"]
    assert "That fixed it, thanks. End the chat." in llm.prompts[0]
    run = await db_session.get_workflow_run_by_id(run_id)
    assert run.gathered_context["call_disposition"] == "issue_resolved"


@pytest.mark.asyncio
async def test_text_chat_user_end_persists_variable_extraction_without_transition(
    db_session,
    async_session,
    test_client_factory,
):
    """A chat the user walks away from still extracts its node and outcome.

    Text chats tear the pipeline down after every turn, so a user who simply
    closes the widget never reaches an end node and no engine disposes of the
    chat. ``/end`` freezes the current node's variables and the disposition
    instead, and the completion worker extracts them before webhooks render
    ``gathered_context``.
    """
    workflow_definition = {
        "nodes": [
            {
                "id": "start",
                "type": "startCall",
                "position": {"x": 0, "y": 0},
                "data": {
                    "name": "Start",
                    "prompt": "Help the customer.",
                    "is_start": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                    "greeting_type": "text",
                    "greeting": "Welcome to the workflow tester.",
                    "extraction_enabled": True,
                    "extraction_prompt": "Extract the customer's details.",
                    "extraction_variables": [
                        {
                            "name": "ticket_number",
                            "type": "string",
                            "prompt": "The ticket number created for the customer.",
                        }
                    ],
                },
            },
            {
                "id": "end",
                "type": "endCall",
                "position": {"x": 0, "y": 200},
                "data": {
                    "name": "End",
                    "prompt": "Thank the customer and end the conversation.",
                    "is_end": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            },
        ],
        "edges": [
            {
                "id": "start-end",
                "source": "start",
                "target": "end",
                "data": {
                    "label": "End The Call",
                    "condition": "When the customer asks to end the conversation.",
                },
            }
        ],
    }
    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=workflow_definition,
        suffix="user-end-extraction",
        workflow_configurations=_CALL_DISPOSITIONS,
    )

    # The assistant answers and stays put -- no transition, so nothing on the
    # turn path extracts anything.
    llm_responses = [
        MockLLMService(mock_steps=[], chunk_delay=0.001),
        MockLLMService(
            mock_steps=[MockLLMService.create_text_chunks("Your ticket is 1054202.")],
            chunk_delay=0.001,
        ),
        MockLLMService(mock_steps=[], chunk_delay=0.001),
    ]

    extraction_calls = []

    async def fake_extraction(_self, variables, *_args, **_kwargs):
        extraction_calls.append([variable.name for variable in variables])
        return {"ticket_number": "1054202"}

    enqueue = AsyncMock()
    upload_artifacts = AsyncMock()

    async with test_client_factory(user) as client:
        with (
            patch(
                "api.services.workflow.text_chat_runner.create_llm_service",
                side_effect=llm_responses,
            ),
            patch(
                "api.services.workflow.text_chat_runner.db_client.has_active_recordings",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "api.services.workflow.pipecat_engine_variable_extractor."
                "VariableExtractionManager._perform_extraction",
                new=fake_extraction,
            ),
            patch("api.tasks.arq.enqueue_job", enqueue),
            patch(
                "api.services.workflow.text_chat_session_service."
                "upload_workflow_run_artifacts",
                upload_artifacts,
            ),
        ):
            create_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions",
                json={},
            )
            assert create_response.status_code == 200
            session = create_response.json()

            message_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions/"
                f"{session['workflow_run_id']}/messages",
                json={
                    "text": "Please raise a ticket for my missing shipment.",
                    "expected_revision": session["revision"],
                },
            )
            assert message_response.status_code == 200
            message_payload = message_response.json()

            # Nothing extracted yet: the chat never left the Start node.
            assert message_payload["checkpoint"]["current_node_id"] == "start"
            assert "extracted_variables" not in (
                message_payload["gathered_context"] or {}
            )
            assert extraction_calls == []

            # The user closes the widget.
            end_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions/"
                f"{session['workflow_run_id']}/end",
                json={"expected_revision": message_payload["revision"]},
            )
            assert end_response.status_code == 200

    payload = end_response.json()
    run_id = session["workflow_run_id"]

    # `/end` only froze the work; nothing was extracted in the request.
    assert extraction_calls == []
    assert payload["is_completed"] is True
    assert payload["gathered_context"]["call_disposition"] == "user_hangup"
    workflow_run = await db_session.get_workflow_run_by_id(run_id)
    frozen = workflow_run.logs["final_extraction"]
    assert [request["node_id"] for request in frozen["requests"]] == ["start"]
    assert frozen["disposition"]["fallback"] == "user_hangup"
    assert workflow_run.extra["workflow_completion"]["final_extraction"]["status"] == (
        "pending"
    )

    llm = _CompletionWorkerLLM(
        variables={"ticket_number": "1054202"}, disposition="issue_resolved"
    )
    await _run_completion_worker(run_id, llm)

    assert llm.requests == ["variables", "disposition"]
    workflow_run = await db_session.get_workflow_run_by_id(run_id)
    assert workflow_run.gathered_context["extracted_variables"] == {
        "ticket_number": "1054202"
    }
    assert workflow_run.gathered_context["ticket_number"] == "1054202"
    assert workflow_run.gathered_context["call_disposition"] == "issue_resolved"
    assert workflow_run.gathered_context["call_status"] == "user_hangup"


@pytest.mark.asyncio
async def test_text_chat_end_extracts_from_a_turn_left_pending(
    db_session,
    async_session,
    test_client_factory,
):
    """A message left pending by a dead worker still reaches extraction.

    `append_text_chat_user_message` writes the user's text into session_data and
    only folds it into the checkpoint once the turn executes. If the process
    dies in between, the inactivity sweeper (or an `/end` with no
    expected_revision) completes the session off a checkpoint that predates that
    message -- while the transcript, built from session_data, contains it. The
    two must not disagree about what was said.
    """
    workflow_definition = {
        "nodes": [
            {
                "id": "start",
                "type": "startCall",
                "position": {"x": 0, "y": 0},
                "data": {
                    "name": "Start",
                    "prompt": "Help the customer.",
                    "is_start": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                    "greeting_type": "text",
                    "greeting": "Welcome to the workflow tester.",
                    "extraction_enabled": True,
                    "extraction_prompt": "Extract the customer's details.",
                    "extraction_variables": [
                        {
                            "name": "ticket_number",
                            "type": "string",
                            "prompt": "The ticket number mentioned by the customer.",
                        }
                    ],
                },
            },
            {
                "id": "end",
                "type": "endCall",
                "position": {"x": 0, "y": 200},
                "data": {
                    "name": "End",
                    "prompt": "Thank the customer and end the conversation.",
                    "is_end": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            },
        ],
        "edges": [
            {
                "id": "start-end",
                "source": "start",
                "target": "end",
                "data": {
                    "label": "End The Call",
                    "condition": "When the customer asks to end the conversation.",
                },
            }
        ],
    }
    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=workflow_definition,
        suffix="pending-turn-extraction",
    )

    llm_responses = [
        MockLLMService(mock_steps=[], chunk_delay=0.001),
    ]

    enqueue = AsyncMock()
    upload_artifacts = AsyncMock()

    async with test_client_factory(user) as client:
        with (
            patch(
                "api.services.workflow.text_chat_runner.create_llm_service",
                side_effect=llm_responses,
            ),
            patch(
                "api.services.workflow.text_chat_runner.db_client.has_active_recordings",
                new=AsyncMock(return_value=False),
            ),
            patch("api.tasks.arq.enqueue_job", enqueue),
            patch(
                "api.services.workflow.text_chat_session_service."
                "upload_workflow_run_artifacts",
                upload_artifacts,
            ),
        ):
            create_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions",
                json={},
            )
            assert create_response.status_code == 200
            session = create_response.json()
            run_id = session["workflow_run_id"]

            # The worker appended the pending turn and then died: session_data
            # carries the user's message, the checkpoint does not.
            text_session = await db_session.get_workflow_run_text_session(
                run_id, organization_id=user.selected_organization_id
            )
            await append_text_chat_user_message(
                run_id=run_id,
                text_session=text_session,
                user_text="My ticket is 1054202, please chase it.",
                expected_revision=text_session.revision,
            )
            stranded = await db_session.get_workflow_run_text_session(
                run_id, organization_id=user.selected_organization_id
            )
            assert stranded.session_data["turns"][-1]["status"] == "pending"
            assert not any(
                message.get("role") == "user"
                for message in stranded.checkpoint["messages"]
            )

            end_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions/{run_id}/end",
                json={"expected_revision": stranded.revision},
            )
            assert end_response.status_code == 200

    assert end_response.json()["is_completed"] is True

    # The conversation frozen for the completion worker ends with the message.
    workflow_run = await db_session.get_workflow_run_by_id(run_id)
    assert workflow_run.logs["conversation"][-1] == {
        "role": "user",
        "content": "My ticket is 1054202, please chase it.",
    }
    assert [
        request["node_id"]
        for request in workflow_run.logs["final_extraction"]["requests"]
    ] == ["start"]
    # The transcript already carried this message; extraction now agrees.
    assert _log_texts(workflow_run.logs, "rtf-user-transcription") == [
        "My ticket is 1054202, please chase it."
    ]

    llm = _CompletionWorkerLLM(variables={"ticket_number": "1054202"}, disposition="")
    await _run_completion_worker(run_id, llm)

    assert llm.requests == ["variables"]
    assert "My ticket is 1054202, please chase it." in llm.prompts[0]
    workflow_run = await db_session.get_workflow_run_by_id(run_id)
    assert workflow_run.gathered_context["extracted_variables"] == {
        "ticket_number": "1054202"
    }


@pytest.mark.asyncio
async def test_text_chat_end_completes_when_the_checkpoint_cannot_be_parsed(
    db_session,
    async_session,
    test_client_factory,
):
    """A corrupt or legacy checkpoint must not keep the chat from completing.

    Freezing the final extraction is best effort and runs before the completion
    write, so anything escaping it would leave the run incomplete: no
    transcript, no completion job and no webhook at all -- strictly worse than
    the blank fields extraction exists to prevent.
    `_deserialize_text_chat_checkpoint_messages` rejects unexpected shapes by
    design, so the parsing has to be inside the handler.
    """
    workflow_definition = {
        "nodes": [
            {
                "id": "start",
                "type": "startCall",
                "position": {"x": 0, "y": 0},
                "data": {
                    "name": "Start",
                    "prompt": "Help the customer.",
                    "is_start": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                    "greeting_type": "text",
                    "greeting": "Welcome to the workflow tester.",
                    "extraction_enabled": True,
                    "extraction_prompt": "Extract the customer's details.",
                    "extraction_variables": [
                        {
                            "name": "ticket_number",
                            "type": "string",
                            "prompt": "The ticket number.",
                        }
                    ],
                },
            },
        ],
        "edges": [],
    }
    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=workflow_definition,
        suffix="corrupt-checkpoint",
    )
    workflow_run = await db_session.create_workflow_run(
        name="Corrupt checkpoint chat",
        workflow_id=workflow.id,
        mode="textchat",
        user_id=user.id,
        organization_id=user.selected_organization_id,
    )
    await db_session.ensure_workflow_run_text_session(
        workflow_run.id,
        session_data={
            "version": 1,
            "status": "idle",
            "cursor_turn_id": None,
            "turns": [],
            "discarded_future": [],
            "simulator": {"enabled": False, "config": {}},
        },
        # A shape no current writer produces: `messages` is not iterable, so
        # normalization raises before any extraction work begins.
        checkpoint={"current_node_id": "start", "messages": 5},
    )
    enqueue = AsyncMock()

    # Driven at the service layer rather than through `/end`: the route's
    # response builder normalizes the checkpoint a second time and raises on
    # this shape too, which is a separate pre-existing weakness. What matters
    # here is that completion itself is reached and persisted.
    loaded_session = await db_session.get_workflow_run_text_session(
        workflow_run.id, organization_id=user.selected_organization_id
    )
    with patch("api.tasks.arq.enqueue_job", enqueue):
        await complete_text_chat_session(
            run_id=workflow_run.id,
            text_session=loaded_session,
            expected_revision=loaded_session.revision,
        )

    completed_run = await db_session.get_workflow_run_by_id(workflow_run.id)
    assert completed_run.is_completed is True
    assert completed_run.state == "completed"
    assert completed_run.gathered_context["call_disposition"] == "user_hangup"
    assert "extracted_variables" not in completed_run.gathered_context
    assert "final_extraction" not in completed_run.logs
    assert "final_extraction" not in completed_run.extra["workflow_completion"]
    # The completion job still runs, so webhooks and billing are not stranded.
    enqueue.assert_awaited_once_with(
        FunctionNames.PROCESS_WORKFLOW_COMPLETION,
        workflow_run.id,
        _job_id=f"workflow-completion-{workflow_run.id}",
    )


def _extraction_workflow_definition() -> dict:
    return {
        "nodes": [
            {
                "id": "start",
                "type": "startCall",
                "position": {"x": 0, "y": 0},
                "data": {
                    "name": "Start",
                    "prompt": "Help the customer.",
                    "is_start": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                    "greeting_type": "text",
                    "greeting": "Welcome to the workflow tester.",
                    "extraction_enabled": True,
                    "extraction_prompt": "Extract the customer's details.",
                    "extraction_variables": [
                        {
                            "name": "ticket_number",
                            "type": "string",
                            "prompt": "The ticket number.",
                        }
                    ],
                },
            },
        ],
        "edges": [],
    }


def _detached_session_snapshot(text_session):
    """A session snapshot that a concurrent write cannot mutate.

    `db_session` hands every caller the same identity-mapped instance, so a
    concurrent append would edit the very object completion is holding and the
    staleness this exercises would never occur. In production each request owns
    its session, so completion really does work from a frozen read.
    """
    return SimpleNamespace(
        revision=text_session.revision,
        checkpoint=copy.deepcopy(text_session.checkpoint),
        session_data=copy.deepcopy(text_session.session_data),
        created_at=text_session.created_at,
        updated_at=text_session.updated_at,
        # The run row is untouched by a session-only write, so it can be shared.
        workflow_run=text_session.workflow_run,
    )


async def _session_with_one_user_turn(db_session, user, workflow, *, user_text: str):
    """A run whose checkpoint already holds a completed user turn."""
    # Re-fetch so the definition relationships are eager-loaded, as the route does.
    loaded_workflow = await db_session.get_workflow(
        workflow.id, organization_id=user.selected_organization_id
    )
    run_inputs = await prepare_workflow_run_inputs(
        db_session,
        loaded_workflow,
        initial_context={},
        use_draft=True,
        include_template_context=True,
    )
    workflow_run = await db_session.create_workflow_run(
        name="Concurrent completion chat",
        workflow_id=workflow.id,
        mode="textchat",
        user_id=user.id,
        organization_id=user.selected_organization_id,
        initial_context=run_inputs.initial_context,
        definition_id=run_inputs.definition_id,
        use_draft=run_inputs.use_draft,
    )
    await db_session.ensure_workflow_run_text_session(
        workflow_run.id,
        session_data={
            "version": 1,
            "status": "idle",
            "cursor_turn_id": None,
            "turns": [
                {
                    "id": "turn-1",
                    "status": "completed",
                    "created_at": "2026-09-16T06:00:00+00:00",
                    "user_message": {
                        "text": user_text,
                        "created_at": "2026-09-16T06:00:00+00:00",
                    },
                    "assistant_message": None,
                    "events": [],
                }
            ],
            "discarded_future": [],
            "simulator": {"enabled": False, "config": {}},
        },
        checkpoint={
            "version": 1,
            "anchor_turn_id": "turn-1",
            "current_node_id": "start",
            "messages": [{"role": "user", "content": user_text}],
            "gathered_context": {},
            "tool_state": {},
        },
    )
    return workflow_run


@pytest.mark.asyncio
async def test_text_chat_end_without_pinned_revision_keeps_a_concurrent_turn(
    db_session,
    async_session,
    test_client_factory,
):
    """An unpinned end must not overwrite state committed while it freezes.

    `expected_revision` defaults to None on both end-request schemas, so the
    write used to run unguarded. Freezing the final extraction reads the
    database between reading the session and writing it back, which is long
    enough for a message or rewind to commit -- and that turn would be
    silently erased.
    """
    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=_extraction_workflow_definition(),
        suffix="concurrent-unpinned",
    )
    workflow_run = await _session_with_one_user_turn(
        db_session, user, workflow, user_text="My ticket is 1054202."
    )

    freeze_started = asyncio.Event()
    release_freeze = asyncio.Event()

    async def blocking_mapping(_organization_id):
        freeze_started.set()
        await release_freeze.wait()
        return {}

    loaded = await db_session.get_workflow_run_text_session(
        workflow_run.id, organization_id=user.selected_organization_id
    )

    with (
        patch(
            "api.services.workflow.text_chat_runner.get_disposition_mapping",
            new=blocking_mapping,
        ),
        patch("api.tasks.arq.enqueue_job", AsyncMock()),
        patch(
            "api.services.workflow.text_chat_session_service."
            "upload_workflow_run_artifacts",
            AsyncMock(),
        ),
    ):
        completion = asyncio.create_task(
            complete_text_chat_session(
                run_id=workflow_run.id,
                text_session=_detached_session_snapshot(loaded),
                expected_revision=None,
            )
        )
        await asyncio.wait_for(freeze_started.wait(), timeout=5)

        # A message lands while completion is still freezing its extraction.
        concurrent = await db_session.get_workflow_run_text_session(
            workflow_run.id, organization_id=user.selected_organization_id
        )
        await append_text_chat_user_message(
            run_id=workflow_run.id,
            text_session=concurrent,
            user_text="One more thing.",
            expected_revision=concurrent.revision,
        )

        release_freeze.set()
        result = await asyncio.wait_for(completion, timeout=10)

    # The concurrent turn survived; completion rebuilt itself around it.
    turn_texts = [
        (turn.get("user_message") or {}).get("text")
        for turn in result.session_data["turns"]
    ]
    assert turn_texts == ["My ticket is 1054202.", "One more thing."]
    assert result.session_data["status"] == "completed"

    completed_run = await db_session.get_workflow_run_by_id(workflow_run.id)
    assert completed_run.is_completed is True
    # The extraction was frozen again from the state that won.
    assert completed_run.logs["conversation"][-1] == {
        "role": "user",
        "content": "One more thing.",
    }


@pytest.mark.asyncio
async def test_text_chat_end_with_pinned_revision_reports_a_concurrent_turn(
    db_session,
    async_session,
    test_client_factory,
):
    """A pinned end that loses the race still reports the conflict."""
    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=_extraction_workflow_definition(),
        suffix="concurrent-pinned",
    )
    workflow_run = await _session_with_one_user_turn(
        db_session, user, workflow, user_text="My ticket is 1054202."
    )

    freeze_started = asyncio.Event()
    release_freeze = asyncio.Event()

    async def blocking_mapping(_organization_id):
        freeze_started.set()
        await release_freeze.wait()
        return {}

    loaded = await db_session.get_workflow_run_text_session(
        workflow_run.id, organization_id=user.selected_organization_id
    )
    pinned_revision = loaded.revision

    with (
        patch(
            "api.services.workflow.text_chat_runner.get_disposition_mapping",
            new=blocking_mapping,
        ),
        patch("api.tasks.arq.enqueue_job", AsyncMock()),
    ):
        completion = asyncio.create_task(
            complete_text_chat_session(
                run_id=workflow_run.id,
                text_session=_detached_session_snapshot(loaded),
                expected_revision=pinned_revision,
            )
        )
        await asyncio.wait_for(freeze_started.wait(), timeout=5)

        concurrent = await db_session.get_workflow_run_text_session(
            workflow_run.id, organization_id=user.selected_organization_id
        )
        await append_text_chat_user_message(
            run_id=workflow_run.id,
            text_session=concurrent,
            user_text="One more thing.",
            expected_revision=concurrent.revision,
        )

        release_freeze.set()
        with pytest.raises(TextChatSessionRevisionConflictError):
            await asyncio.wait_for(completion, timeout=10)

    # Nothing was committed: the chat is still live and the turn intact.
    still_running = await db_session.get_workflow_run_by_id(workflow_run.id)
    assert still_running.is_completed is False
    reloaded = await db_session.get_workflow_run_text_session(
        workflow_run.id, organization_id=user.selected_organization_id
    )
    assert reloaded.session_data["turns"][-1]["user_message"]["text"] == (
        "One more thing."
    )


@pytest.mark.asyncio
async def test_final_extraction_refuses_a_run_from_another_organization(
    db_session,
    async_session,
    test_client_factory,
):
    """The helper validates the run it loads against the caller's organization.

    `get_workflow_run_with_context` is the unscoped system-caller read, and the
    workflow_id check proves nothing about ownership because it comes from the
    same row. api/AGENTS.md requires every org-scoped read to be filtered or
    validated by organization_id.
    """
    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=_extraction_workflow_definition(),
        suffix="org-scope-owner",
    )
    # A real second organization, configured exactly like the first. A bogus id
    # would be refused anyway for want of a model configuration, which would
    # let this pass without the ownership check ever running.
    other_user, _other_workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=_extraction_workflow_definition(),
        suffix="org-scope-intruder",
    )
    workflow_run = await _session_with_one_user_turn(
        db_session, user, workflow, user_text="My ticket is 1054202."
    )
    text_session = await db_session.get_workflow_run_text_session(
        workflow_run.id, organization_id=user.selected_organization_id
    )

    # The run's real organization: the extraction is frozen.
    allowed = await freeze_text_chat_final_extraction(
        workflow_run_id=workflow_run.id,
        workflow_id=workflow.id,
        organization_id=user.selected_organization_id,
        checkpoint=text_session.checkpoint,
        completion_reason="user_hangup",
        session_data=text_session.session_data,
    )

    # Another real organization reaching the same run: refused, even though
    # its own configuration would work.
    refused = await freeze_text_chat_final_extraction(
        workflow_run_id=workflow_run.id,
        workflow_id=workflow.id,
        organization_id=other_user.selected_organization_id,
        checkpoint=text_session.checkpoint,
        completion_reason="user_hangup",
        session_data=text_session.session_data,
    )

    assert allowed is not None
    assert [
        request["node_id"] for request in allowed.logs["final_extraction"]["requests"]
    ] == ["start"]
    assert allowed.metadata["status"] == "pending"
    assert refused is None


@pytest.mark.asyncio
@pytest.mark.parametrize("rewound_turn_status", ["completed", "failed"])
async def test_final_extraction_ignores_turns_rewound_away_from(
    db_session,
    async_session,
    test_client_factory,
    rewound_turn_status,
):
    """A chat ended after a rewind extracts only the conversation it shows.

    A rewind moves the cursor back without touching the stored checkpoint, so
    the checkpoint -- and the session's last turn -- still carry what the user
    rewound away from until the next message replaces it.
    """
    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=_extraction_workflow_definition(),
        suffix=f"rewound-{rewound_turn_status}",
    )
    workflow_run = await _session_with_one_user_turn(
        db_session, user, workflow, user_text="My ticket is 1054202."
    )
    kept = {"role": "user", "content": "My ticket is 1054202."}
    rewound = {"role": "user", "content": "Actually, it is 999."}
    kept_checkpoint = {
        "version": 1,
        "anchor_turn_id": "turn-1",
        "current_node_id": "start",
        "messages": [kept],
        "gathered_context": {},
        "tool_state": {},
    }
    rewound_turn = {
        "id": "turn-2",
        "status": rewound_turn_status,
        "user_message": {"text": rewound["content"]},
        "events": [],
    }
    stored_checkpoint = kept_checkpoint
    if rewound_turn_status == "completed":
        stored_checkpoint = {**kept_checkpoint, "messages": [kept, rewound]}
        rewound_turn["checkpoint_after_turn"] = stored_checkpoint
    session_data = {
        "status": "rewound",
        "cursor_turn_id": "turn-1",
        "turns": [
            {
                "id": "turn-1",
                "status": "completed",
                "user_message": {"text": kept["content"]},
                "events": [],
                "checkpoint_after_turn": kept_checkpoint,
            },
            rewound_turn,
        ],
    }

    frozen = await freeze_text_chat_final_extraction(
        workflow_run_id=workflow_run.id,
        workflow_id=workflow.id,
        organization_id=user.selected_organization_id,
        checkpoint=stored_checkpoint,
        completion_reason="user_hangup",
        session_data=session_data,
    )

    assert frozen is not None
    assert frozen.logs["conversation"] == [kept]


@pytest.mark.asyncio
async def test_text_chat_chains_multiple_follow_up_completions_in_one_turn(
    db_session,
    async_session,
    test_client_factory,
):
    workflow_definition = {
        "nodes": [
            {
                "id": "start",
                "type": "startCall",
                "position": {"x": 0, "y": 0},
                "data": {
                    "name": "Start",
                    "prompt": "You are at the start node.",
                    "is_start": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                    "greeting_type": "text",
                    "greeting": "Welcome to the workflow tester.",
                },
            },
            {
                "id": "agent1",
                "type": "agentNode",
                "position": {"x": 0, "y": 200},
                "data": {
                    "name": "Agent One",
                    "prompt": "You are in agent one.",
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            },
            {
                "id": "agent2",
                "type": "agentNode",
                "position": {"x": 0, "y": 400},
                "data": {
                    "name": "Agent Two",
                    "prompt": "You are in agent two.",
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            },
        ],
        "edges": [
            {
                "id": "start-agent1",
                "source": "start",
                "target": "agent1",
                "data": {
                    "label": "Go To Agent One",
                    "condition": "Move to agent one.",
                },
            },
            {
                "id": "agent1-agent2",
                "source": "agent1",
                "target": "agent2",
                "data": {
                    "label": "Go To Agent Two",
                    "condition": "Move to agent two.",
                },
            },
        ],
    }

    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=workflow_definition,
        suffix="multi-hop-turn",
    )

    llm_responses = [
        MockLLMService(mock_steps=[], chunk_delay=0.001),
        MockLLMService(
            mock_steps=[
                MockLLMService.create_mixed_chunks(
                    "Moving to agent one.",
                    "go_to_agent_one",
                    {},
                    tool_call_id="call_agent_one",
                ),
                MockLLMService.create_mixed_chunks(
                    "Moving to agent two.",
                    "go_to_agent_two",
                    {},
                    tool_call_id="call_agent_two",
                ),
                MockLLMService.create_text_chunks("Agent two here."),
            ],
            chunk_delay=0.001,
        ),
    ]

    async with test_client_factory(user) as client:
        with (
            patch(
                "api.services.workflow.text_chat_runner.create_llm_service",
                side_effect=llm_responses,
            ),
            patch(
                "api.services.workflow.text_chat_runner.db_client.has_active_recordings",
                new=AsyncMock(return_value=False),
            ),
        ):
            create_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions",
                json={},
            )
            assert create_response.status_code == 200
            session = create_response.json()

            message_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions/{session['workflow_run_id']}/messages",
                json={
                    "text": "Please route me through the flow",
                    "expected_revision": session["revision"],
                },
            )
            assert message_response.status_code == 200

    payload = message_response.json()
    assistant_text = payload["session_data"]["turns"][1]["assistant_message"]["text"]

    assert "Moving to agent one." in assistant_text
    assert "Moving to agent two." in assistant_text
    assert "Agent two here." in assistant_text
    assert payload["checkpoint"]["current_node_id"] == "agent2"
    assert (
        sum(
            1
            for event in payload["session_data"]["turns"][1]["events"]
            if event["type"] == "tool_call_started"
        )
        == 2
    )


@pytest.mark.asyncio
async def test_text_chat_greeting_only_plays_on_fresh_node_entry(
    db_session,
    async_session,
    test_client_factory,
):
    workflow_definition = {
        "nodes": [
            {
                "id": "start",
                "type": "startCall",
                "position": {"x": 0, "y": 0},
                "data": {
                    "name": "Start",
                    "prompt": "You are a helpful assistant.",
                    "is_start": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                    "greeting_type": "text",
                    "greeting": "Welcome to the workflow tester.",
                },
            },
            {
                "id": "end",
                "type": "endCall",
                "position": {"x": 0, "y": 200},
                "data": {
                    "name": "End",
                    "prompt": "Wrap up the conversation.",
                    "is_end": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            },
        ],
        "edges": [
            {
                "id": "start-end",
                "source": "start",
                "target": "end",
                "data": {"label": "End Call", "condition": "When the task is done."},
            }
        ],
    }

    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=workflow_definition,
        suffix="greeting-once",
    )

    llm_responses = [
        MockLLMService(mock_steps=[], chunk_delay=0.001),
        MockLLMService(
            mock_steps=[MockLLMService.create_text_chunks("First answer.")],
            chunk_delay=0.001,
        ),
        MockLLMService(
            mock_steps=[MockLLMService.create_text_chunks("Second answer.")],
            chunk_delay=0.001,
        ),
    ]

    async with test_client_factory(user) as client:
        with (
            patch(
                "api.services.workflow.text_chat_runner.create_llm_service",
                side_effect=llm_responses,
            ),
            patch(
                "api.services.workflow.text_chat_runner.db_client.has_active_recordings",
                new=AsyncMock(return_value=False),
            ),
        ):
            create_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions",
                json={},
            )
            assert create_response.status_code == 200
            session = create_response.json()
            opening_text = session["session_data"]["turns"][0]["assistant_message"][
                "text"
            ]

            first_message = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions/{session['workflow_run_id']}/messages",
                json={
                    "text": "First turn",
                    "expected_revision": session["revision"],
                },
            )
            assert first_message.status_code == 200
            first_payload = first_message.json()

            second_message = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions/{session['workflow_run_id']}/messages",
                json={
                    "text": "Second turn",
                    "expected_revision": first_payload["revision"],
                },
            )
            assert second_message.status_code == 200

    first_text = first_payload["session_data"]["turns"][1]["assistant_message"]["text"]
    second_text = second_message.json()["session_data"]["turns"][2][
        "assistant_message"
    ]["text"]

    assert opening_text == "Welcome to the workflow tester."
    assert "Welcome to the workflow tester." not in first_text
    assert "First answer." in first_text
    assert "Welcome to the workflow tester." not in second_text
    assert "Second answer." in second_text


@pytest.mark.asyncio
async def test_text_chat_rewind_reuses_checkpoint_snapshot(
    db_session,
    async_session,
    test_client_factory,
):
    workflow_definition = {
        "nodes": [
            {
                "id": "start",
                "type": "startCall",
                "position": {"x": 0, "y": 0},
                "data": {
                    "name": "Start",
                    "prompt": "You are at the start node.",
                    "is_start": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                    "greeting_type": "text",
                    "greeting": "Welcome to the rewind test.",
                },
            },
            {
                "id": "agent1",
                "type": "agentNode",
                "position": {"x": 0, "y": 200},
                "data": {
                    "name": "Agent One",
                    "prompt": "You are in agent one.",
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            },
            {
                "id": "agent2",
                "type": "agentNode",
                "position": {"x": 0, "y": 400},
                "data": {
                    "name": "Agent Two",
                    "prompt": "You are in agent two.",
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            },
            {
                "id": "end",
                "type": "endCall",
                "position": {"x": 0, "y": 600},
                "data": {
                    "name": "End",
                    "prompt": "You are at the end node.",
                    "is_end": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            },
        ],
        "edges": [
            {
                "id": "start-agent1",
                "source": "start",
                "target": "agent1",
                "data": {
                    "label": "Go To Agent One",
                    "condition": "Move to agent one.",
                },
            },
            {
                "id": "agent1-agent2",
                "source": "agent1",
                "target": "agent2",
                "data": {
                    "label": "Go To Agent Two",
                    "condition": "Move to agent two.",
                },
            },
            {
                "id": "agent2-end",
                "source": "agent2",
                "target": "end",
                "data": {"label": "Finish", "condition": "End the flow."},
            },
        ],
    }

    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=workflow_definition,
        suffix="rewind",
    )

    llm_responses = [
        MockLLMService(mock_steps=[], chunk_delay=0.001),
        MockLLMService(
            mock_steps=[
                MockLLMService.create_function_call_chunks(
                    "go_to_agent_one",
                    {},
                    tool_call_id="call_agent_one",
                ),
                MockLLMService.create_text_chunks("Agent one here."),
            ],
            chunk_delay=0.001,
        ),
        MockLLMService(
            mock_steps=[
                MockLLMService.create_function_call_chunks(
                    "go_to_agent_two",
                    {},
                    tool_call_id="call_agent_two",
                ),
                MockLLMService.create_text_chunks("Agent two here."),
            ],
            chunk_delay=0.001,
        ),
        MockLLMService(
            mock_steps=[MockLLMService.create_text_chunks("Back in agent one.")],
            chunk_delay=0.001,
        ),
    ]

    async with test_client_factory(user) as client:
        with (
            patch(
                "api.services.workflow.text_chat_runner.create_llm_service",
                side_effect=llm_responses,
            ),
            patch(
                "api.services.workflow.text_chat_runner.db_client.has_active_recordings",
                new=AsyncMock(return_value=False),
            ),
        ):
            create_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions",
                json={},
            )
            assert create_response.status_code == 200
            session = create_response.json()

            first_message = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions/{session['workflow_run_id']}/messages",
                json={
                    "text": "First turn",
                    "expected_revision": session["revision"],
                },
            )
            assert first_message.status_code == 200
            first_payload = first_message.json()
            first_turn_id = first_payload["session_data"]["turns"][1]["id"]
            assert first_payload["checkpoint"]["current_node_id"] == "agent1"

            second_message = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions/{session['workflow_run_id']}/messages",
                json={
                    "text": "Second turn",
                    "expected_revision": first_payload["revision"],
                },
            )
            assert second_message.status_code == 200
            second_payload = second_message.json()
            assert second_payload["checkpoint"]["current_node_id"] == "agent2"

            rewind_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions/{session['workflow_run_id']}/rewind",
                json={
                    "cursor_turn_id": first_turn_id,
                    "expected_revision": second_payload["revision"],
                },
            )
            assert rewind_response.status_code == 200
            rewound = rewind_response.json()
            assert rewound["session_data"]["cursor_turn_id"] == first_turn_id
            rewound_run_response = await client.get(
                f"/api/v1/workflow/{workflow.id}/runs/{session['workflow_run_id']}"
            )
            assert rewound_run_response.status_code == 200
            rewound_run_payload = rewound_run_response.json()

            third_message = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions/{session['workflow_run_id']}/messages",
                json={
                    "text": "Third turn after rewind",
                    "expected_revision": rewound["revision"],
                },
            )
            assert third_message.status_code == 200
            final_run_response = await client.get(
                f"/api/v1/workflow/{workflow.id}/runs/{session['workflow_run_id']}"
            )
            assert final_run_response.status_code == 200
            final_run_payload = final_run_response.json()

    payload = third_message.json()
    assert payload["checkpoint"]["current_node_id"] == "agent1"
    assert payload["session_data"]["discarded_future"]
    assert len(payload["session_data"]["turns"]) == 3
    assert payload["session_data"]["turns"][1]["id"] == first_turn_id
    assert (
        payload["session_data"]["turns"][2]["assistant_message"]["text"]
        == "Back in agent one."
    )
    assert _log_texts(rewound_run_payload["logs"], "rtf-user-transcription") == [
        "First turn"
    ]
    assert "Second turn" not in _log_texts(
        rewound_run_payload["logs"], "rtf-user-transcription"
    )
    assert "Agent two here." not in _log_texts(
        rewound_run_payload["logs"], "rtf-bot-text"
    )
    assert _log_texts(final_run_payload["logs"], "rtf-user-transcription") == [
        "First turn",
        "Third turn after rewind",
    ]
    assert _log_texts(final_run_payload["logs"], "rtf-bot-text") == [
        "Welcome to the rewind test.",
        "Agent one here.",
        "Back in agent one.",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["", "/stream"])
async def test_text_chat_session_is_not_accessible_from_another_org(
    suffix,
    db_session,
    async_session,
    test_client_factory,
):
    workflow_definition = {
        "nodes": [
            {
                "id": "start",
                "type": "startCall",
                "position": {"x": 0, "y": 0},
                "data": {
                    "name": "Start",
                    "prompt": "You are a helpful assistant.",
                    "is_start": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            },
            {
                "id": "end",
                "type": "endCall",
                "position": {"x": 0, "y": 200},
                "data": {
                    "name": "End",
                    "prompt": "Wrap up the conversation.",
                    "is_end": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            },
        ],
        "edges": [
            {
                "id": "start-end",
                "source": "start",
                "target": "end",
                "data": {"label": "End Call", "condition": "When the task is done."},
            }
        ],
    }

    owner_user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=workflow_definition,
        suffix="owner",
    )
    other_user, _ = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=workflow_definition,
        suffix="other",
    )

    request_id = str(uuid4())
    recovery_path = (
        f"/api/v1/workflow/{workflow.id}/text-chat/sessions/recovery/{request_id}"
    )
    async with test_client_factory(owner_user) as owner_client:
        missing = await owner_client.get(recovery_path)
        assert missing.status_code == 200
        assert missing.json() is None
        llm = MockLLMService(
            mock_steps=[
                MockLLMService.create_text_chunks("Hello from the workflow tester.")
            ],
            chunk_delay=0.001,
        )
        with (
            patch(
                "api.services.workflow.text_chat_runner.create_llm_service",
                return_value=llm,
            ),
            patch(
                "api.services.workflow.text_chat_runner.db_client.has_active_recordings",
                new=AsyncMock(return_value=False),
            ),
        ):
            create_response = await owner_client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions{suffix}",
                json={"request_id": request_id},
            )
            assert create_response.status_code == 200
            if suffix:
                first = json.loads(
                    create_response.text.splitlines()[0].removeprefix("data: ")
                )
                assert first["type"] == "session"
                created = first["session"]
            else:
                created = create_response.json()
            assert created["annotations"]["text_chat_request_id"] == request_id
        recovered = await owner_client.get(recovery_path)
        assert recovered.status_code == 200
        assert recovered.json()["workflow_run_id"] == created["workflow_run_id"]

        wrong_workflow = await owner_client.get(
            f"/api/v1/workflow/{workflow.id + 1}/text-chat/sessions/recovery/{request_id}"
        )
        assert wrong_workflow.json() is None

    async with test_client_factory(other_user) as other_client:
        recovery_response = await other_client.get(recovery_path)
        assert recovery_response.status_code == 200
        assert recovery_response.json() is None
        get_response = await other_client.get(
            f"/api/v1/workflow/{workflow.id}/text-chat/sessions/{created['workflow_run_id']}"
        )
        assert get_response.status_code == 404

        end_response = await other_client.post(
            f"/api/v1/workflow/{workflow.id}/text-chat/sessions/"
            f"{created['workflow_run_id']}/end",
            json={"expected_revision": created["revision"]},
        )
        assert end_response.status_code == 404
        for path, body in [
            (f"/api/v1/workflow/{workflow.id}/text-chat/sessions/stream", {}),
            (
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions/{created['workflow_run_id']}/messages/stream",
                {"text": "Unauthorized"},
            ),
        ]:
            response = await other_client.post(path, json=body)
            assert response.status_code == 404

    assert (
        await db_session.get_workflow_run_text_session_by_request_id(
            workflow_id=workflow.id,
            request_id=str(uuid4()),
            organization_id=owner_user.selected_organization_id,
        )
        is None
    )


@pytest.mark.asyncio
async def test_text_chat_session_creation_requires_selected_org_scope(
    db_session,
    async_session,
    test_client_factory,
):
    workflow_definition = {
        "nodes": [
            {
                "id": "start",
                "type": "startCall",
                "position": {"x": 0, "y": 0},
                "data": {
                    "name": "Start",
                    "prompt": "You are a helpful assistant.",
                    "is_start": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            }
        ],
        "edges": [],
    }

    org_a = OrganizationModel(provider_id="textchat-scope-a")
    org_b = OrganizationModel(provider_id="textchat-scope-b")
    async_session.add_all([org_a, org_b])
    await async_session.flush()

    user = UserModel(
        provider_id="textchat-scope-user",
        selected_organization_id=org_a.id,
    )
    async_session.add(user)
    await async_session.flush()
    await async_session.execute(
        organization_users_association.insert().values(
            user_id=user.id,
            organization_id=org_a.id,
        )
    )

    user_configuration = EffectiveAIModelConfiguration.model_validate(
        USER_CONFIGURATION
    )
    await seed_default_model_configuration(db_session, org_a.id, user_configuration)

    workflow = await db_session.create_workflow(
        name="Cross-org workflow",
        workflow_definition=workflow_definition,
        user_id=user.id,
        organization_id=org_b.id,
    )

    llm = MockLLMService(
        mock_steps=[MockLLMService.create_text_chunks("Should never run.")],
        chunk_delay=0.001,
    )

    async with test_client_factory(user) as client:
        with (
            patch(
                "api.services.workflow.text_chat_runner.create_llm_service",
                return_value=llm,
            ),
            patch(
                "api.services.workflow.text_chat_runner.db_client.has_active_recordings",
                new=AsyncMock(return_value=False),
            ),
        ):
            create_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions",
                json={},
            )

    assert create_response.status_code == 404
    _, total_count = await db_session.get_workflow_runs_by_workflow_id(
        workflow.id,
        organization_id=org_b.id,
    )
    assert total_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("setup_error", [False, True])
async def test_text_chat_start_failure_closes_run_without_leaving_session(
    setup_error,
    db_session,
    async_session,
    test_client_factory,
):
    workflow_definition = {
        "nodes": [
            {
                "id": "start",
                "type": "startCall",
                "position": {"x": 0, "y": 0},
                "data": {
                    "name": "Start",
                    "prompt": "You are a helpful assistant.",
                    "is_start": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            }
        ],
        "edges": [],
    }

    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=workflow_definition,
        suffix="quota-create",
    )

    request_id = str(uuid4())

    async def deny(**kwargs):
        assert (
            await db_session.get_workflow_run_text_session_by_request_id(
                workflow_id=workflow.id,
                request_id=request_id,
                organization_id=workflow.organization_id,
            )
            is None
        )
        return SimpleNamespace(has_quota=False, error_message="Quota exceeded")

    authorize = AsyncMock(side_effect=deny)
    async with test_client_factory(user) as client:
        with patch(
            "api.routes.workflow_text_chat.authorize_workflow_run_start", authorize
        ):
            if setup_error:
                from api.services.workflow.text_chat_session_service import (
                    TextChatSessionRevisionConflictError,
                )

                with patch(
                    "api.routes.workflow_text_chat.initialize_text_chat_session",
                    side_effect=TextChatSessionRevisionConflictError(0, 1),
                ):
                    create_response = await client.post(
                        f"/api/v1/workflow/{workflow.id}/text-chat/sessions", json={}
                    )
                assert create_response.status_code == 409
                authorize.assert_not_awaited()
            else:
                create_response = await client.post(
                    f"/api/v1/workflow/{workflow.id}/text-chat/sessions",
                    json={
                        "request_id": request_id,
                        "annotations": {"text_chat_request_id": request_id},
                    },
                )
                assert create_response.status_code == 402
                assert create_response.json()["detail"] == "Quota exceeded"
                authorize.assert_awaited_once()
    runs, total_count = await db_session.get_workflow_runs_by_workflow_id(
        workflow.id,
        organization_id=workflow.organization_id,
    )
    assert total_count == 1
    assert runs[0].is_completed
    text_session = await db_session.get_workflow_run_text_session(
        runs[0].id,
        organization_id=workflow.organization_id,
    )
    assert text_session is None


@pytest.mark.asyncio
async def test_text_chat_append_rejects_quota_without_mutating_session(
    db_session,
    async_session,
    test_client_factory,
):
    workflow_definition = {
        "nodes": [
            {
                "id": "start",
                "type": "startCall",
                "position": {"x": 0, "y": 0},
                "data": {
                    "name": "Start",
                    "prompt": "You are a helpful assistant.",
                    "is_start": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            }
        ],
        "edges": [],
    }

    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=workflow_definition,
        suffix="quota-append",
    )

    llm = MockLLMService(
        mock_steps=[
            MockLLMService.create_text_chunks("Hello from the workflow tester.")
        ],
        chunk_delay=0.001,
    )

    async with test_client_factory(user) as client:
        with (
            patch(
                "api.routes.workflow_text_chat.authorize_workflow_run_start",
                new=AsyncMock(
                    side_effect=[
                        SimpleNamespace(has_quota=True, error_message=""),
                        SimpleNamespace(
                            has_quota=False,
                            error_message="Quota exceeded on append",
                        ),
                    ]
                ),
            ),
            patch(
                "api.services.workflow.text_chat_runner.create_llm_service",
                return_value=llm,
            ),
            patch(
                "api.services.workflow.text_chat_runner.db_client.has_active_recordings",
                new=AsyncMock(return_value=False),
            ),
        ):
            create_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions",
                json={},
            )
            assert create_response.status_code == 200
            created = create_response.json()

            append_response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions/{created['workflow_run_id']}/messages",
                json={
                    "text": "This should be rejected",
                    "expected_revision": created["revision"],
                },
            )
            assert append_response.status_code == 402

            session_response = await client.get(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions/{created['workflow_run_id']}"
            )
            assert session_response.status_code == 200

    session_payload = session_response.json()
    assert append_response.json()["detail"] == "Quota exceeded on append"
    assert session_payload["revision"] == created["revision"]
    assert session_payload["session_data"]["turns"] == created["session_data"]["turns"]
    assert (
        session_payload["session_data"]["status"] == created["session_data"]["status"]
    )


@pytest.mark.asyncio
async def test_text_chat_stream_sends_announcement_while_http_tool_is_pending(
    db_session,
    async_session,
    test_client_factory,
):
    from uuid import uuid4

    from api.app import app
    from api.db.models import ToolModel

    tool_uuid = str(uuid4())
    workflow_definition = {
        "nodes": [
            {
                "id": "start",
                "type": "startCall",
                "position": {"x": 0, "y": 0},
                "data": {
                    "name": "Start",
                    "prompt": "Help the user.",
                    "is_start": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                    "greeting_type": "text",
                    "greeting": "Welcome.",
                },
            },
            {
                "id": "lookup",
                "type": "agentNode",
                "position": {"x": 0, "y": 200},
                "data": {
                    "name": "Lookup",
                    "prompt": "Look up their details.",
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                    "tool_uuids": [tool_uuid],
                },
            },
        ],
        "edges": [
            {
                "id": "start-lookup",
                "source": "start",
                "target": "lookup",
                "data": {
                    "label": "Go To Lookup",
                    "condition": "Look up the details.",
                    "transition_speech": "Please wait.",
                    "transition_speech_type": "text",
                },
            }
        ],
    }
    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=workflow_definition,
        suffix="stream-tool",
    )
    tool = ToolModel(
        tool_uuid=tool_uuid,
        organization_id=user.selected_organization_id,
        created_by=user.id,
        name="lookup_details",
        description="Look up details",
        category="http_api",
        definition={
            "schema_version": 1,
            "type": "http_api",
            "config": {"parameters": []},
        },
    )
    async_session.add(tool)
    await async_session.flush()
    entered = asyncio.Event()
    release = asyncio.Event()
    delivered = asyncio.Queue()

    async def execute_http(**kwargs):
        entered.set()
        await asyncio.wait_for(release.wait(), timeout=15)
        return {"balance": 100}

    llms = [
        MockLLMService(mock_steps=[], chunk_delay=0.001),
        MockLLMService(
            mock_steps=[
                MockLLMService.create_mixed_chunks(
                    "Let me check.", "go_to_lookup", {}, tool_call_id="transition-1"
                ),
                MockLLMService.create_mixed_chunks(
                    "", "lookup_details", {}, tool_call_id="lookup-1"
                ),
                MockLLMService.create_text_chunks("Your balance is 100."),
            ],
            chunk_delay=0.001,
        ),
    ]
    async with test_client_factory(user) as client:
        with (
            patch(
                "api.services.workflow.text_chat_runner.create_llm_service",
                side_effect=llms,
            ),
            patch(
                "api.services.workflow.text_chat_runner.db_client.has_active_recordings",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.execute_http_tool",
                new=execute_http,
            ),
        ):
            response = await client.post(
                f"/api/v1/workflow/{workflow.id}/text-chat/sessions", json={}
            )
            assert response.status_code == 200
            initial = response.json()
            run_id = initial["workflow_run_id"]
            path = f"/api/v1/workflow/{workflow.id}/text-chat/sessions/{run_id}/messages/stream"
            request_body = json.dumps(
                {"text": "Check my balance", "expected_revision": initial["revision"]}
            ).encode()
            sent_request = False
            disconnect = asyncio.Event()
            status_codes = []

            async def receive():
                nonlocal sent_request
                if not sent_request:
                    sent_request = True
                    return {
                        "type": "http.request",
                        "body": request_body,
                        "more_body": False,
                    }
                await asyncio.wait_for(disconnect.wait(), timeout=20)
                return {"type": "http.disconnect"}

            async def send(message):
                if message["type"] == "http.response.start":
                    status_codes.append(message["status"])
                elif message["type"] == "http.response.body":
                    for line in message.get("body", b"").decode().splitlines():
                        if line.startswith("data: "):
                            delivered.put_nowait(json.loads(line[6:]))

            # ASGITransport buffers the entire body. Observe actual ASGI sends
            # instead, proving bytes are delivered while the HTTP tool is blocked.
            scope = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.4"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": path,
                "raw_path": path.encode(),
                "query_string": b"",
                "headers": [(b"content-type", b"application/json")],
                "client": ("127.0.0.1", 1234),
                "server": ("test", 80),
                "root_path": "",
            }
            request_task = asyncio.create_task(app(scope, receive, send))
            observed = []
            try:
                await asyncio.wait_for(entered.wait(), timeout=10)
                while True:
                    update = await asyncio.wait_for(delivered.get(), timeout=5)
                    observed.append(update)
                    if (
                        update.get("event", {}).get("payload", {}).get("text")
                        == "Please wait."
                    ):
                        break
                assert status_codes == [200]
                assert not request_task.done()
                assert not release.is_set()
                # A second POST cannot replace the pending turn, even if the
                # caller obtains its fresh revision from the initial SSE event.
                accepted = observed[0]["session"]
                duplicate = await client.post(
                    path,
                    json={
                        "text": "Check again",
                        "expected_revision": accepted["revision"],
                    },
                )
                assert duplicate.status_code == 409
                release.set()
                await asyncio.wait_for(request_task, timeout=10)
                while not delivered.empty():
                    observed.append(delivered.get_nowait())
            finally:
                release.set()
                disconnect.set()
                await asyncio.wait_for(request_task, timeout=10)

    assert observed[-1]["type"] == "complete"
    final = observed[-1]["session"]
    turn = final["session_data"]["turns"][-1]
    speech = [
        item["payload"]["text"]
        for item in turn["events"]
        if item["type"] == "bot_speech"
    ]
    assert speech == ["Let me check.", "Please wait.", "Your balance is 100."]
    assert turn["assistant_message"]["text"] == "\n\n".join(speech)
    assert turn["message_events_version"] == 1
    assert [item["event"] for item in observed if item["type"] == "turn_event"] == turn[
        "events"
    ]


class _RejectedKeyLLM(MockLLMService):
    """An OpenAI-compatible LLM whose provider rejects the customer's key."""

    async def get_chat_completions(self, *args, **kwargs):
        request = httpx.Request("POST", "https://llm.example/v1/chat/completions")
        raise openai.AuthenticationError(
            "Invalid API Key",
            response=httpx.Response(401, request=request),
            body=None,
        )


@pytest.mark.asyncio
async def test_text_chat_tags_a_rejected_provider_key_as_the_users(
    db_session,
    async_session,
    test_client_factory,
):
    workflow_definition = {
        "nodes": [
            {
                "id": "start",
                "type": "startCall",
                "position": {"x": 0, "y": 0},
                "data": {
                    "name": "Start",
                    "prompt": "You are a helpful assistant.",
                    "is_start": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            },
            {
                "id": "end",
                "type": "endCall",
                "position": {"x": 0, "y": 200},
                "data": {
                    "name": "End",
                    "prompt": "Wrap up the conversation.",
                    "is_end": True,
                    "allow_interrupt": False,
                    "add_global_prompt": False,
                },
            },
        ],
        "edges": [
            {
                "id": "start-end",
                "source": "start",
                "target": "end",
                "data": {"label": "End Call", "condition": "When the task is done."},
            }
        ],
    }
    user, workflow = await _create_user_and_workflow(
        db_session,
        async_session,
        workflow_definition=workflow_definition,
        suffix="rejected-key",
    )
    llm = _RejectedKeyLLM(mock_steps=[], chunk_delay=0.001)
    # What the service factory attaches to a service built from the org's own key.
    annotate_failure_metadata(
        llm, source=ErrorSource.LLM, provider="groq", error_owner=ErrorOwner.USER
    )

    records = []
    sink_id = logger.add(lambda message: records.append(message.record), level="ERROR")
    try:
        async with test_client_factory(user) as client:
            with (
                patch(
                    "api.services.workflow.text_chat_runner.create_llm_service",
                    return_value=llm,
                ),
                patch(
                    "api.services.workflow.text_chat_runner.db_client.has_active_recordings",
                    new=AsyncMock(return_value=False),
                ),
            ):
                response = await client.post(
                    f"/api/v1/workflow/{workflow.id}/text-chat/sessions",
                    json={},
                )
    finally:
        logger.remove(sink_id)

    assert response.status_code == 200
    [failure] = [record for record in records if record["extra"].get("classified")]
    assert failure["extra"]["error_source"] == "llm"
    assert failure["extra"]["error_type"] == "config_error"
    assert failure["extra"]["error_owner"] == "user"
    assert failure["extra"]["provider"] == "groq"
