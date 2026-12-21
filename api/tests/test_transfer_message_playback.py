"""Tests for the pre-transfer message playing before the call is handed off.

An external PBX (e.g. VICIdial) pulls the customer off the Dograh leg as soon
as its transfer API returns, so queueing the "transferring you now" message and
immediately calling that API means the caller never hears it. These tests cover
the speech-playback tracking primitive on the engine and the ordering it
enforces in the transfer tool handler.
"""

import asyncio
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import AsyncMock, patch

import pytest
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    SpeechBoundaryFrame,
    TTSSpeakFrame,
)
from pipecat.utils.enums import EndTaskReason

from api.enums import ToolCategory, WorkflowRunMode
from api.services.telephony.transfer_event_protocol import (
    TransferEvent,
    TransferEventType,
)
from api.services.workflow.pipecat_engine import PipecatEngine
from api.services.workflow.pipecat_engine_custom_tools import CustomToolManager
from api.services.workflow.tools.transfer_resolver import ResolvedTransferConfig
from api.services.workflow.transfer_dispositions import (
    CALLER_ABANDONED_DURING_TRANSFER,
)
from api.tests.pipecat_test_utils import stub_agent_runtime


def make_engine() -> PipecatEngine:
    """An engine with just enough state for the playback tracking helpers."""
    return PipecatEngine(workflow=None, call_context_vars={}, workflow_run_id=1)


class TestSpeechPlaybackTracking:
    """An operation completes only at its own output boundary."""

    @pytest.mark.asyncio
    async def test_wait_returns_after_speech_output_boundary(self):
        engine = make_engine()
        tracker = engine.speech_playback
        speech = tracker.create()
        tracker.after_output(None, SpeechBoundaryFrame(speech.id, True))
        tracker.note_output()
        waiter = asyncio.create_task(speech.wait())
        await asyncio.sleep(0)
        assert not waiter.done()
        tracker.after_output(None, SpeechBoundaryFrame(speech.id, False))
        assert await asyncio.wait_for(waiter, 1)

    @pytest.mark.asyncio
    async def test_stale_stop_from_earlier_speech_does_not_complete_wait(self):
        engine = make_engine()
        await engine.should_mute_user(BotStartedSpeakingFrame())
        speech = engine.speech_playback.create(mute_user=True)
        await engine.should_mute_user(BotStoppedSpeakingFrame())
        assert not speech.done
        assert engine.speech_playback.mutes_user
        engine.speech_playback.after_output(None, SpeechBoundaryFrame(speech.id, True))
        engine.speech_playback.note_output()
        engine.speech_playback.after_output(None, SpeechBoundaryFrame(speech.id, False))
        assert await asyncio.wait_for(speech.wait(), 1)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("has_output", [False, True])
    async def test_wait_gives_up_when_speech_stalls(self, has_output):
        engine = make_engine()
        speech = engine.speech_playback.create(mute_user=True, timeout=0.01)
        speech.has_output = has_output
        assert not await asyncio.wait_for(speech.wait(), 1)
        assert not engine.speech_playback.mutes_user


class RecordingEngine:
    """Engine stub that records the order of playback and transfer steps."""

    active_agent = PipecatEngine.active_agent
    _is_realtime = False

    def __init__(self):
        self.events: List[Any] = []
        self._workflow_run_id = 1
        self._gathered_context: Dict[str, Any] = {}
        self._call_context_vars: Dict[str, Any] = {}
        self._audio_config = None
        self._fetch_recording_audio = None
        self._transport_output = SimpleNamespace(queue_frame=AsyncMock())
        self.call_worker = SimpleNamespace(queue_frame=self._queue_frame)
        # Configured speech is spoken by the running agent, in its own voice.
        self._active_agent = stub_agent_runtime(queue_frame=self._queue_frame)

    async def _queue_frame(self, frame):
        if isinstance(frame, TTSSpeakFrame):
            self.events.append(("speak", frame.text))
        else:
            self.events.append(("frame", type(frame).__name__))

    async def queue_speech(self, text=None, **kwargs):
        self.events.append(("speak", text))

        async def wait():
            self.events.append("wait_for_playback")
            return True

        return SimpleNamespace(wait=wait)

    async def queue_text_message(self, text, **kwargs):
        await self.queue_speech(text, **kwargs)
        return True

    async def _get_organization_id(self):
        return 1

    async def flush_variable_extraction(self):
        return None

    def set_call_disposition(self, disposition):
        self.events.append(("disposition", disposition))

    def record_context(self, values):
        self._gathered_context.update(values)

    def map_disposition(self, disposition):
        # This stub stands in for an organization with no disposition mapping,
        # so every disposition passes through as itself.
        return disposition

    async def end_call_with_reason(self, call_status, abort_immediately=False):
        self.events.append(("end_call", call_status))

    def set_mute_pipeline(self, value):
        return None


class TransferToolModel:
    def __init__(
        self,
        custom_message: str = "Transferring you now.",
        call_disposition: str | None = None,
    ):
        self.tool_uuid = "transfer-uuid"
        self.name = "Transfer Call"
        self.description = "Transfer the call"
        self.category = ToolCategory.TRANSFER_CALL.value
        self.definition = {
            "schema_version": 1,
            "type": "transfer_call",
            "messages": [{"event": "start", "type": "text", "text": custom_message}]
            if custom_message
            else [],
            "config": {
                "destination_source": "dynamic",
                "resolver": {"type": "context_mapping"},
                "call_disposition": call_disposition,
            },
        }


@pytest.mark.asyncio
async def test_external_pbx_transfer_waits_for_message_playback():
    """The PBX transfer API must not fire until the message has been heard."""
    engine = RecordingEngine()
    manager = CustomToolManager(engine)
    tool = TransferToolModel()
    handler = manager._create_transfer_call_handler(tool, "transfer_call")

    workflow_run = SimpleNamespace(
        mode=WorkflowRunMode.ARI.value,
        initial_context={"external_pbx_call": {"type": "vicidial", "lead_id": "42"}},
        gathered_context={"call_id": "1786379595.10"},
    )

    async def fake_transfer_external_pbx_call(**_kwargs):
        engine.events.append("pbx_transfer")
        return {"status": "success", "action": "external_pbx_transfer"}

    provider = SimpleNamespace(
        transfer_external_pbx_call=fake_transfer_external_pbx_call,
        supports_transfers=lambda: True,
        supports_transfer_cleanup=lambda: True,
        validate_config=lambda: True,
    )

    result_callback = AsyncMock()
    params = SimpleNamespace(arguments={}, result_callback=result_callback)

    with (
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.db_client.get_workflow_run_by_id",
            AsyncMock(return_value=workflow_run),
        ),
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.db_client.get_workflow_run_configurations",
            AsyncMock(return_value={"external_pbx_field_mappings": []}),
        ),
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.db_client.update_workflow_run",
            AsyncMock(),
        ),
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.get_telephony_provider_for_run",
            AsyncMock(return_value=provider),
        ),
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.resolve_transfer_config",
            AsyncMock(
                return_value=ResolvedTransferConfig(
                    destination="Florida",
                    timeout_seconds=30,
                    source="context_mapping",
                )
            ),
        ),
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.asyncio.sleep",
            AsyncMock(),
        ),
    ):
        await handler(params)

    assert engine.events[:3] == [
        ("speak", "Transferring you now."),
        "wait_for_playback",
        "pbx_transfer",
    ], f"unexpected ordering: {engine.events}"


@pytest.mark.asyncio
async def test_external_pbx_success_records_transfer_result():
    """A successful external-PBX transfer must persist transfer_result=success
    via the explicit DB write (it does not go through _handle_transfer_result)."""
    engine = RecordingEngine()
    manager = CustomToolManager(engine)
    tool = TransferToolModel()
    handler = manager._create_transfer_call_handler(tool, "transfer_call")

    workflow_run = SimpleNamespace(
        mode=WorkflowRunMode.ARI.value,
        initial_context={"external_pbx_call": {"type": "vicidial", "lead_id": "42"}},
        gathered_context={"call_id": "1786379595.10"},
    )

    provider = SimpleNamespace(
        PROVIDER_NAME="ari",
        transfer_external_pbx_call=AsyncMock(
            return_value={"status": "success", "action": "external_pbx_transfer"}
        ),
        supports_transfers=lambda: True,
        supports_transfer_cleanup=lambda: True,
        validate_config=lambda: True,
    )
    update_run = AsyncMock()
    params = SimpleNamespace(arguments={}, result_callback=AsyncMock())

    with (
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.db_client.get_workflow_run_by_id",
            AsyncMock(return_value=workflow_run),
        ),
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.db_client.get_workflow_run_configurations",
            AsyncMock(return_value={"external_pbx_field_mappings": []}),
        ),
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.db_client.update_workflow_run",
            update_run,
        ),
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.get_telephony_provider_for_run",
            AsyncMock(return_value=provider),
        ),
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.resolve_transfer_config",
            AsyncMock(
                return_value=ResolvedTransferConfig(
                    destination="Florida",
                    timeout_seconds=30,
                    source="context_mapping",
                )
            ),
        ),
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.asyncio.sleep",
            AsyncMock(),
        ),
    ):
        await handler(params)

    persisted = update_run.await_args.kwargs["gathered_context"]
    record = persisted.get("transfer_result")
    assert record is not None, "external-PBX success did not record transfer_result"
    assert record["status"] == "success"
    assert record["provider"] == "ari"
    assert record["destination"] == "Florida"
    assert record["original_call_sid"] == "1786379595.10"


@pytest.mark.asyncio
async def test_external_pbx_transfer_without_message_does_not_wait():
    """With no message configured the transfer should not stall on playback."""
    engine = RecordingEngine()
    manager = CustomToolManager(engine)
    tool = TransferToolModel()
    tool.definition["messages"] = []
    handler = manager._create_transfer_call_handler(tool, "transfer_call")

    workflow_run = SimpleNamespace(
        mode=WorkflowRunMode.ARI.value,
        initial_context={"external_pbx_call": {"type": "vicidial", "lead_id": "42"}},
        gathered_context={"call_id": "1786379595.10"},
    )

    async def fake_transfer_external_pbx_call(**_kwargs):
        engine.events.append("pbx_transfer")
        return {"status": "success", "action": "external_pbx_transfer"}

    provider = SimpleNamespace(
        transfer_external_pbx_call=fake_transfer_external_pbx_call,
        supports_transfers=lambda: True,
        supports_transfer_cleanup=lambda: True,
        validate_config=lambda: True,
    )

    params = SimpleNamespace(arguments={}, result_callback=AsyncMock())

    with (
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.db_client.get_workflow_run_by_id",
            AsyncMock(return_value=workflow_run),
        ),
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.db_client.get_workflow_run_configurations",
            AsyncMock(return_value={"external_pbx_field_mappings": []}),
        ),
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.db_client.update_workflow_run",
            AsyncMock(),
        ),
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.get_telephony_provider_for_run",
            AsyncMock(return_value=provider),
        ),
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.resolve_transfer_config",
            AsyncMock(
                return_value=ResolvedTransferConfig(
                    destination="Florida",
                    timeout_seconds=30,
                    source="context_mapping",
                )
            ),
        ),
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.asyncio.sleep",
            AsyncMock(),
        ),
    ):
        await handler(params)

    assert "wait_for_playback" not in engine.events
    assert "pbx_transfer" in engine.events


class TestTransferDispositionRace:
    """The PBX drops our media leg ~100ms after its transfer API returns.

    ``on_client_disconnected`` therefore fires while the transfer handler is
    still waiting out ``_TRANSFER_POST_HANDOFF_DELAY_SECS``, and whichever path
    reaches ``end_call_with_reason`` first wins the disposition -- the other is
    a no-op. Every transferred call was being recorded as ``user_hangup``
    because of it.
    """

    @pytest.mark.asyncio
    async def test_recorded_disposition_survives_a_later_hangup(self):
        """A disconnect after the stamp must not relabel the call."""
        engine = make_engine()
        engine.call_worker = SimpleNamespace(queue_frame=AsyncMock())

        engine.set_call_disposition(EndTaskReason.CALL_TRANSFERRED.value)

        with (
            patch.object(
                PipecatEngine, "perform_final_variable_extraction", AsyncMock()
            ),
            patch(
                "api.services.workflow.pipecat_engine.db_client.update_workflow_run",
                AsyncMock(),
            ),
        ):
            await engine.end_call_with_reason(
                EndTaskReason.USER_HANGUP.value, abort_immediately=True
            )

        context = await engine.get_gathered_context()
        assert context["call_disposition"] == EndTaskReason.CALL_TRANSFERRED.value
        assert context["mapped_call_disposition"] == (
            EndTaskReason.CALL_TRANSFERRED.value
        )
        assert EndTaskReason.USER_HANGUP.value not in context["call_tags"]

    @pytest.mark.asyncio
    async def test_an_untransferred_disconnect_is_still_a_user_hangup(self):
        """The fallback must stay intact for calls the caller really drops."""
        engine = make_engine()
        engine.call_worker = SimpleNamespace(queue_frame=AsyncMock())

        with (
            patch.object(
                PipecatEngine, "perform_final_variable_extraction", AsyncMock()
            ),
            patch(
                "api.services.workflow.pipecat_engine.db_client.update_workflow_run",
                AsyncMock(),
            ),
        ):
            await engine.end_call_with_reason(
                EndTaskReason.USER_HANGUP.value, abort_immediately=True
            )

        context = await engine.get_gathered_context()
        assert context["call_disposition"] == EndTaskReason.USER_HANGUP.value

    @pytest.mark.asyncio
    async def test_destination_answered_uses_configured_disposition(self):
        engine = RecordingEngine()
        manager = CustomToolManager(engine)
        params = SimpleNamespace(arguments={}, result_callback=AsyncMock())

        await manager._handle_transfer_result(
            {"action": "destination_answered", "conference_id": "conference-1"},
            params,
            properties=None,
            success_disposition="transferred_to_sales",
        )

        assert ("disposition", "transferred_to_sales") in engine.events
        assert ("end_call", EndTaskReason.TRANSFER_CALL.value) in engine.events

    @pytest.mark.asyncio
    async def test_failed_transfer_does_not_use_configured_disposition(self):
        engine = RecordingEngine()
        manager = CustomToolManager(engine)
        params = SimpleNamespace(arguments={}, result_callback=AsyncMock())

        await manager._handle_transfer_result(
            {"action": "transfer_failed", "reason": "no_answer"},
            params,
            properties=None,
            success_disposition="transferred_to_sales",
        )

        assert not any(
            isinstance(event, tuple) and event[0] == "disposition"
            for event in engine.events
        )
        assert not any(
            isinstance(event, tuple) and event[0] == "end_call"
            for event in engine.events
        )

    @pytest.mark.asyncio
    async def test_caller_hangup_failure_stamps_abandonment_disposition(self):
        # The caller dropped mid-transfer. The handler must record the
        # abandonment here (the transfer context is gone by the time the
        # websocket-close handler runs), but must not end the call itself --
        # teardown still comes from the disconnect.
        engine = RecordingEngine()
        manager = CustomToolManager(engine)
        params = SimpleNamespace(arguments={}, result_callback=AsyncMock())

        await manager._handle_transfer_result(
            {"action": "transfer_failed", "reason": "caller_hangup"},
            params,
            properties=None,
            success_disposition="transferred_to_sales",
        )

        assert ("disposition", CALLER_ABANDONED_DURING_TRANSFER) in engine.events
        assert not any(
            isinstance(event, tuple) and event[0] == "end_call"
            for event in engine.events
        )

    @pytest.mark.asyncio
    async def test_transfer_stamps_disposition_before_the_settle_delay(self):
        """Stamping after the delay loses the race with the disconnect."""
        engine = RecordingEngine()
        manager = CustomToolManager(engine)
        tool = TransferToolModel()
        handler = manager._create_transfer_call_handler(tool, "transfer_call")

        workflow_run = SimpleNamespace(
            mode=WorkflowRunMode.ARI.value,
            initial_context={
                "external_pbx_call": {"type": "vicidial", "lead_id": "42"}
            },
            gathered_context={"call_id": "1786379595.10"},
        )

        async def fake_transfer_external_pbx_call(**_kwargs):
            engine.events.append("pbx_transfer")
            return {"status": "success", "action": "external_pbx_transfer"}

        provider = SimpleNamespace(
            transfer_external_pbx_call=fake_transfer_external_pbx_call,
            supports_transfers=lambda: True,
            supports_transfer_cleanup=lambda: True,
            validate_config=lambda: True,
        )
        params = SimpleNamespace(arguments={}, result_callback=AsyncMock())

        async def recording_sleep(_seconds):
            engine.events.append("settle_delay")

        with (
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.db_client.get_workflow_run_by_id",
                AsyncMock(return_value=workflow_run),
            ),
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.db_client.get_workflow_run_configurations",
                AsyncMock(return_value={"external_pbx_field_mappings": []}),
            ),
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.db_client.update_workflow_run",
                AsyncMock(),
            ) as update_run,
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.get_telephony_provider_for_run",
                AsyncMock(return_value=provider),
            ),
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.resolve_transfer_config",
                AsyncMock(
                    return_value=ResolvedTransferConfig(
                        destination="Florida",
                        timeout_seconds=30,
                        source="context_mapping",
                    )
                ),
            ),
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.asyncio.sleep",
                recording_sleep,
            ),
        ):
            await handler(params)

        assert engine.events.index(("disposition", "call_transferred")) < (
            engine.events.index("settle_delay")
        ), f"disposition must be stamped before the delay: {engine.events}"
        assert ("end_call", "call_transferred") in engine.events
        # It also has to reach the DB, since integrations read the run row.
        persisted = update_run.await_args.kwargs["gathered_context"]
        assert persisted["call_disposition"] == "call_transferred"
        assert persisted["mapped_call_disposition"] == "call_transferred"

    @pytest.mark.asyncio
    async def test_external_pbx_transfer_uses_configured_disposition(self):
        engine = RecordingEngine()
        manager = CustomToolManager(engine)
        tool = TransferToolModel(call_disposition="transferred_to_sales")
        handler = manager._create_transfer_call_handler(tool, "transfer_call")

        workflow_run = SimpleNamespace(
            mode=WorkflowRunMode.ARI.value,
            initial_context={
                "external_pbx_call": {"type": "vicidial", "lead_id": "42"}
            },
            gathered_context={"call_id": "1786379595.10"},
        )
        provider = SimpleNamespace(
            transfer_external_pbx_call=AsyncMock(
                return_value={"status": "success", "action": "external_pbx_transfer"}
            ),
            supports_transfers=lambda: True,
            supports_transfer_cleanup=lambda: True,
            validate_config=lambda: True,
        )
        params = SimpleNamespace(
            arguments={},
            result_callback=AsyncMock(),
        )

        with (
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.db_client.get_workflow_run_by_id",
                AsyncMock(return_value=workflow_run),
            ),
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.db_client.get_workflow_run_configurations",
                AsyncMock(return_value={"external_pbx_field_mappings": []}),
            ),
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.db_client.update_workflow_run",
                AsyncMock(),
            ) as update_run,
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.get_telephony_provider_for_run",
                AsyncMock(return_value=provider),
            ),
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.resolve_transfer_config",
                AsyncMock(
                    return_value=ResolvedTransferConfig(
                        destination="Florida",
                        timeout_seconds=30,
                        source="context_mapping",
                    )
                ),
            ),
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.asyncio.sleep",
                AsyncMock(),
            ),
        ):
            await handler(params)

        assert ("disposition", "transferred_to_sales") in engine.events
        assert provider.transfer_external_pbx_call.await_args.kwargs["disposition"] == (
            "transferred_to_sales"
        )
        persisted = update_run.await_args.kwargs["gathered_context"]
        assert persisted["call_disposition"] == "transferred_to_sales"

    @pytest.mark.asyncio
    async def test_normal_provider_handler_uses_configured_disposition_on_success(self):
        engine = RecordingEngine()
        manager = CustomToolManager(engine)
        tool = TransferToolModel(call_disposition="transferred_to_support")
        handler = manager._create_transfer_call_handler(tool, "transfer_call")

        workflow_run = SimpleNamespace(
            mode=WorkflowRunMode.TWILIO.value,
            initial_context={},
            gathered_context={"call_id": "original-call-sid"},
        )
        provider = SimpleNamespace(
            PROVIDER_NAME="twilio",
            transfer_call=AsyncMock(return_value={"call_sid": "transfer-call-sid"}),
            supports_transfers=lambda: True,
            supports_transfer_cleanup=lambda: True,
            validate_config=lambda: True,
        )
        transfer_event = SimpleNamespace(
            to_result_dict=lambda: {
                "status": "success",
                "action": "destination_answered",
                "conference_id": "conference-1",
                "original_call_sid": "original-call-sid",
                "transfer_call_sid": "transfer-call-sid",
            }
        )
        transfer_manager = SimpleNamespace(
            store_transfer_context=AsyncMock(),
            get_transfer_result=AsyncMock(return_value=None),
            wait_for_transfer_completion=AsyncMock(return_value=transfer_event),
        )
        params = SimpleNamespace(
            arguments={},
            result_callback=AsyncMock(),
        )
        resolve_config = AsyncMock(
            return_value=ResolvedTransferConfig(
                destination="+14155550123",
                timeout_seconds=30,
                source="static",
            )
        )

        with (
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.db_client.get_workflow_run_by_id",
                AsyncMock(return_value=workflow_run),
            ),
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.get_telephony_provider_for_run",
                AsyncMock(return_value=provider),
            ),
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.get_call_transfer_manager",
                AsyncMock(return_value=transfer_manager),
            ),
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.resolve_transfer_config",
                resolve_config,
            ),
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.play_audio_loop",
                AsyncMock(),
            ),
        ):
            await handler(params)

        assert ("disposition", "transferred_to_support") in engine.events
        assert ("end_call", EndTaskReason.TRANSFER_CALL.value) in engine.events
        assert resolve_config.await_args.kwargs["arguments"] == {}
        params.result_callback.assert_awaited_once()

        # Part 1: a successful transfer records the outcome onto gathered_context.
        recorded = engine._gathered_context.get("transfer_result")
        assert recorded is not None
        assert recorded["status"] == "success"
        assert recorded["transfer_call_sid"] == "transfer-call-sid"
        assert recorded["provider"] == "twilio"
        assert recorded["destination"] == "+14155550123"

    @pytest.mark.asyncio
    async def test_transfer_result_recorded_with_sid_on_timeout(self):
        """A timed-out transfer still records the SID + destination so the
        attempt can be looked up, even though the completion event is absent."""
        engine = RecordingEngine()
        manager = CustomToolManager(engine)
        tool = TransferToolModel()
        handler = manager._create_transfer_call_handler(tool, "transfer_call")

        workflow_run = SimpleNamespace(
            mode=WorkflowRunMode.TWILIO.value,
            initial_context={},
            gathered_context={"call_id": "original-call-sid"},
        )
        provider = SimpleNamespace(
            PROVIDER_NAME="twilio",
            transfer_call=AsyncMock(return_value={"call_sid": "transfer-call-sid"}),
            supports_transfers=lambda: True,
            supports_transfer_cleanup=lambda: True,
            validate_config=lambda: True,
        )
        # No completion event arrives -> the waiter returns None (timeout).
        transfer_manager = SimpleNamespace(
            store_transfer_context=AsyncMock(),
            get_transfer_result=AsyncMock(return_value=None),
            wait_for_transfer_completion=AsyncMock(return_value=None),
        )
        params = SimpleNamespace(arguments={}, result_callback=AsyncMock())
        resolve_config = AsyncMock(
            return_value=ResolvedTransferConfig(
                destination="+14155550123",
                timeout_seconds=30,
                source="static",
            )
        )

        with (
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.db_client.get_workflow_run_by_id",
                AsyncMock(return_value=workflow_run),
            ),
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.get_telephony_provider_for_run",
                AsyncMock(return_value=provider),
            ),
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.get_call_transfer_manager",
                AsyncMock(return_value=transfer_manager),
            ),
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.resolve_transfer_config",
                resolve_config,
            ),
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.play_audio_loop",
                AsyncMock(),
            ),
        ):
            await handler(params)

        recorded = engine._gathered_context.get("transfer_result")
        assert recorded is not None
        assert recorded["attempted"] is True
        assert recorded["status"] == "failed"
        assert recorded["reason"] == "timeout"
        # The SID and destination come from the TransferContext, not the (absent)
        # completion event -- this is the lookup key the client needs.
        assert recorded["transfer_call_sid"] == "transfer-call-sid"
        assert recorded["destination"] == "+14155550123"
        assert recorded["provider"] == "twilio"
        assert recorded["initiated_at"] is not None
        assert recorded["resolved_at"] is not None

    @pytest.mark.asyncio
    async def test_transfer_result_carries_telephony_codes_from_event(self):
        """Part 2: provider error/SIP codes on the failure event reach
        transfer_result so the failure reason is machine-readable."""
        engine = RecordingEngine()
        manager = CustomToolManager(engine)
        tool = TransferToolModel()
        handler = manager._create_transfer_call_handler(tool, "transfer_call")

        workflow_run = SimpleNamespace(
            mode=WorkflowRunMode.TWILIO.value,
            initial_context={},
            gathered_context={"call_id": "original-call-sid"},
        )
        provider = SimpleNamespace(
            PROVIDER_NAME="twilio",
            transfer_call=AsyncMock(return_value={"call_sid": "transfer-call-sid"}),
            supports_transfers=lambda: True,
            supports_transfer_cleanup=lambda: True,
            validate_config=lambda: True,
            end_transfer_leg=AsyncMock(),
        )
        failed_event = TransferEvent(
            type=TransferEventType.TRANSFER_FAILED,
            transfer_id="transfer-id",
            original_call_sid="original-call-sid",
            transfer_call_sid="transfer-call-sid",
            status="failed",
            action="transfer_failed",
            reason="no-answer",
            telephony_error_code="13224",
            telephony_sip_code="480",
        )
        transfer_manager = SimpleNamespace(
            store_transfer_context=AsyncMock(),
            get_transfer_result=AsyncMock(return_value=None),
            wait_for_transfer_completion=AsyncMock(return_value=failed_event),
        )
        params = SimpleNamespace(arguments={}, result_callback=AsyncMock())
        resolve_config = AsyncMock(
            return_value=ResolvedTransferConfig(
                destination="+14155550123",
                timeout_seconds=30,
                source="static",
            )
        )

        with (
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.db_client.get_workflow_run_by_id",
                AsyncMock(return_value=workflow_run),
            ),
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.get_telephony_provider_for_run",
                AsyncMock(return_value=provider),
            ),
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.get_call_transfer_manager",
                AsyncMock(return_value=transfer_manager),
            ),
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.resolve_transfer_config",
                resolve_config,
            ),
            patch(
                "api.services.workflow.pipecat_engine_custom_tools.play_audio_loop",
                AsyncMock(),
            ),
        ):
            await handler(params)

        recorded = engine._gathered_context.get("transfer_result")
        assert recorded is not None
        assert recorded["status"] == "failed"
        assert recorded["reason"] == "no-answer"
        assert recorded["telephony_error_code"] == "13224"
        assert recorded["telephony_sip_code"] == "480"


@pytest.mark.asyncio
async def test_transfer_wait_is_extended_for_an_introduction():
    """With an introduction, the wait timeout is extended past the ring timeout,
    so a provider that signals readiness only after the intro (e.g. on
    conference-join) cannot trip the completion timeout."""
    engine = RecordingEngine()
    manager = CustomToolManager(engine)
    tool = TransferToolModel()
    tool.definition["config"]["introduction_enabled"] = True
    handler = manager._create_transfer_call_handler(tool, "transfer_call")

    workflow_run = SimpleNamespace(
        mode=WorkflowRunMode.TWILIO.value,
        initial_context={},
        gathered_context={"call_id": "original-call-sid"},
    )
    provider = SimpleNamespace(
        PROVIDER_NAME="cloudonix",
        supports_transfer_introduction=lambda: True,
        transfer_call=AsyncMock(return_value={"call_sid": "dest-token"}),
        supports_transfers=lambda: True,
        supports_transfer_cleanup=lambda: True,
        validate_config=lambda: True,
        end_transfer_leg=AsyncMock(),
    )
    answered = TransferEvent(
        type=TransferEventType.DESTINATION_ANSWERED,
        transfer_id="t",
        original_call_sid="original-call-sid",
        transfer_call_sid="dest-token",
        status="success",
        action="destination_answered",
    )
    transfer_manager = SimpleNamespace(
        store_transfer_context=AsyncMock(),
        get_transfer_result=AsyncMock(return_value=None),
        wait_for_transfer_completion=AsyncMock(return_value=answered),
    )
    params = SimpleNamespace(arguments={}, result_callback=AsyncMock())
    resolve_config = AsyncMock(
        return_value=ResolvedTransferConfig(
            destination="+14155550123",
            timeout_seconds=30,
            source="static",
        )
    )

    with (
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.db_client.get_workflow_run_by_id",
            AsyncMock(return_value=workflow_run),
        ),
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.get_telephony_provider_for_run",
            AsyncMock(return_value=provider),
        ),
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.get_call_transfer_manager",
            AsyncMock(return_value=transfer_manager),
        ),
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.resolve_transfer_config",
            resolve_config,
        ),
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.play_audio_loop",
            AsyncMock(),
        ),
        patch(
            "api.services.workflow.pipecat_engine_custom_tools.prepare_transfer_introduction",
            AsyncMock(
                return_value="https://host/api/v1/telephony/twilio/transfer-audio/tok"
            ),
        ),
    ):
        await handler(params)

    # ring timeout (30) + introduction grace (20) = 50
    assert transfer_manager.wait_for_transfer_completion.await_args.args[1] == 50
    # The ring timeout passed to the provider stays unextended.
    assert provider.transfer_call.await_args.kwargs["timeout"] == 30
