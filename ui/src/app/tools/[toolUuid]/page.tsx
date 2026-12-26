"use client";

import { ArrowLeft, Code, ExternalLink, FlaskConical, Loader2, Save } from "lucide-react";
import { useParams, useRouter } from "next/navigation";
import { useCallback, useEffect, useState } from "react";

import {
    getToolApiV1ToolsToolUuidGet,
    getWorkflowsSummaryApiV1WorkflowSummaryGet,
    listRecordingsApiV1WorkflowRecordingsGet,
    updateToolApiV1ToolsToolUuidPut,
} from "@/client/sdk.gen";
import type {
    EndCallConfig,
    HttpApiToolDefinition,
    RecordingResponseSchema,
    ToolResponse,
    TransferAgentConfig,
    TransferCallConfig,
    UpdateToolRequest,
    WhatsAppTemplateConfig,
    WhatsAppToolConfig as WhatsAppToolConfigType,
} from "@/client/types.gen";
import {
    CredentialSelector,
    type HttpMethod,
    type KeyValueItem,
    type ParameterType,
    type PresetToolParameter,
    type ToolParameter,
    validateUrl,
} from "@/components/http";
import { PageShell } from "@/components/layout/PageShell";
import { loadToolMessages, serializeToolMessages, singleStartMessages, type ToolMessagesForm, validateToolMessages } from "@/components/tools/toolMessages";
import { ToolMessagesEditor } from "@/components/tools/ToolMessagesEditor";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import {
    Dialog,
    DialogContent,
    DialogDescription,
    DialogHeader,
    DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { TOOL_DOCUMENTATION_URLS } from "@/constants/documentation";
import { detailFromError } from "@/lib/apiError";
import { useAuth } from "@/lib/auth";

import {
    type ContextDestinationRuleRow,
    contextMappingToRuleRows,
    createContextDestinationRuleRow,
    createMcpDefinition,
    createTransferAgentDefinition,
    DEFAULT_END_CALL_REASON_DESCRIPTION,
    DEFAULT_TRANSFER_AGENT_MESSAGE,
    DEFAULT_TRANSFER_INTRODUCTION_PROMPT,
    type EndCallMessageType,
    getCategoryConfig,
    getToolTypeLabel,
    MCP_URL_PATTERN,
    renderToolIcon,
    ruleRowsToContextMappingRules,
    type ToolCategory,
    type TransferDestinationSource,
} from "../config";
import {
    buildHttpToolTestSnapshot,
    BuiltinToolConfig,
    EndCallToolConfig,
    HttpApiToolConfig,
    type HttpBodyFormat,
    HttpToolTestDialog,
    TransferAgentToolConfig,
    type TransferAgentWorkflowOption,
    TransferCallToolConfig,
    type TransferGreetingMode,
    WhatsAppToolConfig,
} from "./components";

function normalizeParameterType(value: string | null | undefined): ParameterType {
    switch (value) {
        case "number":
        case "boolean":
        case "object":
        case "array":
            return value;
        default:
            return "string";
    }
}

function headersToRows(headers: Record<string, string> | undefined | null): KeyValueItem[] {
    if (!headers) return [];
    return Object.entries(headers).map(([key, value]) => ({ key, value }));
}

export default function ToolDetailPage() {
    const { toolUuid } = useParams<{ toolUuid: string }>();
    const { user, getAccessToken, redirectToLogin, loading } = useAuth();
    const router = useRouter();

    const [tool, setTool] = useState<ToolResponse | null>(null);
    const [isLoading, setIsLoading] = useState(true);
    const [isSaving, setIsSaving] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const [saveSuccess, setSaveSuccess] = useState(false);
    const [showCodeDialog, setShowCodeDialog] = useState(false);
    const [showTestDialog, setShowTestDialog] = useState(false);
    const [savedHttpTestSnapshot, setSavedHttpTestSnapshot] = useState<string | null>(null);

    // Common form state
    const [name, setName] = useState("");
    const [description, setDescription] = useState("");

    // Shared form state
    const [customMessage, setCustomMessage] = useState("");

    // HTTP API form state
    const [httpMethod, setHttpMethod] = useState<HttpMethod>("POST");
    const [url, setUrl] = useState("");
    const [credentialUuid, setCredentialUuid] = useState("");
    const [headers, setHeaders] = useState<KeyValueItem[]>([]);
    const [parameters, setParameters] = useState<ToolParameter[]>([]);
    const [presetParameters, setPresetParameters] = useState<PresetToolParameter[]>([]);
    const [timeoutMs, setTimeoutMs] = useState(5000);
    const [bodyTemplateEnabled, setBodyTemplateEnabled] = useState(false);
    const [bodyTemplate, setBodyTemplate] = useState<Record<string, unknown> | null>(null);
    const [isBodyTemplateValid, setIsBodyTemplateValid] = useState(true);
    const [bodyFormat, setBodyFormat] = useState<HttpBodyFormat>("json");
    const bodyTemplateSupported = ["POST", "PUT", "PATCH"].includes(httpMethod);

    // End Call form state
    const [endCallMessageType, setEndCallMessageType] = useState<EndCallMessageType>("none");
    const [endCallReason, setEndCallReason] = useState(false);
    const [endCallReasonDescription, setEndCallReasonDescription] = useState("");
    const [audioRecordingId, setAudioRecordingId] = useState("");

    const handleEndCallReasonChange = (enabled: boolean) => {
        setEndCallReason(enabled);
        if (enabled && !endCallReasonDescription) {
            setEndCallReasonDescription(DEFAULT_END_CALL_REASON_DESCRIPTION);
        }
    };

    // Transfer To Agent form state
    const [transferAgentWorkflowId, setTransferAgentWorkflowId] = useState("");
    const [transferAgentMessage, setTransferAgentMessage] = useState(
        DEFAULT_TRANSFER_AGENT_MESSAGE,
    );
    const [transferAgentGreetingMode, setTransferAgentGreetingMode] =
        useState<TransferGreetingMode>("start_greeting");
    const [transferAgentIntroduction, setTransferAgentIntroduction] = useState("");
    const [agentOptions, setAgentOptions] = useState<TransferAgentWorkflowOption[]>([]);
    const [agentOptionsLoading, setAgentOptionsLoading] = useState(false);

    // Transfer Call form state
    const [transferDestinationSource, setTransferDestinationSource] =
        useState<TransferDestinationSource>("static");
    const [transferDestination, setTransferDestination] = useState("");
    const [transferMessageType, setTransferMessageType] = useState<EndCallMessageType>("none");
    const [transferTimeout, setTransferTimeout] = useState(30);
    const [transferCallDisposition, setTransferCallDisposition] = useState("");
    const [transferIntroductionEnabled, setTransferIntroductionEnabled] = useState(false);
    const [transferIntroductionPrompt, setTransferIntroductionPrompt] = useState(
        DEFAULT_TRANSFER_INTRODUCTION_PROMPT,
    );
    const [transferAudioRecordingId, setTransferAudioRecordingId] = useState("");
    const [transferResolverUrl, setTransferResolverUrl] = useState("");
    const [transferResolverCredentialUuid, setTransferResolverCredentialUuid] = useState("");
    const [transferResolverHeaders, setTransferResolverHeaders] = useState<KeyValueItem[]>([]);
    const [transferResolverTimeoutMs, setTransferResolverTimeoutMs] = useState(3000);
    const [transferResolverWaitMessage, setTransferResolverWaitMessage] = useState("");
    const [transferParameters, setTransferParameters] = useState<ToolParameter[]>([]);
    const [transferPresetParameters, setTransferPresetParameters] = useState<PresetToolParameter[]>([]);
    const [transferContextDestinationRules, setTransferContextDestinationRules] =
        useState<ContextDestinationRuleRow[]>([]);
    const [transferFallbackDestination, setTransferFallbackDestination] = useState("");

    const handleTransferDestinationSourceChange = (source: TransferDestinationSource) => {
        setTransferDestinationSource(source);
        // Start context routing with one editable rule instead of an empty tab.
        if (source === "context_mapping" && transferContextDestinationRules.length === 0) {
            setTransferContextDestinationRules([createContextDestinationRuleRow()]);
        }
    };

    const [messages, setMessages] = useState<ToolMessagesForm>({ start: null, delayed: [] });

    // MCP form state
    const [mcpUrl, setMcpUrl] = useState("");
    const [mcpCredentialUuid, setMcpCredentialUuid] = useState("");
    const [mcpToolsFilter, setMcpToolsFilter] = useState("");

    // WhatsApp form state
    const [whatsAppExecutionMode, setWhatsAppExecutionMode] = useState<"async" | "sync">("async");
    const [whatsAppTelephonyConfigId, setWhatsAppTelephonyConfigId] = useState<number | null>(null);
    const [whatsAppFallbackRecipientPhone, setWhatsAppFallbackRecipientPhone] = useState("");
    const [whatsAppTemplates, setWhatsAppTemplates] = useState<WhatsAppTemplateConfig[]>([]);

    // Org-level recordings for audio dropdowns
    const [recordings, setRecordings] = useState<RecordingResponseSchema[]>([]);

    // Redirect if not authenticated
    useEffect(() => {
        if (!loading && !user) {
            redirectToLogin();
        }
    }, [loading, user, redirectToLogin]);

    const fetchTool = useCallback(async () => {
        if (loading || !user || !toolUuid) return;

        try {
            setIsLoading(true);
            setError(null);
            const accessToken = await getAccessToken();

            const response = await getToolApiV1ToolsToolUuidGet({
                path: { tool_uuid: toolUuid },
                headers: {
                    Authorization: `Bearer ${accessToken}`,
                },
            });

            if (response.data) {
                setTool(response.data);
                populateFormFromTool(response.data);
            }
        } catch (err) {
            setError("Failed to fetch tool");
            console.error("Error fetching tool:", err);
        } finally {
            setIsLoading(false);
        }
    }, [loading, user, toolUuid, getAccessToken]);

    const populateFormFromTool = (tool: ToolResponse) => {
        setName(tool.name);
        setDescription(tool.description || "");

        const loadedMessages = loadToolMessages(tool.definition);
        setMessages(loadedMessages);
        const startMessage = loadedMessages.start?.variants[0];
        const messageType = startMessage ? (startMessage.type === "text" ? "custom" : "audio") : "none";
        const text = startMessage?.type === "text" ? startMessage.text : "";
        const recordingId = startMessage?.type === "audio" ? String(startMessage.recording_id) : "";
        setEndCallMessageType(messageType);
        setTransferMessageType(messageType);
        setCustomMessage(text);
        setAudioRecordingId(recordingId);
        setTransferAudioRecordingId(recordingId);
        setTransferAgentMessage(text);

        if (tool.category === "end_call") {
            // Populate end call specific fields
            const config = tool.definition?.config as EndCallConfig | undefined;
            if (config) {
                setEndCallReason(config.endCallReason ?? false);
                setEndCallReasonDescription(config.endCallReasonDescription || "");
            } else {
                setEndCallReason(false);
                setEndCallReasonDescription("");
            }
        } else if (tool.category === "transfer_call") {
            // Populate transfer call specific fields
            const config = tool.definition?.config as TransferCallConfig | undefined;
            if (config) {
                const resolver = config.resolver || undefined;
                setTransferDestinationSource(config.destination_source || (resolver ? "dynamic" : "static"));
                setTransferDestination(config.destination || "");
                setTransferTimeout(config.timeout ?? 30);
                setTransferCallDisposition(config.call_disposition || "");
                setTransferIntroductionEnabled(config.introduction_enabled ?? false);
                setTransferIntroductionPrompt(config.introduction_prompt || DEFAULT_TRANSFER_INTRODUCTION_PROMPT);
                setTransferResolverUrl(resolver?.url || "");
                setTransferResolverCredentialUuid(resolver?.credential_uuid || "");
                setTransferResolverHeaders(headersToRows(resolver?.headers));
                setTransferResolverTimeoutMs(resolver?.timeout_ms ?? 3000);
                setTransferResolverWaitMessage(resolver?.wait_message || "");
                setTransferParameters(
                    (resolver?.parameters || config.parameters || []).map((p) => ({
                        name: p.name || "",
                        type: normalizeParameterType(p.type),
                        description: p.description || "",
                        required: p.required ?? true,
                    })),
                );
                setTransferPresetParameters(
                    (resolver?.preset_parameters || []).map((p) => ({
                        name: p.name || "",
                        type: normalizeParameterType(p.type),
                        valueTemplate: p.value_template || "",
                        required: p.required ?? true,
                    })),
                );
                setTransferContextDestinationRules(
                    contextMappingToRuleRows(config.context_mapping)
                );
                setTransferFallbackDestination(
                    config.context_mapping?.fallback_destination || ""
                );
            } else {
                setTransferDestinationSource("static");
                setTransferDestination("");
                setTransferTimeout(30);
                setTransferCallDisposition("");
                setTransferIntroductionEnabled(false);
                setTransferIntroductionPrompt(DEFAULT_TRANSFER_INTRODUCTION_PROMPT);
                setTransferResolverUrl("");
                setTransferResolverCredentialUuid("");
                setTransferResolverHeaders([]);
                setTransferResolverTimeoutMs(3000);
                setTransferResolverWaitMessage("");
                setTransferParameters([]);
                setTransferPresetParameters([]);
                setTransferContextDestinationRules([]);
                setTransferFallbackDestination("");
            }
        } else if (tool.category === "transfer_agent") {
            const config = tool.definition?.config as TransferAgentConfig | undefined;
            setTransferAgentWorkflowId(
                config?.workflow_id ? String(config.workflow_id) : "",
            );
            setTransferAgentGreetingMode(config?.greeting_mode ?? "start_greeting");
            setTransferAgentIntroduction(config?.introduction ?? "");
        } else if (tool.category === "mcp") {
            // Populate MCP specific fields
            const config = tool.definition?.config as
                | { url?: string; credential_uuid?: string | null; tools_filter?: string[] }
                | undefined;
            if (config) {
                setMcpUrl(config.url || "");
                setMcpCredentialUuid(config.credential_uuid || "");
                setMcpToolsFilter(
                    Array.isArray(config.tools_filter)
                        ? config.tools_filter.join(", ")
                        : ""
                );
            } else {
                setMcpUrl("");
                setMcpCredentialUuid("");
                setMcpToolsFilter("");
            }
        } else if (tool.category === "whatsapp") {
            const config = tool.definition?.config as WhatsAppToolConfigType | undefined;
            if (config) {
                setWhatsAppExecutionMode((config.execution_mode as "async" | "sync") ?? "async");
                setWhatsAppTelephonyConfigId(config.telephony_configuration_id ?? null);
                setWhatsAppFallbackRecipientPhone(
                    config.fallback_recipient_phone_number ||
                    config.test_recipient_phone_number ||
                    ""
                );
                if (config.templates && config.templates.length > 0) {
                    setWhatsAppTemplates(config.templates);
                } else if ((config as Record<string, unknown>).template_name) {
                    const legacy = config as Record<string, unknown>;
                    setWhatsAppTemplates([
                        {
                            id: (legacy.template_name as string) || "default_template",
                            name: (legacy.template_name as string) || "Default Template",
                            description: "",
                            template_name: (legacy.template_name as string) || "",
                            template_id: (legacy.template_id as string) || null,
                            language_code: (legacy.language_code as string) || "en_US",
                            from_phone_number_id: (legacy.from_phone_number_id as string) || null,
                            variable_mappings: (legacy.variable_mappings as WhatsAppTemplateConfig["variable_mappings"]) ?? [],
                        },
                    ]);
                } else {
                    setWhatsAppTemplates([]);
                }
            } else {
                setWhatsAppExecutionMode("async");
                setWhatsAppTelephonyConfigId(null);
                setWhatsAppFallbackRecipientPhone("");
                setWhatsAppTemplates([]);
            }
        } else {
            // Populate HTTP API specific fields
            const config = tool.definition?.config as HttpApiToolDefinition["config"] | undefined;
            if (config) {
                const loadedHttpMethod = (config.method as HttpMethod) || "POST";
                const loadedUrl = config.url || "";
                const loadedCredentialUuid = config.credential_uuid || "";
                const loadedTimeoutMs = config.timeout_ms || 5000;
                const loadedBodyTemplate = config.body_template ?? null;
                const loadedBodyFormat = config.body_format ?? "json";
                setHttpMethod(loadedHttpMethod);
                setUrl(loadedUrl);
                setCredentialUuid(loadedCredentialUuid);
                setTimeoutMs(loadedTimeoutMs);
                setBodyTemplateEnabled(loadedBodyTemplate !== null);
                setBodyTemplate(loadedBodyTemplate);
                setIsBodyTemplateValid(true);
                setBodyFormat(loadedBodyFormat);

                // Convert headers object to array
                const loadedHeaders = config.headers
                    ? Object.entries(config.headers).map(([key, value]) => ({
                        key,
                        value: value as string,
                    }))
                    : [];
                setHeaders(loadedHeaders);

                // Load parameters
                let loadedParameters: ToolParameter[] = [];
                if (config.parameters && Array.isArray(config.parameters)) {
                    loadedParameters = config.parameters.map((p) => ({
                        name: p.name || "",
                        type: normalizeParameterType(p.type),
                        description: p.description || "",
                        required: p.required ?? true,
                    }));
                    setParameters(loadedParameters);
                } else {
                    setParameters([]);
                }

                let loadedPresetParameters: PresetToolParameter[] = [];
                if (config.preset_parameters && Array.isArray(config.preset_parameters)) {
                    loadedPresetParameters = config.preset_parameters.map((p) => ({
                        name: p.name || "",
                        type: normalizeParameterType(p.type),
                        valueTemplate: p.value_template || "",
                        required: p.required ?? true,
                    }));
                    setPresetParameters(loadedPresetParameters);
                } else {
                    setPresetParameters([]);
                }

                setSavedHttpTestSnapshot(
                    buildHttpToolTestSnapshot({
                        name: tool.name,
                        description: tool.description || "",
                        httpMethod: loadedHttpMethod,
                        url: loadedUrl,
                        credentialUuid: loadedCredentialUuid,
                        headers: loadedHeaders,
                        parameters: loadedParameters,
                        presetParameters: loadedPresetParameters,
                        bodyTemplateEnabled: loadedBodyTemplate !== null,
                        bodyTemplate: loadedBodyTemplate,
                        bodyFormat: loadedBodyFormat,
                        timeoutMs: loadedTimeoutMs,
                        messages: serializeToolMessages(loadedMessages),
                    })
                );
            }
        }
    };

    const fetchRecordings = useCallback(async () => {
        if (loading || !user) return;
        try {
            const response = await listRecordingsApiV1WorkflowRecordingsGet({
                query: {},
            });
            if (response.data) {
                setRecordings(response.data.recordings);
            }
        } catch {
            // Non-critical — dropdowns will show "No recordings available"
        }
    }, [loading, user]);

    const fetchAgentOptions = useCallback(async () => {
        if (loading || !user) return;
        setAgentOptionsLoading(true);
        try {
            const response = await getWorkflowsSummaryApiV1WorkflowSummaryGet({});
            // The generated client resolves rather than throws on a 4xx/5xx,
            // so the catch below only covers network failures.
            if (response.error || !response.data) {
                setAgentOptions([]);
                return;
            }
            setAgentOptions(
                response.data.map((workflow) => ({
                    id: workflow.id,
                    name: workflow.name,
                })),
            );
        } catch {
            // Left non-fatal: the picker shows no agents and saving is blocked
            // for want of a destination, which is the right outcome anyway.
            setAgentOptions([]);
        } finally {
            setAgentOptionsLoading(false);
        }
    }, [loading, user]);

    useEffect(() => {
        fetchTool();
        fetchRecordings();
    }, [fetchTool, fetchRecordings]);

    useEffect(() => {
        if (tool?.category === "transfer_agent") {
            fetchAgentOptions();
        }
    }, [tool?.category, fetchAgentOptions]);

    const handleSave = async () => {
        if (!tool) return;

        const normalizedTransferDestination = transferDestination.trim();

        // Validation based on tool type
        if (tool.category === "calculator") {
            // No validation needed for built-in tools
        } else if (tool.category === "transfer_agent") {
            if (!transferAgentWorkflowId) {
                setError("Choose the agent to transfer to");
                return;
            }
            if (
                transferAgentGreetingMode === "introduce_and_continue" &&
                !transferAgentIntroduction.trim()
            ) {
                setError("Enter what the destination agent should say when it picks up");
                return;
            }
        } else if (tool.category === "transfer_call") {
            if (transferDestinationSource === "static" && !normalizedTransferDestination) {
                setError("Please enter a transfer destination");
                return;
            }
            if (transferDestinationSource === "dynamic") {
                const resolverUrlValidation = validateUrl(transferResolverUrl);
                if (!resolverUrlValidation.valid) {
                    setError(resolverUrlValidation.error || "Invalid resolver URL");
                    return;
                }

                const invalidTransferParams = transferParameters.filter(
                    (p) => !p.name.trim() || !p.description.trim()
                );
                if (invalidTransferParams.length > 0) {
                    setError("All resolver arguments must have a name and description");
                    return;
                }
                const transferParamNames = transferParameters
                    .map((p) => p.name.trim())
                    .filter(Boolean);
                if (new Set(transferParamNames).size !== transferParamNames.length) {
                    setError("Resolver argument names must be unique");
                    return;
                }
                const invalidPresetTransferParams = transferPresetParameters.filter(
                    (p) => !p.name.trim() || !p.valueTemplate.trim()
                );
                if (invalidPresetTransferParams.length > 0) {
                    setError("All resolver preset parameters must have a name and a value");
                    return;
                }
                const transferPresetParamNames = transferPresetParameters
                    .map((p) => p.name.trim())
                    .filter(Boolean);
                if (new Set(transferPresetParamNames).size !== transferPresetParamNames.length) {
                    setError("Resolver preset parameter names must be unique");
                    return;
                }
            }
            if (transferDestinationSource === "context_mapping") {
                if (transferContextDestinationRules.length === 0) {
                    setError("Add at least one context routing rule");
                    return;
                }
                for (const [index, rule] of transferContextDestinationRules.entries()) {
                    const ruleLabel = `rule ${index + 1}`;
                    if (!rule.context_path.trim()) {
                        setError(`Please enter a context field for ${ruleLabel}`);
                        return;
                    }
                    if (
                        rule.routes.length === 0 ||
                        rule.routes.some(
                            (route) => !route.context_value.trim() || !route.destination.trim()
                        )
                    ) {
                        setError(
                            `Add at least one complete context value to destination mapping in ${ruleLabel}`
                        );
                        return;
                    }
                    const routeValues = rule.routes.map((route) =>
                        route.context_value.trim().toLocaleLowerCase()
                    );
                    if (new Set(routeValues).size !== routeValues.length) {
                        setError(`Destination mapping context values must be unique in ${ruleLabel}`);
                        return;
                    }
                }
            }
        } else if (tool.category === "mcp") {
            // Validate MCP server URL (must be http(s))
            if (!mcpUrl.trim()) {
                setError("Please enter the MCP server URL");
                return;
            }
            if (!MCP_URL_PATTERN.test(mcpUrl.trim())) {
                setError("MCP server URL must start with http:// or https://");
                return;
            }
        } else if (tool.category === "whatsapp") {
            if (whatsAppTemplates.length === 0) {
                setError("At least one WhatsApp template must be configured");
                return;
            }
            // Validate WhatsApp templates
            for (let i = 0; i < whatsAppTemplates.length; i++) {
                const tpl = whatsAppTemplates[i];
                if (!tpl.name?.trim()) {
                    setError(`Template #${i + 1} must have a name`);
                    return;
                }
                if (!tpl.template_name) {
                    setError(`Template #${i + 1} (${tpl.name}) must have an approved Meta template selected`);
                    return;
                }
                for (const v of tpl.variable_mappings || []) {
                    if (!v.name?.trim()) {
                        setError(`Template #${i + 1} (${tpl.name}): Variable {{${v.index}}} must have a parameter name`);
                        return;
                    }
                    if (v.source === "context" && !v.value?.trim()) {
                        setError(`Template #${i + 1} (${tpl.name}): Variable {{${v.index}}} requires a context path (e.g. {{initial_context.lead_name}})`);
                        return;
                    }
                    if ((v.source === "static" || v.source === "literal") && !v.value?.trim()) {
                        setError(`Template #${i + 1} (${tpl.name}): Variable {{${v.index}}} requires a fixed text value`);
                        return;
                    }
                }
            }
        } else if (tool.category === "http_api") {
            // Validate URL for HTTP API tools
            const urlValidation = validateUrl(url);
            if (!urlValidation.valid) {
                setError(urlValidation.error || "Invalid URL");
                return;
            }

            // Validate parameters have names
            const invalidParams = parameters.filter((p) => !p.name.trim());
            if (invalidParams.length > 0) {
                setError("All parameters must have a name");
                return;
            }
            const paramNames = parameters.map((p) => p.name.trim()).filter(Boolean);
            if (new Set(paramNames).size !== paramNames.length) {
                setError("Parameter names must be unique");
                return;
            }

            const invalidPresetParams = presetParameters.filter(
                (p) => !p.name.trim() || !p.valueTemplate.trim()
            );
            if (invalidPresetParams.length > 0) {
                setError("All preset parameters must have a name and a value");
                return;
            }
            if (
                bodyTemplateSupported &&
                bodyTemplateEnabled &&
                (!isBodyTemplateValid || bodyTemplate === null)
            ) {
                setError("Body template must be a valid JSON object");
                return;
            }
        }

        const controlMessages = tool.category === "end_call"
            ? singleStartMessages(endCallMessageType, customMessage, audioRecordingId)
            : tool.category === "transfer_call"
                ? singleStartMessages(transferMessageType, customMessage, transferAudioRecordingId)
                : singleStartMessages(transferAgentMessage.trim() ? "custom" : "none", transferAgentMessage.trim());
        const messageError = validateToolMessages(
            tool.category === "http_api" || tool.category === "mcp" ? messages : loadToolMessages({ messages: controlMessages })
        );
        if (messageError) { setError(messageError); return; }

        try {
            setIsSaving(true);
            setError(null);
            setSaveSuccess(false);
            const accessToken = await getAccessToken();

            let requestBody: UpdateToolRequest;

            if (tool.category === "calculator") {
                // Built-in tool - only name/description, no config
                requestBody = {
                    name,
                    description: description || undefined,
                    definition: {
                        schema_version: 1,
                        type: "calculator",
                    },
                };
            } else if (tool.category === "end_call") {
                // Build end call request body
                requestBody = {
                    name,
                    description: description || undefined,
                    definition: {
                        schema_version: 1,
                        type: "end_call",
                        messages: controlMessages,
                        config: {
                            endCallReason,
                            endCallReasonDescription: endCallReason ? endCallReasonDescription || undefined : undefined,
                        },
                    },
                };
            } else if (tool.category === "transfer_call") {
                const resolverHeadersObject: Record<string, string> = {};
                transferResolverHeaders.filter((h) => h.key && h.value).forEach((h) => {
                    resolverHeadersObject[h.key] = h.value;
                });

                const validTransferParameters = transferParameters.filter((p) => p.name.trim());
                const validTransferPresetParameters = transferPresetParameters.filter(
                    (p) => p.name.trim() && p.valueTemplate.trim()
                );

                const transferConfig: TransferCallConfig = {
                    destination_source: transferDestinationSource,
                    destination: transferDestinationSource === "static" ? normalizedTransferDestination : "",
                    timeout: transferTimeout,
                    call_disposition: transferCallDisposition.trim() || undefined,
                    introduction_enabled: transferIntroductionEnabled,
                    introduction_prompt: transferIntroductionPrompt.trim() || DEFAULT_TRANSFER_INTRODUCTION_PROMPT,
                    resolver: transferDestinationSource === "dynamic"
                        ? {
                            type: "http",
                            url: transferResolverUrl.trim(),
                            credential_uuid: transferResolverCredentialUuid || undefined,
                            headers:
                                Object.keys(resolverHeadersObject).length > 0
                                    ? resolverHeadersObject
                                    : undefined,
                            timeout_ms: transferResolverTimeoutMs,
                            wait_message: transferResolverWaitMessage.trim() || undefined,
                            parameters:
                                validTransferParameters.length > 0
                                    ? validTransferParameters.map((p) => ({
                                        name: p.name.trim(),
                                        type: p.type,
                                        description: p.description.trim(),
                                        required: p.required,
                                    }))
                                    : undefined,
                            preset_parameters:
                                validTransferPresetParameters.length > 0
                                    ? validTransferPresetParameters.map((p) => ({
                                        name: p.name.trim(),
                                        type: p.type,
                                        value_template: p.valueTemplate.trim(),
                                        required: p.required,
                                    }))
                                    : undefined,
                        }
                        : undefined,
                    context_mapping: transferDestinationSource === "context_mapping"
                        ? {
                            rules: ruleRowsToContextMappingRules(transferContextDestinationRules),
                            fallback_destination:
                                transferFallbackDestination.trim() || undefined,
                        }
                        : undefined,
                };
                // Build transfer call request body
                requestBody = {
                    name,
                    description: description || undefined,
                    definition: {
                        schema_version: 1,
                        type: "transfer_call",
                        messages: controlMessages,
                        config: transferConfig,
                    } as UpdateToolRequest["definition"],
                };
            } else if (tool.category === "mcp") {
                requestBody = {
                    name,
                    description: description || undefined,
                    definition: { ...createMcpDefinition(mcpUrl, mcpCredentialUuid, mcpToolsFilter), messages: serializeToolMessages(messages) },
                };
            } else if (tool.category === "transfer_agent") {
                requestBody = {
                    name,
                    description: description || undefined,
                    definition: createTransferAgentDefinition({
                        workflow_id: Number(transferAgentWorkflowId),
                        greeting_mode: transferAgentGreetingMode,
                        ...(transferAgentGreetingMode === "introduce_and_continue"
                            ? { introduction: transferAgentIntroduction.trim() }
                            : {}),
                    }, controlMessages),
                };
            } else if (tool.category === "whatsapp") {
                requestBody = {
                    name,
                    description: description || undefined,
                    definition: {
                        schema_version: 1,
                        type: "whatsapp",
                        messages: serializeToolMessages(messages),
                        config: {
                            execution_mode: whatsAppExecutionMode || "async",
                            telephony_configuration_id: whatsAppTelephonyConfigId || null,
                            fallback_recipient_phone_number: whatsAppFallbackRecipientPhone.trim() || null,
                            test_recipient_phone_number: whatsAppFallbackRecipientPhone.trim() || null,
                            templates: whatsAppTemplates,
                        },
                    } as UpdateToolRequest["definition"],
                };
            } else {
                // Build HTTP API request body
                const headersObject: Record<string, string> = {};
                headers.filter((h) => h.key && h.value).forEach((h) => {
                    headersObject[h.key] = h.value;
                });

                const validParameters = parameters.filter((p) => p.name.trim());
                const validPresetParameters = presetParameters.filter(
                    (p) => p.name.trim() && p.valueTemplate.trim()
                );

                requestBody = {
                    name,
                    description: description || undefined,
                    definition: {
                        schema_version: 1,
                        type: "http_api",
                        messages: serializeToolMessages(messages),
                        config: {
                            method: httpMethod,
                            url,
                            credential_uuid: credentialUuid || undefined,
                            headers:
                                Object.keys(headersObject).length > 0
                                    ? headersObject
                                    : undefined,
                            parameters:
                                validParameters.length > 0 ? validParameters : undefined,
                            preset_parameters:
                                validPresetParameters.length > 0
                                    ? validPresetParameters.map((p) => ({
                                        name: p.name,
                                        type: p.type,
                                        value_template: p.valueTemplate,
                                        required: p.required,
                                    }))
                                    : undefined,
                            body_template: bodyTemplateSupported && bodyTemplateEnabled
                                ? bodyTemplate || undefined
                                : undefined,
                            body_format: bodyFormat,
                            timeout_ms: timeoutMs,
                        },
                    },
                };
            }

            const response = await updateToolApiV1ToolsToolUuidPut({
                path: { tool_uuid: toolUuid },
                body: requestBody,
                headers: {
                    Authorization: `Bearer ${accessToken}`,
                },
            });

            if (response.error) {
                setError(detailFromError(response.error, "Failed to save tool"));
                return;
            }

            if (response.data) {
                setTool(response.data);
                setSaveSuccess(true);
                setTimeout(() => setSaveSuccess(false), 3000);
                if (tool.category === "http_api") {
                    setSavedHttpTestSnapshot(
                        buildHttpToolTestSnapshot({
                            name,
                            description,
                            httpMethod,
                            url,
                            credentialUuid,
                            headers,
                            parameters,
                            presetParameters,
                            bodyTemplateEnabled,
                            bodyTemplate,
                            bodyFormat,
                            timeoutMs,
                            messages: serializeToolMessages(messages),
                        })
                    );
                }
            }
        } catch (err) {
            setError("Failed to save tool");
            console.error("Error saving tool:", err);
        } finally {
            setIsSaving(false);
        }
    };

    const getCodeSnippet = () => {
        if (!tool) return "";

        const isFormBody = bodyTemplateSupported && bodyFormat === "form";
        const headersObj: Record<string, string> = {
            "Content-Type": isFormBody ? "application/x-www-form-urlencoded" : "application/json",
        };
        headers.filter((h) => h.key && h.value).forEach((h) => {
            // Form mode owns the Content-Type at runtime; mirror that here.
            if (isFormBody && h.key.toLowerCase() === "content-type") return;
            headersObj[h.key] = h.value;
        });

        // Build example body from parameters
        const exampleBody: Record<string, unknown> = {};
        parameters.forEach((p) => {
            if (p.type === "number") {
                exampleBody[p.name] = 0;
            } else if (p.type === "boolean") {
                exampleBody[p.name] = true;
            } else {
                exampleBody[p.name] = `<${p.name}>`;
            }
        });
        presetParameters.forEach((p) => {
            if (p.type === "number") {
                exampleBody[p.name] = p.valueTemplate || 0;
            } else if (p.type === "boolean") {
                exampleBody[p.name] = p.valueTemplate || true;
            } else {
                exampleBody[p.name] = p.valueTemplate || `<${p.name}>`;
            }
        });

        const requestBody = bodyTemplateEnabled && bodyTemplate ? bodyTemplate : exampleBody;
        const hasBody =
            bodyTemplateSupported &&
            (bodyTemplateEnabled
                ? bodyTemplate !== null
                : parameters.length > 0 || presetParameters.length > 0);

        return `// ${tool.name}
// ${tool.description || "HTTP API Tool"}

const response = await fetch("${url}", {
    method: "${httpMethod}",
    headers: ${JSON.stringify(headersObj, null, 4)},${hasBody ? `
    body: ${isFormBody ? "new URLSearchParams" : "JSON.stringify"}(${JSON.stringify(requestBody, null, 4)}),` : ""}
});

const data = await response.json();`;
    };

    if (loading || !user) {
        return (
            <div className="min-h-screen flex items-center justify-center">
                <div className="space-y-4">
                    <Skeleton className="h-12 w-64" />
                    <Skeleton className="h-64 w-96" />
                </div>
            </div>
        );
    }

    if (isLoading) {
        return (
            <PageShell className="space-y-6">
                <Skeleton className="h-8 w-48" />
                <Skeleton className="h-64 w-full" />
            </PageShell>
        );
    }

    if (!tool) {
        return (
            <PageShell className="text-center">
                <h1 className="text-2xl font-bold mb-4">Tool not found</h1>
                <Button onClick={() => router.push("/tools")}>
                    <ArrowLeft className="w-4 h-4 mr-2" />
                    Back to Tools
                </Button>
            </PageShell>
        );
    }

    const isEndCallTool = tool.category === "end_call";
    const isTransferCallTool = tool.category === "transfer_call";
    const isTransferAgentTool = tool.category === "transfer_agent";
    const isBuiltinTool = tool.category === "calculator";
    const isMcpTool = tool.category === "mcp";
    const isWhatsAppTool = tool.category === "whatsapp";
    const isHttpApiTool = tool.category === "http_api";
    const hasUnsavedHttpChanges =
        isHttpApiTool &&
        (savedHttpTestSnapshot === null ||
            buildHttpToolTestSnapshot({
                name,
                description,
                httpMethod,
                url,
                credentialUuid,
                headers,
                parameters,
                presetParameters,
                bodyTemplateEnabled,
                bodyTemplate,
                bodyFormat,
                timeoutMs,
                messages: serializeToolMessages(messages),
            }) !== savedHttpTestSnapshot);
    const categoryConfig = getCategoryConfig(tool.category as ToolCategory);

    return (
        <>
            <PageShell>
                {/* Header */}
                <div className="flex items-center justify-between mb-6">
                    <div className="flex items-center gap-4">
                        <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => router.push("/tools")}
                        >
                            <ArrowLeft className="w-4 h-4 mr-2" />
                            Back
                        </Button>
                        <div className="flex items-center gap-3">
                            <div
                                className="w-10 h-10 rounded-lg flex items-center justify-center"
                                style={{
                                    backgroundColor: tool.icon_color || categoryConfig?.iconColor || "#3B82F6",
                                }}
                            >
                                {renderToolIcon(tool.category)}
                            </div>
                            <div>
                                <h1 className="text-xl font-bold">{name}</h1>
                                <p className="text-sm text-muted-foreground">
                                    {getToolTypeLabel(tool.category)}
                                </p>
                            </div>
                        </div>
                    </div>
                    <div className="flex items-center gap-2">
                        {isHttpApiTool && (
                            <Button
                                variant="outline"
                                onClick={() => setShowCodeDialog(true)}
                            >
                                <Code className="w-4 h-4 mr-2" />
                                View Code
                            </Button>
                        )}
                        {TOOL_DOCUMENTATION_URLS[tool.category] && (
                            <a
                                href={TOOL_DOCUMENTATION_URLS[tool.category]}
                                target="_blank"
                                rel="noopener noreferrer"
                                className="flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground transition-colors"
                            >
                                Docs
                                <ExternalLink className="h-3.5 w-3.5" />
                            </a>
                        )}
                    </div>
                </div>

                {isBuiltinTool ? (
                    <BuiltinToolConfig
                        name={name}
                        onNameChange={setName}
                        description={description}
                        onDescriptionChange={setDescription}
                        title="Calculator Configuration"
                        subtitle="Built-in calculator for arithmetic operations. No additional configuration needed."
                    />
                ) : isEndCallTool ? (
                    <EndCallToolConfig
                        name={name}
                        onNameChange={setName}
                        description={description}
                        onDescriptionChange={setDescription}
                        messageType={endCallMessageType}
                        onMessageTypeChange={setEndCallMessageType}
                        customMessage={customMessage}
                        onCustomMessageChange={setCustomMessage}
                        audioRecordingId={audioRecordingId}
                        onAudioRecordingIdChange={setAudioRecordingId}
                        recordings={recordings}
                        endCallReason={endCallReason}
                        onEndCallReasonChange={handleEndCallReasonChange}
                        endCallReasonDescription={endCallReasonDescription}
                        onEndCallReasonDescriptionChange={setEndCallReasonDescription}
                    />
                ) : isTransferCallTool ? (
                    <TransferCallToolConfig
                        name={name}
                        onNameChange={setName}
                        description={description}
                        onDescriptionChange={setDescription}
                        destinationSource={transferDestinationSource}
                        onDestinationSourceChange={handleTransferDestinationSourceChange}
                        destination={transferDestination}
                        onDestinationChange={setTransferDestination}
                        messageType={transferMessageType}
                        onMessageTypeChange={setTransferMessageType}
                        customMessage={customMessage}
                        onCustomMessageChange={setCustomMessage}
                        audioRecordingId={transferAudioRecordingId}
                        onAudioRecordingIdChange={setTransferAudioRecordingId}
                        recordings={recordings}
                        timeout={transferTimeout}
                        onTimeoutChange={setTransferTimeout}
                        callDisposition={transferCallDisposition}
                        onCallDispositionChange={setTransferCallDisposition}
                        introductionEnabled={transferIntroductionEnabled}
                        onIntroductionEnabledChange={setTransferIntroductionEnabled}
                        introductionPrompt={transferIntroductionPrompt}
                        onIntroductionPromptChange={setTransferIntroductionPrompt}
                        resolverUrl={transferResolverUrl}
                        onResolverUrlChange={setTransferResolverUrl}
                        resolverCredentialUuid={transferResolverCredentialUuid}
                        onResolverCredentialUuidChange={setTransferResolverCredentialUuid}
                        resolverHeaders={transferResolverHeaders}
                        onResolverHeadersChange={setTransferResolverHeaders}
                        resolverTimeoutMs={transferResolverTimeoutMs}
                        onResolverTimeoutMsChange={setTransferResolverTimeoutMs}
                        resolverWaitMessage={transferResolverWaitMessage}
                        onResolverWaitMessageChange={setTransferResolverWaitMessage}
                        parameters={transferParameters}
                        onParametersChange={setTransferParameters}
                        presetParameters={transferPresetParameters}
                        onPresetParametersChange={setTransferPresetParameters}
                        contextDestinationRules={transferContextDestinationRules}
                        onContextDestinationRulesChange={setTransferContextDestinationRules}
                        fallbackDestination={transferFallbackDestination}
                        onFallbackDestinationChange={setTransferFallbackDestination}
                    />
                ) : isTransferAgentTool ? (
                    <TransferAgentToolConfig
                        name={name}
                        onNameChange={setName}
                        description={description}
                        onDescriptionChange={setDescription}
                        workflowId={transferAgentWorkflowId}
                        onWorkflowIdChange={setTransferAgentWorkflowId}
                        workflows={agentOptions}
                        workflowsLoading={agentOptionsLoading}
                        message={transferAgentMessage}
                        onMessageChange={setTransferAgentMessage}
                        greetingMode={transferAgentGreetingMode}
                        onGreetingModeChange={setTransferAgentGreetingMode}
                        introduction={transferAgentIntroduction}
                        onIntroductionChange={setTransferAgentIntroduction}
                    />
                ) : isMcpTool ? (
                    <Card>
                        <CardHeader>
                            <CardTitle>MCP Server Configuration</CardTitle>
                            <CardDescription>
                                Configure the MCP server endpoint. Its tools become available to the agent.
                            </CardDescription>
                        </CardHeader>
                        <CardContent className="space-y-6">
                            <div className="space-y-2">
                                <Label htmlFor="mcp-name">Tool Name</Label>
                                <Input
                                    id="mcp-name"
                                    value={name}
                                    onChange={(e) => setName(e.target.value)}
                                    placeholder="e.g., Customer MCP Server"
                                />
                            </div>

                            <div className="space-y-2">
                                <Label htmlFor="mcp-description">Description</Label>
                                <p className="text-xs text-muted-foreground">
                                    Provide a description which makes it easy for LLM to understand what this tool does
                                </p>
                                <Textarea
                                    id="mcp-description"
                                    value={description}
                                    onChange={(e) => setDescription(e.target.value)}
                                    placeholder="What does this MCP server provide?"
                                    rows={3}
                                />
                            </div>

                            <div className="space-y-2">
                                <Label htmlFor="mcp-url">MCP Server URL</Label>
                                <Input
                                    id="mcp-url"
                                    value={mcpUrl}
                                    onChange={(e) => setMcpUrl(e.target.value)}
                                    placeholder="https://your-mcp-server.example.com/mcp"
                                />
                            </div>

                            <div className="space-y-2">
                                <Label>Transport</Label>
                                <Input
                                    value="Streamable HTTP"
                                    disabled
                                    readOnly
                                />
                            </div>

                            <CredentialSelector
                                value={mcpCredentialUuid}
                                onChange={setMcpCredentialUuid}
                                label="Credential (Optional)"
                                description="Select a credential for authenticating with the MCP server, or leave empty for no auth."
                            />

                            <div className="space-y-2">
                                <Label htmlFor="mcp-tools-filter">Tools Filter (Optional)</Label>
                                <Input
                                    id="mcp-tools-filter"
                                    value={mcpToolsFilter}
                                    onChange={(e) => setMcpToolsFilter(e.target.value)}
                                    placeholder="e.g., tool_one, tool_two"
                                />
                                <p className="text-xs text-muted-foreground">
                                    Comma-separated list of tool names to allow. Leave empty to expose all tools from the server.
                                </p>
                            </div>
                        </CardContent>
                    </Card>
                ) : isWhatsAppTool ? (
                    <WhatsAppToolConfig
                        name={name}
                        onNameChange={setName}
                        description={description}
                        onDescriptionChange={setDescription}
                        executionMode={whatsAppExecutionMode}
                        onExecutionModeChange={setWhatsAppExecutionMode}
                        fallbackRecipientPhone={whatsAppFallbackRecipientPhone}
                        onFallbackRecipientPhoneChange={setWhatsAppFallbackRecipientPhone}
                        templates={whatsAppTemplates}
                        onTemplatesChange={setWhatsAppTemplates}
                        telephonyConfigId={whatsAppTelephonyConfigId}
                        onTelephonyConfigIdChange={setWhatsAppTelephonyConfigId}
                    />
                ) : (
                    <HttpApiToolConfig
                        name={name}
                        onNameChange={setName}
                        description={description}
                        onDescriptionChange={setDescription}
                        httpMethod={httpMethod}
                        onHttpMethodChange={setHttpMethod}
                        url={url}
                        onUrlChange={setUrl}
                        credentialUuid={credentialUuid}
                        onCredentialUuidChange={setCredentialUuid}
                        headers={headers}
                        onHeadersChange={setHeaders}
                        parameters={parameters}
                        onParametersChange={setParameters}
                        presetParameters={presetParameters}
                        onPresetParametersChange={setPresetParameters}
                        bodyTemplateEnabled={bodyTemplateEnabled}
                        onBodyTemplateEnabledChange={setBodyTemplateEnabled}
                        bodyTemplate={bodyTemplate}
                        onBodyTemplateChange={setBodyTemplate}
                        onBodyTemplateValidityChange={setIsBodyTemplateValid}
                        bodyFormat={bodyFormat}
                        onBodyFormatChange={setBodyFormat}
                        timeoutMs={timeoutMs}
                        onTimeoutMsChange={setTimeoutMs}
                    />
                )}

                {(isHttpApiTool || isMcpTool) && (
                    <ToolMessagesEditor value={messages} onChange={setMessages} recordings={recordings}
                        timeoutMs={isHttpApiTool ? timeoutMs : undefined} />
                )}

                {isHttpApiTool && (
                    <HttpToolTestDialog
                        open={showTestDialog}
                        onOpenChange={setShowTestDialog}
                        toolUuid={toolUuid}
                        httpMethod={httpMethod}
                        url={url}
                        parameters={parameters}
                        presetParameters={presetParameters}
                    />
                )}

                {error && (
                    <div className="mt-4 p-4 bg-destructive/10 border border-destructive/20 rounded-lg text-destructive">
                        {error}
                    </div>
                )}

                {saveSuccess && (
                    <div className="mt-4 p-4 bg-green-500/10 border border-green-500/20 rounded-lg text-green-600">
                        Tool saved successfully!
                    </div>
                )}

                <div className="flex justify-end gap-2 mt-6">
                    {isHttpApiTool && (
                        tool.status === "archived" || hasUnsavedHttpChanges ? (
                            <Tooltip>
                                <TooltipTrigger asChild>
                                    <span className="inline-flex" tabIndex={0}>
                                        <Button type="button" variant="outline" disabled>
                                            <FlaskConical className="w-4 h-4 mr-2" />
                                            Test Tool
                                        </Button>
                                    </span>
                                </TooltipTrigger>
                                <TooltipContent side="top">
                                    {tool.status === "archived"
                                        ? "Restore this tool from the tools list before testing."
                                        : "Save the tool before testing."}
                                </TooltipContent>
                            </Tooltip>
                        ) : (
                            <Button
                                type="button"
                                variant="outline"
                                onClick={() => setShowTestDialog(true)}
                                disabled={isSaving}
                            >
                                <FlaskConical className="w-4 h-4 mr-2" />
                                Test Tool
                            </Button>
                        )
                    )}
                    <Button onClick={handleSave} disabled={isSaving}>
                        {isSaving ? (
                            <>
                                <Loader2 className="w-4 h-4 mr-2 animate-spin" />
                                Saving...
                            </>
                        ) : (
                            <>
                                <Save className="w-4 h-4 mr-2" />
                                Save
                            </>
                        )}
                    </Button>
                </div>
            </PageShell>

            {/* Code View Dialog (only for HTTP API tools) */}
            <Dialog open={showCodeDialog} onOpenChange={setShowCodeDialog}>
                <DialogContent className="max-w-2xl">
                    <DialogHeader>
                        <DialogTitle>Code Preview</DialogTitle>
                        <DialogDescription>
                            JavaScript code to make this API call
                        </DialogDescription>
                    </DialogHeader>
                    <div className="bg-muted rounded-lg p-4 font-mono text-sm overflow-auto max-h-96">
                        <pre>{getCodeSnippet()}</pre>
                    </div>
                </DialogContent>
            </Dialog>

        </>
    );
}
