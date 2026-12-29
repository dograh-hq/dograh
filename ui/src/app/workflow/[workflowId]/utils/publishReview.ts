import type { FallbackRuleServiceSelection, ModelConfigurationOverride, NodeSpec, ServiceOverride, WorkflowResponse, WorkflowVersionResponse } from "@/client/types.gen";
import { configurationMode, schemaDefaults } from "@/components/model-connections/configuration";
import { MODE_LABELS, type ModelConnectionCatalog, type ProviderConnection, ROLES, type ServiceRole } from "@/components/model-connections/types";
import { uiText } from "@/lib/uiText";
import { resolveWorkflowConfigurations, type WorkflowConfigurationDefaults } from "@/types/workflow-configurations";

import { normalizeWorkflowJson, sortJsonKeys } from "./workflowVersionDiff";

export type PublishDraft = Pick<WorkflowVersionResponse,
    "workflow_json" | "workflow_configurations" | "template_context_variables" | "version_number" | "draft_revision">;

// Review the snapshot the API saved, including edits made outside the canvas.
export function draftForReview(workflow: WorkflowResponse): PublishDraft | undefined {
    if (workflow.version_status !== "draft" || workflow.version_number == null) return;
    return {
        workflow_json: workflow.workflow_definition,
        workflow_configurations: workflow.workflow_configurations,
        template_context_variables: workflow.template_context_variables,
        version_number: workflow.version_number,
        draft_revision: workflow.draft_revision,
    };
}

export type PublishChange = {
    section: "Steps" | "Connections" | "Models" | "Settings" | "Variables";
    title: string;
    action: "Added" | "Removed" | "Updated";
    before?: string;
    after?: string;
    details?: PublishChange[];
};

type Fields = Record<string, unknown>;
const isObject = (value: unknown): value is Fields =>
    value != null && typeof value === "object" && !Array.isArray(value);

const labels: Record<string, string> = {
    llm: "Language model", llm_fallback: "Fallback model", tts: "Speech synthesis", stt: "Transcription",
    provider_connection_uuid: "Provider account", model_configuration_uuid: "Model configuration",
    max_call_duration: "Maximum call duration", max_user_idle_timeout: "Silence timeout",
    tool_uuids: "Tools", document_uuids: "Documents", qa_api_key: "QA API key",
    allow_interrupt: "Allow interruptions", allow_greeting_interrupt: "Allow greeting interruptions",
    voice_id: "Voice", prompt_variables: "Prompt variables", qa_system_prompt: "QA prompt",
};
function label(key: string) {
    const text = key.replaceAll("_", " ").replace(/([a-z])([A-Z])/g, "$1 $2");
    return Object.hasOwn(labels, key) ? labels[key] : text.charAt(0).toUpperCase() + text.slice(1);
}

// Show values only for known display fields. Headers, arbitrary plugin data,
// credentials, URLs and sample variable values don't belong in a release review.
const displayFields = new Set([
    "name", "type", "prompt", "greeting", "condition", "label", "transition_speech",
    "extraction_prompt", "qa_system_prompt", "system_prompt", "dictionary",
    "model", "voice", "voice_id", "language", "mode", "provider", "turn_stop_strategy",
    "turn_start_strategy", "voicemail_action", "http_method", "greeting_type",
]);
function display(key: string, value: unknown): string | undefined {
    if (value == null || /password|token|secret|api.?key|credential|headers?|payload|authorization|pin/i.test(key)) return;
    if (typeof value === "boolean") return value ? "On" : "Off";
    if (typeof value === "number") {
        return ["max_call_duration", "max_user_idle_timeout", "smart_turn_stop_secs"].includes(key)
            ? `${value} s` : String(value);
    }
    if (typeof value === "string" && displayFields.has(key)) return value || "(empty)";
    if (key === "language_hints" && Array.isArray(value) && value.every(item => typeof item === "string")) {
        return value.join(", ") || "None";
    }
}

function previewValue(key: string, value: unknown, defaults?: Fields) {
    const text = display(key, value);
    if (!defaults || text == null || value !== defaults[key]) return text;
    return value === "default" ? "Provider default" : `${text} (default)`;
}

const different = (before: unknown, after: unknown) => JSON.stringify(before) !== JSON.stringify(after);
const keys = (a: Fields, b: Fields) => new Set([...Object.keys(a), ...Object.keys(b)]);
const action = (before: unknown, after: unknown) =>
    before == null ? "Added" : after == null ? "Removed" : "Updated";

function collectFields(changes: PublishChange[], section: PublishChange["section"], prefix: string,
    before: Fields, after: Fields, defaults?: { before: Fields; after: Fields }) {
    for (const key of keys(before, after)) {
        const left = before[key], right = after[key];
        if (!different(left, right) || (left == null && right == null)) continue;
        const title = prefix ? `${prefix} · ${label(key)}` : label(key);
        if (isObject(left) && isObject(right) && !/header|credential|payload|body|secret|token|password|api.?key|authorization/i.test(key)) {
            collectFields(changes, section, key === "settings" || key === "data" ? prefix : title, left, right);
        } else {
            changes.push({ section, title, action: action(left, right),
                before: previewValue(key, left, defaults?.before), after: previewValue(key, right, defaults?.after) });
        }
    }
}

function entities(value: unknown) {
    const map = new Map<string, Fields>();
    if (Array.isArray(value)) {
        for (const item of value) if (isObject(item)) map.set(String(item.id), item);
    }
    return map;
}

function stepName(node: Fields | undefined) {
    if (isObject(node?.data) && typeof node.data.name === "string" && node.data.name) return node.data.name;
    return label(String(node?.type ?? "Step"));
}

function connectionName(edge: Fields, nodes: Map<string, Fields>) {
    return `${stepName(nodes.get(String(edge.source)))} → ${stepName(nodes.get(String(edge.target)))}`;
}

// The canvas fills this missing field on older steps as soon as it loads.
export function defaultInterrupt(type: string, specs?: Map<string, NodeSpec>): boolean {
    const property = specs?.get(type)?.properties.find(item => item.name === "allow_interrupt");
    return property?.default === true;
}

function withStepDefaults(node: Fields, specs?: Map<string, NodeSpec>) {
    if (!isObject(node.data) || node.data.allow_interrupt !== undefined) return node;
    return { ...node, data: { ...node.data, allow_interrupt: defaultInterrupt(String(node.type), specs) } };
}

export type ReviewModelConnections = {
    catalog: ModelConnectionCatalog | null;
    connections: readonly (Pick<ProviderConnection, "uuid" | "provider"> & { name?: string })[];
    loading: boolean;
    error?: string | null;
    reload?: () => Promise<void>;
};

const modeLabels = { ...MODE_LABELS, pipeline: "Pipeline" };
function reviewMode(config: ModelConfigurationOverride | null | undefined, models?: ReviewModelConnections) {
    if (!config?.mode) return;
    if (config.mode === "realtime") return "realtime";
    if (!models?.connections.some(item => item.uuid === config.llm?.provider_connection_uuid)) return "pipeline";
    return configurationMode(config, models.connections);
}

function serviceInfo(role: ServiceRole, selection: ServiceOverride | null | undefined, models?: ReviewModelConnections) {
    const account = models?.connections.find(item => item.uuid === selection?.provider_connection_uuid);
    const entry = account && models?.catalog?.services[role]?.[account.provider];
    const name = account?.name?.trim() || entry?.title || (account && label(account.provider));
    const defaults = schemaDefaults(entry?.settings_schema, selection?.settings);
    const settings = { ...defaults, ...selection?.settings };
    // Whole services arrive or disappear on a mode switch. Preview only
    // recognizable call settings, never the raw service object or account ID.
    const hints = role === "stt" && Array.isArray(settings.language_hints) && settings.language_hints.length
        ? display("language_hints", settings.language_hints) : undefined;
    const summary = [name, settings.model, settings.voice ?? settings.voice_id,
        settings.language === "multi" ? "Auto-detect" : settings.language, hints]
        .filter(value => typeof value === "string" && value && value !== "default").join(" · ");
    return { name, defaults, summary, known: Boolean(entry) };
}

// A draft can gain documents while embeddings stay off. This warning belongs
// to the final draft and must never inflate the number of changes.
export function publishModelWarning(draft: PublishDraft, defaults?: WorkflowConfigurationDefaults | null) {
    const { model_configuration_override } = resolveWorkflowConfigurations(draft.workflow_configurations, defaults);
    if (model_configuration_override?.embeddings !== null) return;
    const nodes = draft.workflow_json.nodes;
    if (Array.isArray(nodes) && nodes.some(node => isObject(node) && isObject(node.data)
        && Array.isArray(node.data.document_uuids) && node.data.document_uuids.length > 0)) {
        return "Enable embeddings in Model to use the attached knowledge base documents.";
    }
}

function fallbackInfo(rule: FallbackRuleServiceSelection | undefined, models?: ReviewModelConnections) {
    if (!rule) return;
    const { condition, target } = rule;
    const { name, defaults } = serviceInfo("llm", target, models);
    const settings = { ...defaults, ...target.settings };
    const delay = condition.type === "no_output" ? condition.after_ms ?? 1500 : undefined;
    // Only the summary is rendered. Account IDs and arbitrary provider fields
    // participate in comparison without being exposed in the review.
    const parts = [name || "Unavailable account", display("model", settings.model) || "Provider default"];
    if (delay != null) parts.push(`After ${delay} ms`);
    if (typeof settings.temperature === "number") parts.push(`Temperature ${settings.temperature}`);
    if (Array.isArray(settings.provider_order) && settings.provider_order.length && settings.provider_order.every(item => typeof item === "string")) {
        parts.push(`Provider order ${settings.provider_order.join(" → ")}`);
    }
    return { account: target.provider_connection_uuid, delay, settings: sortJsonKeys(settings), summary: parts.join(" · ") };
}

function compareModels(changes: PublishChange[], before: ModelConfigurationOverride | null | undefined,
    after: ModelConfigurationOverride | null | undefined, models?: ReviewModelConnections) {
    const left = { ...before }, right = { ...after };
    const from = reviewMode(before, models), to = reviewMode(after, models);
    // An unavailable account can't tell us whether a pipeline was managed.
    const switched = from && to && from !== to &&
        (before?.mode !== after?.mode || (from !== "pipeline" && to !== "pipeline"));
    if (switched) {
        delete left.mode;
        delete right.mode;
    }
    const details: PublishChange[] = [];
    for (const role of ROLES) {
        const previous = left[role], next = right[role];
        delete left[role];
        delete right[role];
        if (!previous && !next) continue;
        const oldService = serviceInfo(role, previous, models), newService = serviceInfo(role, next, models);
        const title = label(role);
        if (!previous || !next) {
            const inactive = (mode?: string) => {
                if (role === "embeddings") return "Off";
                if ((role === "stt" || role === "tts") && mode === "realtime") return "Handled by Realtime";
            };
            details.push({ section: "Models", title, action: action(previous, next),
                before: previous ? oldService.summary || "Configured" : inactive(from),
                after: next ? newService.summary || "Configured" : inactive(to) });
            continue;
        }

        const fields: PublishChange[] = [];
        const changedAccount = previous.provider_connection_uuid !== next.provider_connection_uuid;
        if (changedAccount) {
            fields.push({ section: "Models", title: `${title} · Provider account`,
                action: action(previous.provider_connection_uuid, next.provider_connection_uuid),
                before: oldService.name, after: newService.name });
        }
        // Resolve explicit server selections against their own schemas.
        // Partial legacy patches can inherit settings from another source.
        const canResolve = from && to && oldService.known && newService.known;
        const oldSettings = { ...previous.settings }, newSettings = { ...next.settings };
        if (canResolve) {
            // Only compare fields in use. Unrelated providers can have dozens
            // of different schema properties the agent never configured.
            for (const key of keys(oldSettings, newSettings).add("model")) {
                if (!Object.hasOwn(oldSettings, key)) oldSettings[key] = oldService.defaults[key];
                if (!Object.hasOwn(newSettings, key)) newSettings[key] = newService.defaults[key];
            }
        }
        collectFields(fields, "Models", title, sortJsonKeys(oldSettings) as Fields, sortJsonKeys(newSettings) as Fields,
            changedAccount && canResolve ? { before: oldService.defaults, after: newService.defaults } : undefined);
        if (!switched && changedAccount && fields.length > 1 && from && to) {
            const account = oldService.name && newService.name && oldService.name !== newService.name
                ? `${oldService.name} → ${newService.name}` : "Provider account";
            details.push({ section: "Models", title: `${title} · ${account}`, action: "Updated", details: fields });
        } else {
            details.push(...fields);
        }
    }
    delete left.llm_fallback;
    delete right.llm_fallback;
    collectFields(details, "Models", "", sortJsonKeys(left) as Fields, sortJsonKeys(right) as Fields);
    if (switched) {
        changes.push({ section: "Models", title: `${modeLabels[from]} → ${modeLabels[to]}`, action: "Updated", details });
    } else {
        changes.push(...details);
    }

    // Fallback rules are independent of the mode. Keep each changed trigger
    // visible even when the mode's service details are collapsed.
    for (const [type, name] of [["no_output", "Slow response"], ["error", "Request error"]] as const) {
        const previous = fallbackInfo(before?.llm_fallback?.rules?.find(rule => rule.condition.type === type), models);
        const next = fallbackInfo(after?.llm_fallback?.rules?.find(rule => rule.condition.type === type), models);
        if (!different(previous, next)) continue;
        changes.push({ section: "Models", title: `Fallback model · ${name}`, action: action(previous, next),
            before: previous?.summary, after: next?.summary });
    }
}

export function buildPublishChanges(live: PublishDraft, draft: PublishDraft, defaults?: WorkflowConfigurationDefaults | null,
    specs?: Map<string, NodeSpec>, models?: ReviewModelConnections) {
    const changes: PublishChange[] = [];
    const graph = (version: PublishDraft) => normalizeWorkflowJson(version.workflow_json) as Fields;
    const { nodes: oldNodes, edges: oldEdges, ...oldGraph } = graph(live);
    const { nodes: newNodes, edges: newEdges, ...newGraph } = graph(draft);
    const previous = entities(oldNodes), next = entities(newNodes);
    for (const id of new Set([...previous.keys(), ...next.keys()])) {
        const left = previous.get(id), right = next.get(id);
        const title = stepName(right ?? left);
        if (left && right) {
            collectFields(changes, "Steps", title, withStepDefaults(left, specs), withStepDefaults(right, specs));
        } else {
            const data = (right ?? left)?.data;
            const text = isObject(data) ? display("prompt", data.greeting || data.prompt) : undefined;
            changes.push({ section: "Steps", title, action: action(left, right), before: left && text, after: right && text });
        }
    }
    collectFields(changes, "Steps", "Agent", oldGraph, newGraph);

    const from = entities(oldEdges), to = entities(newEdges);
    for (const id of new Set([...from.keys(), ...to.keys()])) {
        const left = from.get(id), right = to.get(id);
        const title = right ? connectionName(right, next) : connectionName(left!, previous);
        if (left && right) {
            const { source, target, ...oldFields } = left;
            const { source: newSource, target: newTarget, ...newFields } = right;
            if (source !== newSource || target !== newTarget) {
                changes.push({ section: "Connections", title: uiText("Route"), action: "Updated", before: connectionName(left, previous), after: title });
            }
            collectFields(changes, "Connections", title, oldFields, newFields);
        } else {
            changes.push({ section: "Connections", title, action: action(left, right) });
        }
    }

    // Settings saves expand sparse documents. Compare both sides with the
    // editor's defaults so a single voice edit doesn't look like 20 edits.
    const settings = (version: PublishDraft) => resolveWorkflowConfigurations(version.workflow_configurations, defaults);
    const { model_configuration_override: oldModels, ...oldSettings } = settings(live);
    const { model_configuration_override: newModels, ...newSettings } = settings(draft);
    compareModels(changes, oldModels, newModels, models);
    collectFields(changes, "Settings", "", sortJsonKeys(oldSettings) as Fields, sortJsonKeys(newSettings) as Fields);

    const oldVars = live.template_context_variables ?? {}, newVars = draft.template_context_variables ?? {};
    for (const key of keys(oldVars, newVars)) {
        if (different(sortJsonKeys(oldVars[key]), sortJsonKeys(newVars[key]))) {
            changes.push({ section: "Variables", title: key, action: action(oldVars[key], newVars[key]) });
        }
    }
    return changes;
}
