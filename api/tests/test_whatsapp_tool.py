"""Tests for WhatsApp template messaging tool schema and execution."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from api.routes.tool import unarchive_tool
from api.schemas.tool import CreateToolRequest
from api.services.tool_management import ToolManagementError, create_tool_for_user
from api.services.workflow.tools.custom_tool import tool_to_function_schema
from api.services.workflow.tools.whatsapp_tool import execute_whatsapp_tool


class MockTool:
    def __init__(self, name: str, config: dict, tool_uuid: str = "tool-123"):
        self.name = name
        self.tool_uuid = tool_uuid
        self.description = f"Send {name}"
        self.definition = {
            "type": "whatsapp",
            "config": config,
        }


def test_whatsapp_tool_schema_multi_template():
    config = {
        "execution_mode": "async",
        "templates": [
            {
                "id": "confirm_booking",
                "name": "Booking Confirmation",
                "description": "Send when caller confirms booking",
                "template_name": "booking_confirm_template",
                "language_code": "en_US",
                "from_phone_number_id": "phone_123",
                "variable_mappings": [
                    {
                        "index": 1,
                        "name": "customer_name",
                        "source": "context",
                        "value": "{{initial_context.lead_name}}",
                    },
                    {
                        "index": 2,
                        "name": "booking_date",
                        "source": "llm",
                        "value": "Confirmed date and time of booking",
                    },
                ],
            },
            {
                "id": "send_brochure",
                "name": "Send Brochure",
                "description": "Send product brochure link",
                "template_name": "brochure_template",
                "language_code": "en_US",
                "from_phone_number_id": "phone_456",
                "variable_mappings": [
                    {
                        "index": 1,
                        "name": "brochure_topic",
                        "source": "llm",
                        "value": "Topic or product line",
                    },
                ],
            },
        ],
    }
    tool = MockTool("Send WhatsApp", config)
    schema = tool_to_function_schema(tool)

    assert schema["type"] == "function"
    func = schema["function"]
    assert func["name"] == "send_whatsapp"
    props = func["parameters"]["properties"]

    # template_id enum with both templates
    assert "template_id" in props
    assert props["template_id"]["enum"] == ["confirm_booking", "send_brochure"]
    assert "confirm_booking" in props["template_id"]["description"]
    assert "send_brochure" in props["template_id"]["description"]

    # Parameters from both templates exposed
    assert "booking_date" in props
    assert "brochure_topic" in props
    assert "customer_name" in props  # exposed as optional fallback parameter
    assert "customer_name" not in func["parameters"]["required"]

    # Recipient override is exposed as optional
    assert "recipient_phone_number" in props
    assert func["parameters"]["required"] == ["template_id"]


def test_whatsapp_tool_schema_single_template_no_template_id_required():
    config = {
        "execution_mode": "async",
        "templates": [
            {
                "id": "default_temp",
                "name": "OTP",
                "template_name": "otp_code",
                "variable_mappings": [
                    {
                        "index": 1,
                        "name": "code",
                        "source": "llm",
                        "value": "6-digit OTP code",
                    }
                ],
            }
        ],
    }
    tool = MockTool("Send OTP", config)
    schema = tool_to_function_schema(tool)

    func = schema["function"]
    props = func["parameters"]["properties"]
    assert "template_id" in props
    assert "template_id" not in func["parameters"].get("required", [])
    assert "code" in props
    assert func["parameters"]["required"] == ["code"]


@pytest.mark.asyncio
async def test_execute_whatsapp_tool_multi_template_selection_and_sender_id():
    config = {
        "execution_mode": "sync",
        "templates": [
            {
                "id": "reminder",
                "name": "Appointment Reminder",
                "template_name": "reminder_template",
                "language_code": "en_US",
                "from_phone_number_id": "sender_phone_abc",
                "variable_mappings": [
                    {
                        "index": 1,
                        "name": "client_name",
                        "source": "context",
                        "value": "{{initial_context.lead_name}}",
                    },
                    {
                        "index": 2,
                        "name": "time_slot",
                        "source": "llm",
                        "value": "Time of appointment",
                    },
                ],
            },
            {
                "id": "feedback",
                "name": "Feedback Link",
                "template_name": "feedback_template",
                "from_phone_number_id": "sender_phone_xyz",
            },
        ],
    }
    tool = MockTool("WhatsApp Notifications", config)
    call_context = {
        "direction": "outbound",
        "called_number": "+1 (555) 333-4444",
        "lead_name": "John Doe",
    }

    mock_provider = MagicMock()
    mock_provider.send_template_message = AsyncMock(
        return_value={"messages": [{"id": "wamid.REMINDER"}]}
    )

    with (
        patch(
            "api.services.workflow.tools.whatsapp_tool.db_client.list_telephony_configurations_by_provider",
            AsyncMock(return_value=[MagicMock(id=10)]),
        ),
        patch(
            "api.services.workflow.tools.whatsapp_tool.get_telephony_provider_by_id",
            AsyncMock(return_value=mock_provider),
        ),
    ):
        result = await execute_whatsapp_tool(
            tool=tool,
            arguments={
                "template_id": "reminder",
                "time_slot": "Tomorrow 3pm",
            },
            call_context_vars=call_context,
            organization_id=1,
        )

    assert result["status"] == "delivered"
    # Destination automatically picked called_number because direction == "outbound"
    mock_provider.send_template_message.assert_awaited_once_with(
        to_number="15553334444",
        template_name="reminder_template",
        language_code="en_US",
        parameters=["John Doe", "Tomorrow 3pm"],
        from_phone_number_id="sender_phone_abc",
    )


@pytest.mark.asyncio
async def test_execute_whatsapp_tool_automatic_recipient_routing():
    # Inbound call: defaults to caller_number
    config = {
        "execution_mode": "sync",
        "templates": [
            {
                "id": "info",
                "template_name": "info_template",
            }
        ],
    }
    tool = MockTool("Send Info", config)

    mock_provider = MagicMock()
    mock_provider.send_template_message = AsyncMock(
        return_value={"messages": [{"id": "wamid.INBOUND"}]}
    )

    with (
        patch(
            "api.services.workflow.tools.whatsapp_tool.db_client.list_telephony_configurations_by_provider",
            AsyncMock(return_value=[MagicMock(id=10)]),
        ),
        patch(
            "api.services.workflow.tools.whatsapp_tool.get_telephony_provider_by_id",
            AsyncMock(return_value=mock_provider),
        ),
    ):
        # 1. Inbound call uses caller_number
        inbound_context = {"direction": "inbound", "caller_number": "+1 (555) 111-2222"}
        await execute_whatsapp_tool(
            tool=tool,
            arguments={},
            call_context_vars=inbound_context,
            organization_id=1,
        )
        mock_provider.send_template_message.assert_awaited_with(
            to_number="15551112222",
            template_name="info_template",
            language_code="en_US",
            parameters=[],
            from_phone_number_id=None,
        )

        # 2. Argument override takes highest precedence
        mock_provider.send_template_message.reset_mock()
        await execute_whatsapp_tool(
            tool=tool,
            arguments={"recipient_phone_number": "+1 (555) 999-0000"},
            call_context_vars=inbound_context,
            organization_id=1,
        )
        mock_provider.send_template_message.assert_awaited_with(
            to_number="15559990000",
            template_name="info_template",
            language_code="en_US",
            parameters=[],
            from_phone_number_id=None,
        )


@pytest.mark.asyncio
async def test_execute_whatsapp_tool_async_queues_immediately():
    config = {
        "execution_mode": "async",
        "templates": [
            {
                "id": "followup",
                "template_name": "lead_followup",
            }
        ],
    }
    tool = MockTool("Send Followup", config)
    call_context = {"caller_number": "+1 (555) 234-5678"}

    mock_provider = MagicMock()
    mock_provider.send_template_message = AsyncMock(
        return_value={"messages": [{"id": "wamid.123"}]}
    )

    with (
        patch(
            "api.services.workflow.tools.whatsapp_tool.db_client.list_telephony_configurations_by_provider",
            AsyncMock(return_value=[MagicMock(id=5)]),
        ),
        patch(
            "api.services.workflow.tools.whatsapp_tool.get_telephony_provider_by_id",
            AsyncMock(return_value=mock_provider),
        ),
    ):
        result = await execute_whatsapp_tool(
            tool=tool,
            arguments={"parameters": ["https://dograh.com"]},
            call_context_vars=call_context,
            organization_id=1,
        )

    assert result["status"] == "queued"
    assert "15552345678" in result["message"]
    # Allow background task to execute
    await asyncio.sleep(0.05)
    mock_provider.send_template_message.assert_awaited_once_with(
        to_number="15552345678",
        template_name="lead_followup",
        language_code="en_US",
        parameters=["https://dograh.com"],
        from_phone_number_id=None,
    )


@pytest.mark.asyncio
async def test_execute_whatsapp_tool_missing_recipient_returns_error():
    config = {
        "templates": [{"id": "t1", "template_name": "test"}],
    }
    tool = MockTool("Test Tool", config)
    result = await execute_whatsapp_tool(
        tool=tool,
        arguments={},
        call_context_vars={},
        organization_id=1,
    )
    assert result["status"] == "error"
    assert "Could not resolve a valid recipient phone number" in result["error"]


@pytest.mark.asyncio
async def test_create_whatsapp_tool_enforces_single_active_tool_per_org():
    user = MagicMock()
    user.id = 1
    user.provider_id = "provider_1"
    user.selected_organization_id = 42

    request = CreateToolRequest(
        name="Send WhatsApp",
        category="whatsapp",
        definition={
            "schema_version": 1,
            "type": "whatsapp",
            "config": {
                "execution_mode": "async",
                "templates": [],
            },
        },
    )

    # 1. When an active whatsapp tool already exists, creation must be refused
    with patch(
        "api.services.tool_management.db_client.get_tools_for_organization",
        AsyncMock(return_value=[MagicMock(id=99, category="whatsapp")]),
    ):
        with pytest.raises(ToolManagementError) as exc_info:
            await create_tool_for_user(request, user)
        assert exc_info.value.error_code == "whatsapp_tool_already_exists"
        assert "A WhatsApp Messaging tool already exists" in exc_info.value.message

    # 2. When no WhatsApp telephony configuration exists, creation must be refused
    with (
        patch(
            "api.services.tool_management.db_client.get_tools_for_organization",
            AsyncMock(return_value=[]),
        ),
        patch(
            "api.services.tool_management.db_client.list_telephony_configurations_by_provider",
            AsyncMock(return_value=[]),
        ),
    ):
        with pytest.raises(ToolManagementError) as exc_info:
            await create_tool_for_user(request, user)
        assert exc_info.value.error_code == "whatsapp_telephony_not_configured"
        assert (
            "WhatsApp is not configured in Telephony settings" in exc_info.value.message
        )

    # 3. When WhatsApp telephony configuration exists, creation proceeds
    now = datetime.now(UTC)
    mock_created_tool = SimpleNamespace(
        id=100,
        tool_uuid="tool-uuid-100",
        name="Send WhatsApp",
        description=None,
        category="whatsapp",
        icon="message-square",
        icon_color="#25D366",
        status="active",
        definition=request.definition.model_dump(),
        created_at=now,
        updated_at=now,
        created_by_user=None,
    )
    with (
        patch(
            "api.services.tool_management.db_client.get_tools_for_organization",
            AsyncMock(return_value=[]),
        ),
        patch(
            "api.services.tool_management.db_client.list_telephony_configurations_by_provider",
            AsyncMock(return_value=[MagicMock(id=1)]),
        ),
        patch(
            "api.services.tool_management.db_client.create_tool",
            AsyncMock(return_value=mock_created_tool),
        ),
        patch("api.services.tool_management.capture_tenant_event"),
    ):
        tool_resp = await create_tool_for_user(request, user)
        assert tool_resp.category == "whatsapp"
        assert tool_resp.tool_uuid == "tool-uuid-100"


@pytest.mark.asyncio
async def test_unarchive_whatsapp_tool_enforces_single_active_tool_per_org():
    user = MagicMock()
    user.id = 1
    user.selected_organization_id = 42

    archived_wa_tool = MagicMock(
        id=88,
        category="whatsapp",
        tool_uuid="archived-wa",
        definition={"type": "whatsapp", "config": {}},
    )

    # 1. When another active whatsapp tool already exists, unarchive is refused
    with (
        patch(
            "api.services.tool_management.db_client.get_tool_by_uuid",
            AsyncMock(return_value=archived_wa_tool),
        ),
        patch(
            "api.services.tool_management.db_client.get_tools_for_organization",
            AsyncMock(return_value=[MagicMock(id=99, category="whatsapp")]),
        ),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await unarchive_tool("archived-wa", user)
        assert exc_info.value.status_code == 400
        assert (
            "An active WhatsApp Messaging tool already exists" in exc_info.value.detail
        )

    # 2. When WhatsApp telephony configuration is deleted/missing, unarchive is refused
    with (
        patch(
            "api.services.tool_management.db_client.get_tool_by_uuid",
            AsyncMock(return_value=archived_wa_tool),
        ),
        patch(
            "api.services.tool_management.db_client.get_tools_for_organization",
            AsyncMock(return_value=[]),
        ),
        patch(
            "api.services.tool_management.db_client.list_telephony_configurations_by_provider",
            AsyncMock(return_value=[]),
        ),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await unarchive_tool("archived-wa", user)
        assert exc_info.value.status_code == 400
        assert (
            "Cannot unarchive WhatsApp tool because WhatsApp is not configured in Telephony settings"
            in exc_info.value.detail
        )

    # 3. When telephony config exists and no active whatsapp tool exists, unarchive succeeds
    now = datetime.now(UTC)
    unarchived_tool = SimpleNamespace(
        id=88,
        tool_uuid="archived-wa",
        name="Restored WA",
        description=None,
        category="whatsapp",
        icon="message-square",
        icon_color="#25D366",
        status="active",
        definition={"type": "whatsapp", "config": {}},
        created_at=now,
        updated_at=now,
        created_by_user=None,
    )
    with (
        patch(
            "api.services.tool_management.db_client.get_tool_by_uuid",
            AsyncMock(return_value=archived_wa_tool),
        ),
        patch(
            "api.services.tool_management.db_client.get_tools_for_organization",
            AsyncMock(return_value=[]),
        ),
        patch(
            "api.services.tool_management.db_client.list_telephony_configurations_by_provider",
            AsyncMock(return_value=[MagicMock(id=1)]),
        ),
        patch(
            "api.services.tool_management.db_client.unarchive_tool",
            AsyncMock(return_value=unarchived_tool),
        ),
    ):
        res = await unarchive_tool("archived-wa", user)
        assert res.tool_uuid == "archived-wa"


@pytest.mark.asyncio
async def test_delete_telephony_configuration_blocks_when_active_whatsapp_tool_exists():
    from api.db.telephony_configuration_client import (
        TelephonyConfigurationClient,
        TelephonyConfigurationInUseError,
    )

    with patch("api.db.base_client.create_async_engine"):
        client = TelephonyConfigurationClient()

    mock_row = MagicMock()
    mock_row.id = 55
    mock_row.provider = "whatsapp"
    mock_row.organization_id = 10

    # 1. When an active WhatsApp tool exists, deletion must raise TelephonyConfigurationInUseError
    mock_session = AsyncMock()
    mock_session.get = AsyncMock(return_value=mock_row)
    mock_session.scalar = AsyncMock(return_value=False)

    mock_campaign_result = MagicMock()
    mock_campaign_result.first = MagicMock(return_value=None)

    mock_active_tool = MagicMock()
    mock_active_tool.name = "Send WhatsApp Message"
    mock_active_tool.definition = {"config": {"telephony_configuration_id": 55}}

    mock_tool_result = MagicMock()
    mock_tool_result.scalars.return_value.all.return_value = [mock_active_tool]

    mock_session.execute = AsyncMock(
        side_effect=[mock_campaign_result, mock_tool_result]
    )

    with patch.object(client, "async_session", return_value=mock_session):
        mock_session.__aenter__.return_value = mock_session
        with pytest.raises(TelephonyConfigurationInUseError) as exc_info:
            await client.delete_telephony_configuration(55, 10)
        assert (
            "Telephony configuration is in use by active tool 'Send WhatsApp Message'"
            in str(exc_info.value)
        )
        assert "Please archive or delete the tool first" in str(exc_info.value)

    # 2. When active WhatsApp tool has no pinned telephony_configuration_id (None), deletion must also be blocked
    mock_unpinned_tool = MagicMock()
    mock_unpinned_tool.name = "Unpinned WhatsApp Tool"
    mock_unpinned_tool.definition = {"config": {}}

    mock_unpinned_result = MagicMock()
    mock_unpinned_result.scalars.return_value.all.return_value = [mock_unpinned_tool]
    mock_session.execute = AsyncMock(
        side_effect=[mock_campaign_result, mock_unpinned_result]
    )

    with patch.object(client, "async_session", return_value=mock_session):
        mock_session.__aenter__.return_value = mock_session
        with pytest.raises(TelephonyConfigurationInUseError) as exc_info:
            await client.delete_telephony_configuration(55, 10)
        assert (
            "Telephony configuration is in use by active tool 'Unpinned WhatsApp Tool'"
            in str(exc_info.value)
        )

    # 3. When no active WhatsApp tool exists, deletion proceeds
    mock_tool_result_empty = MagicMock()
    mock_tool_result_empty.scalars.return_value.all.return_value = []

    mock_session.execute = AsyncMock(
        side_effect=[mock_campaign_result, mock_tool_result_empty]
    )
    mock_session.delete = AsyncMock()
    mock_session.commit = AsyncMock()

    with patch.object(client, "async_session", return_value=mock_session):
        mock_session.__aenter__.return_value = mock_session
        deleted = await client.delete_telephony_configuration(55, 10)
        assert deleted is True
        mock_session.delete.assert_awaited_with(mock_row)
        mock_session.commit.assert_awaited()


@pytest.mark.asyncio
async def test_execute_whatsapp_tool_static_and_context_fallback_to_llm():
    config = {
        "execution_mode": "sync",
        "telephony_configuration_id": 42,
        "templates": [
            {
                "id": "order_temp",
                "name": "Order Notice",
                "template_name": "order_notice",
                "language_code": "en_US",
                "variable_mappings": [
                    {
                        "index": 1,
                        "name": "store_name",
                        "source": "literal",
                        "value": "Jasper's Market",
                    },
                    {
                        "index": 2,
                        "name": "customer_name",
                        "source": "context",
                        "value": "{{initial_context.lead_name}}",
                    },
                    {
                        "index": 3,
                        "name": "delivery_time",
                        "source": "llm",
                        "value": "Delivery window",
                    },
                ],
            }
        ],
    }
    tool = MockTool("WhatsApp Orders", config)
    mock_provider = AsyncMock()
    mock_provider.send_template_message = AsyncMock(return_value={"id": "msg_xyz"})

    # Case 1: When lead_name IS in context, context is used, static is taken from config without LLM
    with patch(
        "api.services.workflow.tools.whatsapp_tool.get_telephony_provider_by_id",
        return_value=mock_provider,
    ):
        result = await execute_whatsapp_tool(
            tool=tool,
            arguments={
                "delivery_time": "Tomorrow 5pm",
                "recipient_phone_number": "15551234567",
            },
            call_context_vars={"lead_name": "Alice in Context"},
            organization_id=1,
        )
        assert result["status"] == "delivered"
        mock_provider.send_template_message.assert_awaited_with(
            to_number="15551234567",
            template_name="order_notice",
            language_code="en_US",
            parameters=["Jasper's Market", "Alice in Context", "Tomorrow 5pm"],
            from_phone_number_id=None,
        )

    # Case 2: When lead_name is NOT in context (e.g. None), it falls back to the LLM argument
    with patch(
        "api.services.workflow.tools.whatsapp_tool.get_telephony_provider_by_id",
        return_value=mock_provider,
    ):
        result = await execute_whatsapp_tool(
            tool=tool,
            arguments={
                "customer_name": "Bob (from LLM fallback)",
                "delivery_time": "Friday 6pm",
                "recipient_phone_number": "15551234567",
            },
            call_context_vars={},
            organization_id=1,
        )
        assert result["status"] == "delivered"
        mock_provider.send_template_message.assert_awaited_with(
            to_number="15551234567",
            template_name="order_notice",
            language_code="en_US",
            parameters=["Jasper's Market", "Bob (from LLM fallback)", "Friday 6pm"],
            from_phone_number_id=None,
        )


@pytest.mark.asyncio
async def test_execute_whatsapp_tool_fallback_values_for_context_and_lead_phone():
    config = {
        "execution_mode": "sync",
        "telephony_configuration_id": 42,
        "fallback_recipient_phone_number": "+15558889999",
        "templates": [
            {
                "id": "promo_temp",
                "name": "Promo Notice",
                "template_name": "promo_notice",
                "language_code": "en_US",
                "variable_mappings": [
                    {
                        "index": 1,
                        "name": "customer_name",
                        "source": "context",
                        "value": "{{initial_context.lead_name}}",
                        "fallback_value": "Valued Customer",
                    },
                    {
                        "index": 2,
                        "name": "customer_phone",
                        "source": "lead_phone",
                        "fallback_value": "your registered phone",
                    },
                    {
                        "index": 3,
                        "name": "promo_code",
                        "source": "literal",
                        "value": "PROMO-2026",
                    },
                ],
            }
        ],
    }
    tool = MockTool("WhatsApp Promo", config)
    mock_provider = AsyncMock()
    mock_provider.send_template_message = AsyncMock(return_value={"id": "msg_promo_1"})

    # Case 1: Browser test / missing context -> uses fallback_recipient_phone_number and variable fallback_value
    with patch(
        "api.services.workflow.tools.whatsapp_tool.get_telephony_provider_by_id",
        return_value=mock_provider,
    ):
        result = await execute_whatsapp_tool(
            tool=tool,
            arguments={},
            call_context_vars={},
            organization_id=1,
        )
        assert result["status"] == "delivered"
        mock_provider.send_template_message.assert_awaited_with(
            to_number="15558889999",
            template_name="promo_notice",
            language_code="en_US",
            parameters=["Valued Customer", "your registered phone", "PROMO-2026"],
            from_phone_number_id=None,
        )

    # Case 2: Inbound call with caller_number and lead_name in context -> uses caller_number
    with patch(
        "api.services.workflow.tools.whatsapp_tool.get_telephony_provider_by_id",
        return_value=mock_provider,
    ):
        result = await execute_whatsapp_tool(
            tool=tool,
            arguments={},
            call_context_vars={
                "direction": "inbound",
                "caller_number": "+15553334444",
                "lead_name": "Sarah Connor",
            },
            organization_id=1,
        )
        assert result["status"] == "delivered"
        mock_provider.send_template_message.assert_awaited_with(
            to_number="15553334444",
            template_name="promo_notice",
            language_code="en_US",
            parameters=["Sarah Connor", "15553334444", "PROMO-2026"],
            from_phone_number_id=None,
        )

    # Case 3: When lead_phone has no fallback_val and no caller in context, uses clean_recipient
    config_no_phone_fb = {
        "execution_mode": "sync",
        "telephony_configuration_id": 42,
        "fallback_recipient_phone_number": "+15558889999",
        "templates": [
            {
                "id": "promo_temp",
                "name": "Promo Notice",
                "template_name": "promo_notice",
                "language_code": "en_US",
                "variable_mappings": [
                    {
                        "index": 1,
                        "name": "customer_phone",
                        "source": "lead_phone",
                        "fallback_value": None,
                    },
                ],
            }
        ],
    }
    tool_no_phone_fb = MockTool("WhatsApp Promo No FB", config_no_phone_fb)
    with patch(
        "api.services.workflow.tools.whatsapp_tool.get_telephony_provider_by_id",
        return_value=mock_provider,
    ):
        result = await execute_whatsapp_tool(
            tool=tool_no_phone_fb,
            arguments={},
            call_context_vars={},
            organization_id=1,
        )
        assert result["status"] == "delivered"
        mock_provider.send_template_message.assert_awaited_with(
            to_number="15558889999",
            template_name="promo_notice",
            language_code="en_US",
            parameters=["15558889999"],
            from_phone_number_id=None,
        )


def test_whatsapp_tool_schema_omits_context_vars_with_configured_fallback():
    from api.services.workflow.tools.custom_tool import tool_to_function_schema

    tool = MockTool(
        "WhatsApp Tool",
        {
            "templates": [
                {
                    "id": "1",
                    "name": "Template 1",
                    "template_name": "tpl_1",
                    "variable_mappings": [
                        {
                            "index": 1,
                            "name": "customer_name",
                            "source": "context",
                            "value": "{{initial_context.lead_name}}",
                            "fallback_value": "Valued Customer",
                        },
                        {
                            "index": 2,
                            "name": "booking_date",
                            "source": "llm",
                            "value": "Booking date",
                        },
                    ],
                }
            ]
        },
    )
    schema = tool_to_function_schema(tool)
    parameters = schema["function"]["parameters"]["properties"]

    # customer_name has a configured fallback_value, so it shouldn't clutter the LLM parameters schema
    assert "customer_name" not in parameters
    # booking_date is LLM sourced, so it must be present
    assert "booking_date" in parameters


@pytest.mark.asyncio
async def test_execute_whatsapp_tool_lead_phone_respects_call_direction():
    from api.services.workflow.tools.whatsapp_tool import execute_whatsapp_tool

    config = {
        "execution_mode": "sync",
        "telephony_configuration_id": 42,
        "templates": [
            {
                "id": "tpl1",
                "name": "Notice",
                "template_name": "lead_notice",
                "language_code": "en_US",
                "variable_mappings": [
                    {
                        "index": 1,
                        "name": "customer_phone",
                        "source": "lead_phone",
                    }
                ],
            }
        ],
    }
    tool = MockTool("WhatsApp Tool", config)
    mock_provider = AsyncMock()
    mock_provider.send_template_message = AsyncMock(return_value={"id": "msg_123"})

    # 1. Outbound call: lead_phone must be called_number, NOT caller_number (which is the business)
    context_outbound = {
        "call_direction": "outbound",
        "caller_number": "+15550001111",  # Business caller ID
        "called_number": "+15559992222",  # Customer/lead
    }
    with patch(
        "api.services.workflow.tools.whatsapp_tool.get_telephony_provider_by_id",
        AsyncMock(return_value=mock_provider),
    ):
        res = await execute_whatsapp_tool(
            tool=tool,
            arguments={},
            call_context_vars=context_outbound,
            organization_id=10,
        )
        assert res["status"] == "delivered"
        mock_provider.send_template_message.assert_awaited_with(
            to_number="15559992222",
            template_name="lead_notice",
            language_code="en_US",
            parameters=["15559992222"],
            from_phone_number_id=None,
        )

    # 2. Inbound call: lead_phone must be caller_number
    context_inbound = {
        "call_direction": "inbound",
        "caller_number": "+15553334444",  # Customer
        "called_number": "+15550001111",  # Business DID
    }
    with patch(
        "api.services.workflow.tools.whatsapp_tool.get_telephony_provider_by_id",
        AsyncMock(return_value=mock_provider),
    ):
        res = await execute_whatsapp_tool(
            tool=tool,
            arguments={},
            call_context_vars=context_inbound,
            organization_id=10,
        )
        assert res["status"] == "delivered"
        mock_provider.send_template_message.assert_awaited_with(
            to_number="15553334444",
            template_name="lead_notice",
            language_code="en_US",
            parameters=["15553334444"],
            from_phone_number_id=None,
        )


def test_whatsapp_variable_mappings_reject_duplicate_names():
    from pydantic import ValidationError

    from api.schemas.tool import WhatsAppTemplateConfig

    with pytest.raises(ValidationError) as exc_info:
        WhatsAppTemplateConfig(
            id="1",
            name="Template 1",
            template_name="tpl_1",
            language_code="en_US",
            variable_mappings=[
                {"index": 1, "name": "order_id", "source": "llm"},
                {"index": 2, "name": "order_id", "source": "llm"},
            ],
        )
    assert "Duplicate variable mapping names are not allowed" in str(exc_info.value)


@pytest.mark.asyncio
async def test_validate_tool_references_auto_populates_whatsapp_telephony_id():
    from api.services.tool_management import validate_tool_references

    mock_cfg = MagicMock()
    mock_cfg.id = 77

    definition = {
        "type": "whatsapp",
        "config": {},
    }

    with patch(
        "api.services.tool_management.db_client.list_telephony_configurations_by_provider",
        AsyncMock(return_value=[mock_cfg]),
    ):
        await validate_tool_references(definition, organization_id=10)

    assert definition["config"]["telephony_configuration_id"] == 77


@pytest.mark.asyncio
async def test_validate_tool_references_picks_deterministic_default_with_multiple_configs():
    from api.services.tool_management import validate_tool_references

    cfg1 = MagicMock()
    cfg1.id = 101
    cfg1.is_default_outbound = False

    cfg2 = MagicMock()
    cfg2.id = 55
    cfg2.is_default_outbound = True

    cfg3 = MagicMock()
    cfg3.id = 20
    cfg3.is_default_outbound = False

    definition = {"type": "whatsapp", "config": {}}

    # When cfg2 is marked default outbound, it must be preferred regardless of ordering
    with patch(
        "api.services.tool_management.db_client.list_telephony_configurations_by_provider",
        AsyncMock(return_value=[cfg1, cfg2, cfg3]),
    ):
        await validate_tool_references(definition, organization_id=10)
    assert definition["config"]["telephony_configuration_id"] == 55

    # When no config is marked default outbound, lowest id must be chosen deterministically
    definition_no_default = {"type": "whatsapp", "config": {}}
    with patch(
        "api.services.tool_management.db_client.list_telephony_configurations_by_provider",
        AsyncMock(return_value=[cfg1, cfg3]),
    ):
        await validate_tool_references(definition_no_default, organization_id=10)
    assert definition_no_default["config"]["telephony_configuration_id"] == 20


@pytest.mark.asyncio
async def test_execute_whatsapp_tool_outbound_with_only_to_aligns_recipient_and_lead_phone():
    from api.services.workflow.tools.whatsapp_tool import execute_whatsapp_tool

    config = {
        "execution_mode": "sync",
        "telephony_configuration_id": 42,
        "templates": [
            {
                "id": "tpl_to",
                "name": "To Notice",
                "template_name": "to_notice",
                "language_code": "en_US",
                "variable_mappings": [
                    {
                        "index": 1,
                        "name": "customer_phone",
                        "source": "lead_phone",
                    }
                ],
            }
        ],
    }
    tool = MockTool("WhatsApp To Tool", config)
    mock_provider = AsyncMock()
    mock_provider.send_template_message = AsyncMock(return_value={"id": "msg_999"})

    # Context contains ONLY 'to' for customer destination
    context_outbound_to = {
        "call_direction": "outbound",
        "caller_number": "+15550001111",  # Business caller ID
        "to": "+15558883333",  # Destination lead phone
    }
    with patch(
        "api.services.workflow.tools.whatsapp_tool.get_telephony_provider_by_id",
        AsyncMock(return_value=mock_provider),
    ):
        res = await execute_whatsapp_tool(
            tool=tool,
            arguments={},
            call_context_vars=context_outbound_to,
            organization_id=10,
        )
        assert res["status"] == "delivered"
        mock_provider.send_template_message.assert_awaited_with(
            to_number="15558883333",
            template_name="to_notice",
            language_code="en_US",
            parameters=["15558883333"],
            from_phone_number_id=None,
        )


@pytest.mark.asyncio
async def test_execute_whatsapp_tool_ordinary_variable_does_not_fall_back_to_param_prefixed_alias():
    from api.services.workflow.tools.whatsapp_tool import execute_whatsapp_tool

    config = {
        "execution_mode": "sync",
        "telephony_configuration_id": 42,
        "templates": [
            {
                "id": "tpl_ord",
                "name": "Order Notice",
                "template_name": "order_notice",
                "language_code": "en_US",
                "variable_mappings": [
                    {
                        "index": 1,
                        "name": "order_id",
                        "source": "llm",
                    }
                ],
            }
        ],
    }
    tool = MockTool("WhatsApp Tool", config)
    mock_provider = AsyncMock()

    # Model supplies only 'param_order_id', but the variable is ordinary 'order_id'
    # It must NOT read 'param_order_id' as the value for 'order_id'
    arguments = {"param_order_id": "MISMATCHED_ORDER_123"}
    context = {"called_number": "+15559998888", "call_direction": "outbound"}

    with patch(
        "api.services.workflow.tools.whatsapp_tool.get_telephony_provider_by_id",
        AsyncMock(return_value=mock_provider),
    ):
        res = await execute_whatsapp_tool(
            tool=tool,
            arguments=arguments,
            call_context_vars=context,
            organization_id=10,
        )
        assert res["status"] == "error"
        assert "Missing required parameter 'order_id'" in res["error"]
        mock_provider.send_template_message.assert_not_called()


@pytest.mark.asyncio
async def test_execute_whatsapp_tool_exact_id_precedence_over_array_index_and_display_name():
    """Exact template IDs across all templates take precedence over 1-based index or display name aliases."""
    config = {
        "execution_mode": "sync",
        "templates": [
            {
                "id": "order_status",
                "name": "Order Status Check",
                "template_name": "order_status_v1",
            },
            {
                "id": "1",
                "name": "Welcome Notice",
                "template_name": "welcome_template_v2",
            },
        ],
    }
    tool = MockTool("WhatsApp Precedence Tool", config)
    mock_provider = AsyncMock()
    mock_provider.send_template_message = AsyncMock(
        return_value={"messages": [{"id": "wamid.EXACT_ID_1"}]}
    )
    context = {"called_number": "+15551234567", "call_direction": "outbound"}

    with (
        patch(
            "api.services.workflow.tools.whatsapp_tool.db_client.list_telephony_configurations_by_provider",
            AsyncMock(return_value=[MagicMock(id=1)]),
        ),
        patch(
            "api.services.workflow.tools.whatsapp_tool.get_telephony_provider_by_id",
            AsyncMock(return_value=mock_provider),
        ),
    ):
        # Requesting template_id="1" must match the second template whose exact id is "1",
        # NOT the first template at 1-based index 1.
        res = await execute_whatsapp_tool(
            tool=tool,
            arguments={"template_id": "1"},
            call_context_vars=context,
            organization_id=1,
        )
        assert res["status"] == "delivered"
        mock_provider.send_template_message.assert_awaited_once_with(
            to_number="15551234567",
            template_name="welcome_template_v2",
            language_code="en_US",
            parameters=[],
            from_phone_number_id=None,
        )


@pytest.mark.asyncio
async def test_execute_whatsapp_tool_configured_id_precedence_over_template_name():
    """Configured 'id' across all templates takes precedence over an earlier template's 'template_name'."""
    config = {
        "execution_mode": "sync",
        "templates": [
            {
                "id": "promo_1",
                "name": "Promo Offer",
                "template_name": "welcome_notice",
            },
            {
                "id": "welcome_notice",
                "name": "Welcome Notice Actual",
                "template_name": "actual_welcome_template",
            },
        ],
    }
    tool = MockTool("WhatsApp ID Precedence Tool", config)
    mock_provider = AsyncMock()
    mock_provider.send_template_message = AsyncMock(
        return_value={"messages": [{"id": "wamid.ID_PRECEDENCE"}]}
    )
    context = {"called_number": "+15551234567", "call_direction": "outbound"}

    with (
        patch(
            "api.services.workflow.tools.whatsapp_tool.db_client.list_telephony_configurations_by_provider",
            AsyncMock(return_value=[MagicMock(id=1)]),
        ),
        patch(
            "api.services.workflow.tools.whatsapp_tool.get_telephony_provider_by_id",
            AsyncMock(return_value=mock_provider),
        ),
    ):
        # Requesting "welcome_notice" matches template 2 whose id is "welcome_notice",
        # NOT template 1 whose template_name is "welcome_notice".
        res = await execute_whatsapp_tool(
            tool=tool,
            arguments={"template_id": "welcome_notice"},
            call_context_vars=context,
            organization_id=1,
        )
        assert res["status"] == "delivered"
        mock_provider.send_template_message.assert_awaited_once_with(
            to_number="15551234567",
            template_name="actual_welcome_template",
            language_code="en_US",
            parameters=[],
            from_phone_number_id=None,
        )


@pytest.mark.asyncio
async def test_execute_whatsapp_tool_unknown_template_selection_returns_error():
    """Requesting an unknown template_id returns a clear error instead of silently defaulting to the first template."""
    config = {
        "execution_mode": "sync",
        "templates": [
            {
                "id": "order_status",
                "name": "Order Status",
                "template_name": "order_status_v1",
            },
            {
                "id": "shipping_update",
                "name": "Shipping Update",
                "template_name": "shipping_update_v1",
            },
        ],
    }
    tool = MockTool("WhatsApp Multi Tool", config)
    mock_provider = AsyncMock()
    context = {"called_number": "+15551234567", "call_direction": "outbound"}

    with (
        patch(
            "api.services.workflow.tools.whatsapp_tool.db_client.list_telephony_configurations_by_provider",
            AsyncMock(return_value=[MagicMock(id=1)]),
        ),
        patch(
            "api.services.workflow.tools.whatsapp_tool.get_telephony_provider_by_id",
            AsyncMock(return_value=mock_provider),
        ),
    ):
        res = await execute_whatsapp_tool(
            tool=tool,
            arguments={"template_id": "nonexistent_template"},
            call_context_vars=context,
            organization_id=1,
        )
        assert res["status"] == "error"
        assert (
            "Unknown WhatsApp template selection: 'nonexistent_template'"
            in res["error"]
        )
        mock_provider.send_template_message.assert_not_called()


@pytest.mark.asyncio
async def test_execute_whatsapp_tool_multiple_templates_missing_template_id_returns_error():
    """When multiple templates are configured and no template_id is passed, return an error."""
    config = {
        "execution_mode": "sync",
        "templates": [
            {
                "id": "welcome",
                "template_name": "welcome_v1",
            },
            {
                "id": "goodbye",
                "template_name": "goodbye_v1",
            },
        ],
    }
    tool = MockTool("WhatsApp Multi Tool", config)
    mock_provider = AsyncMock()
    context = {"called_number": "+15551234567", "call_direction": "outbound"}

    with (
        patch(
            "api.services.workflow.tools.whatsapp_tool.db_client.list_telephony_configurations_by_provider",
            AsyncMock(return_value=[MagicMock(id=1)]),
        ),
        patch(
            "api.services.workflow.tools.whatsapp_tool.get_telephony_provider_by_id",
            AsyncMock(return_value=mock_provider),
        ),
    ):
        res = await execute_whatsapp_tool(
            tool=tool,
            arguments={},
            call_context_vars=context,
            organization_id=1,
        )
        assert res["status"] == "error"
        assert (
            "Multiple WhatsApp templates are configured, but no 'template_id' was specified"
            in res["error"]
        )
        mock_provider.send_template_message.assert_not_called()


@pytest.mark.asyncio
async def test_execute_whatsapp_tool_null_template_id_cannot_match_none_string():
    """A template with template_id=None must not match a request for template_id='none'."""
    config = {
        "execution_mode": "sync",
        "templates": [
            {
                "id": "tpl_1",
                "name": "First Template",
                "template_name": "first_tpl",
                "template_id": None,
            },
            {
                "id": "tpl_2",
                "name": "Second Template",
                "template_name": "second_tpl",
                "template_id": None,
            },
        ],
    }
    tool = MockTool("WhatsApp Null Tool", config)
    mock_provider = AsyncMock()
    context = {"called_number": "+15551234567", "call_direction": "outbound"}

    with (
        patch(
            "api.services.workflow.tools.whatsapp_tool.db_client.list_telephony_configurations_by_provider",
            AsyncMock(return_value=[MagicMock(id=1)]),
        ),
        patch(
            "api.services.workflow.tools.whatsapp_tool.get_telephony_provider_by_id",
            AsyncMock(return_value=mock_provider),
        ),
    ):
        res = await execute_whatsapp_tool(
            tool=tool,
            arguments={"template_id": "none"},
            call_context_vars=context,
            organization_id=1,
        )
        assert res["status"] == "error"
        assert "Unknown WhatsApp template selection: 'none'" in res["error"]
        mock_provider.send_template_message.assert_not_called()
