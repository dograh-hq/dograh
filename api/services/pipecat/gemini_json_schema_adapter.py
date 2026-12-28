"""Dograh-specific Gemini adapter customizations."""

from typing import Any

from api.services.pipecat.tool_history import ToolHistoryAdapterMixin
from pipecat.adapters.llm.schemas.tools_schema import AdapterType, ToolsSchema
from pipecat.adapters.llm.services.gemini_adapter import GeminiLLMAdapter
from pipecat.adapters.llm.services.gemini_live_adapter import GeminiLiveLLMAdapter
from pipecat.services.settings import LLMSettings


class DograhGeminiJSONSchemaAdapter(ToolHistoryAdapterMixin, GeminiLLMAdapter):
    """Use Gemini's full JSON Schema tool parameter field.

    Pipecat's default Gemini adapter maps ``FunctionSchema.parameters`` into
    ``FunctionDeclaration.parameters``, which is backed by Google GenAI's
    stricter OpenAPI-style ``Schema`` model. MCP and imported tools may contain
    valid JSON Schema keywords such as ``const`` and ``not`` that are rejected
    by that model. ``parameters_json_schema`` is the Google GenAI field intended
    for full JSON Schema payloads.
    """

    signature_scope: str | None = None
    signature_settings: LLMSettings | None = None

    @property
    def id_for_llm_specific_messages(self) -> str:
        # Universal text/tool history can cross connections, opaque signatures
        # cannot. Pipecat filters messages by this ID and supplies its existing
        # placeholder signatures when importing another model's tool history.
        if self.signature_scope:
            model = self.signature_settings.model if self.signature_settings else ""
            return f"google/{self.signature_scope}/{model}"
        return super().id_for_llm_specific_messages

    def to_provider_tools_format(
        self, tools_schema: ToolsSchema
    ) -> list[dict[str, Any]]:
        functions_schema = tools_schema.standard_tools
        if functions_schema:
            formatted_functions = []
            for func in functions_schema:
                func_dict = func.to_default_dict()
                parameters = func_dict.pop("parameters")
                func_dict["parameters_json_schema"] = parameters
                formatted_functions.append(func_dict)
            formatted_standard_tools = [{"function_declarations": formatted_functions}]
        else:
            formatted_standard_tools = []

        custom_gemini_tools = []
        if tools_schema.custom_tools:
            custom_gemini_tools = tools_schema.custom_tools.get(AdapterType.GEMINI, [])

        return formatted_standard_tools + custom_gemini_tools


class DograhGeminiLiveJSONSchemaAdapter(
    GeminiLiveLLMAdapter, DograhGeminiJSONSchemaAdapter
):
    """Gemini Live adapter with the JSON Schema tool-parameter fix.

    Combines :class:`GeminiLiveLLMAdapter` (tool calls and results converted to
    text, which is all Gemini Live's API accepts when seeding a session) with
    the ``parameters_json_schema`` tool formatting above.
    """

    pass
