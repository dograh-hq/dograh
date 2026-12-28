from unittest.mock import patch

import pytest
from google.genai.types import GenerateContentConfig, LiveConnectConfig
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.adapters.llm.services.gemini_live_adapter import GeminiLiveLLMAdapter

from api.services.configuration.registry import ServiceProviders
from api.services.pipecat.gemini_json_schema_adapter import (
    DograhGeminiJSONSchemaAdapter,
    DograhGeminiLiveJSONSchemaAdapter,
)
from api.services.pipecat.realtime.gemini_live import DograhGeminiLiveLLMService
from api.services.pipecat.realtime.gemini_live_vertex import (
    DograhGeminiLiveVertexLLMService,
)
from api.services.pipecat.service_factory import (
    DograhGoogleLLMService,
    DograhGoogleVertexLLMService,
    create_llm_service_from_provider,
)


def test_gemini_tools_use_json_schema_parameters_for_external_schemas():
    function_schema = FunctionSchema(
        name="customer_lookup",
        description="Look up a customer by email.",
        properties={
            "customerEmail": {
                "description": "Customer email address",
                "anyOf": [
                    {"anyOf": [{"not": {}}]},
                    {"const": ""},
                ],
            },
            "metadata": {
                "type": "object",
                "additionalProperties": {"type": "string"},
            },
        },
        required=["customerEmail"],
    )

    tools = DograhGeminiJSONSchemaAdapter().to_provider_tools_format(
        ToolsSchema(standard_tools=[function_schema])
    )

    declaration = tools[0]["function_declarations"][0]
    assert "parameters" not in declaration
    assert (
        declaration["parameters_json_schema"]["properties"]["customerEmail"]["anyOf"][
            0
        ]["anyOf"][0]["not"]
        == {}
    )
    assert (
        declaration["parameters_json_schema"]["properties"]["customerEmail"]["anyOf"][
            1
        ]["const"]
        == ""
    )
    assert declaration["parameters_json_schema"]["properties"]["metadata"][
        "additionalProperties"
    ] == {"type": "string"}

    GenerateContentConfig(tools=tools)


def test_gemini_tools_use_json_schema_parameters_for_no_argument_tools():
    function_schema = FunctionSchema(
        name="refresh_context",
        description="Refresh the current context.",
        properties={},
        required=[],
    )

    tools = DograhGeminiJSONSchemaAdapter().to_provider_tools_format(
        ToolsSchema(standard_tools=[function_schema])
    )

    declaration = tools[0]["function_declarations"][0]
    assert "parameters" not in declaration
    assert declaration["parameters_json_schema"] == {
        "type": "object",
        "properties": {},
        "required": [],
    }

    GenerateContentConfig(tools=tools)


def test_google_service_classes_use_dograh_gemini_adapter_class():
    assert DograhGoogleLLMService.adapter_class is DograhGeminiJSONSchemaAdapter
    assert DograhGoogleVertexLLMService.adapter_class is DograhGeminiJSONSchemaAdapter


def test_google_llm_service_factory_uses_dograh_service_class():
    with patch(
        "api.services.pipecat.service_factory.DograhGoogleLLMService",
    ) as mock_service:
        result = create_llm_service_from_provider(
            provider=ServiceProviders.GOOGLE.value,
            model="gemini-3.5-flash",
            api_key="test-api-key",
        )

    assert result is mock_service.return_value
    assert mock_service.call_args.kwargs["api_key"] == "test-api-key"
    assert mock_service.call_args.kwargs["settings"].model == "gemini-3.5-flash"


def test_google_vertex_llm_service_factory_uses_dograh_service_class():
    with patch(
        "api.services.pipecat.service_factory.DograhGoogleVertexLLMService",
    ) as mock_service:
        result = create_llm_service_from_provider(
            provider=ServiceProviders.GOOGLE_VERTEX.value,
            model="gemini-2.5-pro",
            api_key=None,
            project_id="demo-project",
            location="us-central1",
            credentials='{"type":"service_account"}',
        )

    assert result is mock_service.return_value
    assert mock_service.call_args.kwargs["project_id"] == "demo-project"
    assert mock_service.call_args.kwargs["location"] == "us-central1"
    assert mock_service.call_args.kwargs["settings"].model == "gemini-2.5-pro"


def test_gemini_live_service_classes_use_dograh_gemini_adapter_class():
    assert DograhGeminiLiveLLMService.adapter_class is DograhGeminiLiveJSONSchemaAdapter
    # Vertex Live inherits adapter_class from DograhGeminiLiveLLMService via MRO.
    assert (
        DograhGeminiLiveVertexLLMService.adapter_class
        is DograhGeminiLiveJSONSchemaAdapter
    )
    # The Live adapter must keep upstream's tool-call-to-text conversion for
    # seeded contexts (GeminiLiveLLMAdapter) alongside the JSON Schema fix.
    assert issubclass(DograhGeminiLiveJSONSchemaAdapter, GeminiLiveLLMAdapter)
    assert issubclass(DograhGeminiLiveJSONSchemaAdapter, DograhGeminiJSONSchemaAdapter)
    assert (
        DograhGeminiLiveJSONSchemaAdapter.to_provider_tools_format
        is DograhGeminiJSONSchemaAdapter.to_provider_tools_format
    )


def test_vertex_live_inherits_dograh_node_transition_lifecycle():
    assert (
        DograhGeminiLiveVertexLLMService._requires_node_transition_context_aggregation
        is DograhGeminiLiveLLMService._requires_node_transition_context_aggregation
    )
    assert (
        DograhGeminiLiveVertexLLMService._run_or_defer_function_calls
        is DograhGeminiLiveLLMService._run_or_defer_function_calls
    )
    assert (
        DograhGeminiLiveVertexLLMService._reconnect_for_node_transition
        is DograhGeminiLiveLLMService._reconnect_for_node_transition
    )


def test_gemini_live_config_accepts_json_schema_tools():
    function_schema = FunctionSchema(
        name="customer_lookup",
        description="Look up a customer by email.",
        properties={
            "customerEmail": {
                "description": "Customer email address",
                "anyOf": [{"not": {}}, {"const": ""}],
            },
        },
        required=["customerEmail"],
    )

    tools = DograhGeminiJSONSchemaAdapter().to_provider_tools_format(
        ToolsSchema(standard_tools=[function_schema])
    )

    declaration = tools[0]["function_declarations"][0]
    assert "parameters" not in declaration
    assert "parameters_json_schema" in declaration

    # Gemini Live validates tools through LiveConnectConfig rather than
    # GenerateContentConfig; it must also accept the raw JSON Schema payload.
    LiveConnectConfig(tools=tools)


@pytest.mark.parametrize("same_connection", [False, True])
async def test_signature_scopes_preserve_own_history_and_import_foreign_tools(
    same_connection,
):
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.services.settings import LLMSettings

    own = DograhGeminiJSONSchemaAdapter()
    own.signature_scope = "primary-connection"
    own.signature_settings = LLMSettings(model="primary-model")
    backup = DograhGeminiJSONSchemaAdapter()
    backup.signature_scope = (
        own.signature_scope if same_connection else "backup-connection"
    )
    backup.signature_settings = LLMSettings(
        model="backup-model" if same_connection else "primary-model"
    )
    signature = own.create_llm_specific_message(
        {
            "type": "thought_signature",
            "signature": b"original-signature",
            "bookmark": {"function_call": "call-1"},
        }
    )
    messages = [
        {"role": "user", "content": "book"},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "book", "arguments": "{}"},
                }
            ],
        },
        signature,
        {"role": "tool", "tool_call_id": "call-1", "content": "Booked"},
    ]
    context = LLMContext(
        messages=messages,
        tools=[
            FunctionSchema(name="book", description="Book", properties={}, required=[])
        ],
    )
    assert signature in own.get_messages(context)
    assert signature not in backup.get_messages(context)
    original = (await own.get_llm_invocation_params(context))["messages"]
    imported = (await backup.get_llm_invocation_params(context))["messages"]
    assert any(
        part.thought_signature == b"original-signature"
        for message in original
        for part in message.parts or []
    )
    assert any(
        part.function_call
        and part.thought_signature == b"skip_thought_signature_validator"
        for message in imported
        for part in message.parts or []
    )
    context.set_tools([])
    retired = (await own.get_llm_invocation_params(context))["messages"]
    parts = [part for message in retired for part in message.parts or []]
    assert not any(
        part.function_call or part.function_response or part.thought_signature
        for part in parts
    )
    assert any("Booked" in (part.text or "") for part in parts)
    assert context.messages == messages
