import type { ModelConfigurationOverride } from "@/client/types.gen";
import type { WorkflowConfigurations } from "@/types/workflow-configurations";

import { activeRoles, configurationMode, duplicatesPrimaryLLM } from "./configuration";
import type { ConfigurationSpec, ModelConnectionCatalog, NamedModelConfiguration, ProviderConnection, ServiceRole, ServiceSelection } from "./types";
import { ROLE_LABELS, ROLES } from "./types";

// Legacy bindings are read only while a workspace is awaiting conversion.
export type ModelPatch = Omit<ModelConfigurationOverride, "model_configuration_uuid">;

const PATCH_KEYS = ["mode", "llm", "llm_fallback", "stt", "tts", "realtime", "embeddings"] as const;

export function splitOverride(override: ModelConfigurationOverride | null | undefined): { uuid: string | null; patch: ModelPatch } {
    const source = (override ?? {}) as Record<string, unknown>;
    const patch: Record<string, unknown> = {};
    for (const key of PATCH_KEYS) if (source[key] !== undefined) patch[key] = source[key];
    return { uuid: (source.model_configuration_uuid as string | null | undefined) || null, patch: patch as ModelPatch };
}

export function hasPatch(patch: ModelPatch): boolean {
    return Object.keys(patch).length > 0;
}

export type WorkflowModelBinding =
    /** Nothing resolves: no organization default and no configuration chosen. */
    | { kind: "none" }
    /** A direct upgrade could not recover the previous account. */
    | { kind: "legacy" }
    /** Bound to a configuration that was archived or removed. */
    | { kind: "unavailable"; uuid: string }
    | { kind: "existing"; base: NamedModelConfiguration; isDefault: boolean }
    /** `baseUuid` is the configuration an older partial patch was layered on, if any. */
    | { kind: "custom"; spec: ConfigurationSpec; baseUuid: string | null };

export function describeWorkflowModel(
    workflowConfigurations: { model_configuration_override?: ModelConfigurationOverride | null; model_configuration_review_required?: boolean },
    { configurations, defaultUuid, connections }: { configurations: NamedModelConfiguration[]; defaultUuid: string | null; connections: ProviderConnection[] },
): WorkflowModelBinding {
    const override = workflowConfigurations.model_configuration_override;
    if (workflowConfigurations.model_configuration_review_required && !Object.keys(override ?? {}).length) return { kind: "legacy" };
    const { uuid, patch } = splitOverride(override);
    if (isInlineOverride(override)) return { kind: "custom", spec: specFromPatch(patch), baseUuid: null };
    const active = configurations.filter(item => item.is_active);
    const base = active.find(item => item.uuid === (uuid ?? defaultUuid));
    if (uuid && !base) return { kind: "unavailable", uuid };
    if (hasPatch(patch)) return { kind: "custom", spec: base ? applyModelPatch(base.configuration, patch, connections) : specFromPatch(patch), baseUuid: uuid };
    if (uuid) return base ? { kind: "existing", base, isDefault: false } : { kind: "unavailable", uuid };
    return base ? { kind: "existing", base, isDefault: true } : { kind: "none" };
}

const clone = <T,>(value: T): T => JSON.parse(JSON.stringify(value));
type EditableSpec = Omit<ConfigurationSpec, ServiceRole> & Partial<Record<ServiceRole, ServiceSelection | null>>;

// Saved patches can omit defaults that are always present in the editor.
function fallbackPolicy(policy: ModelPatch["llm_fallback"]): ConfigurationSpec["llm_fallback"] {
    if (!policy?.rules?.length) return null;
    return {
        version: 1,
        rules: policy.rules.map(({ condition, target }) => ({
            condition: condition.type === "no_output" ? { ...condition, after_ms: condition.after_ms ?? 1500 } : condition,
            target: { ...target, settings: { ...target.settings } },
        })),
    };
}

/**
 * Layer a patch over a base the way the server's resolver does: mode and the
 * fallback policy replace, each service keeps the base settings when the
 * account stays with the same provider and starts clean otherwise, then the
 * patch settings apply on top. Only embeddings may be removed (null).
 *
 * A patch that sets the mode describes a configuration rather than a tweak:
 * services the mode does not use are dropped, and a service it names with an
 * account starts from clean settings instead of the base's.
 */
export function applyModelPatch(base: ConfigurationSpec, patch: ModelPatch, connections: ProviderConnection[]): ConfigurationSpec {
    const result = clone(base) as unknown as EditableSpec;
    const provider = (uuid?: string | null) => connections.find(item => item.uuid === uuid)?.provider;
    const describesConfiguration = Boolean(patch.mode);
    if (patch.mode) {
        result.mode = patch.mode;
        const active = activeRoles(patch.mode);
        for (const role of ROLES) if (!active.includes(role)) delete result[role];
    }
    if (patch.llm_fallback !== undefined) result.llm_fallback = fallbackPolicy(patch.llm_fallback);
    for (const role of ROLES) {
        const selection = patch[role];
        if (selection === undefined) continue;
        if (selection === null) { result[role] = null; continue; }
        const previous = result[role] ?? null;
        const oldUuid = previous?.provider_connection_uuid;
        const newUuid = selection.provider_connection_uuid ?? oldUuid ?? "";
        let settings: Record<string, unknown> = { ...(previous?.settings ?? {}) };
        if (newUuid && newUuid !== oldUuid && (!oldUuid || provider(oldUuid) !== provider(newUuid))) settings = {};
        if (describesConfiguration && selection.provider_connection_uuid != null) settings = {};
        result[role] = { provider_connection_uuid: newUuid, settings: { ...settings, ...(selection.settings ?? {}) } };
    }
    return result as unknown as ConfigurationSpec;
}

/** A spec built from a patch alone, for a custom override with no base to layer it on. */
export function specFromPatch(patch: ModelPatch): ConfigurationSpec {
    const mode = patch.mode ?? "pipeline";
    const selection = (role: ServiceRole): ServiceSelection | null => {
        const value = patch[role];
        return value ? { provider_connection_uuid: value.provider_connection_uuid ?? "", settings: { ...(value.settings ?? {}) } } : null;
    };
    const spec: EditableSpec = { version: 3, mode, llm: selection("llm") ?? { provider_connection_uuid: "", settings: {} }, embeddings: selection("embeddings") };
    for (const role of ROLES) if (role !== "llm" && role !== "embeddings" && (patch[role] || activeRoles(mode).includes(role))) spec[role] = selection(role);
    // An empty policy only disables inherited fallbacks; it is not a policy to show.
    if (patch.llm_fallback?.rules?.length) spec.llm_fallback = fallbackPolicy(patch.llm_fallback);
    return spec as unknown as ConfigurationSpec;
}

export function isInlineOverride(value?: ModelConfigurationOverride | null): boolean {
    if (!value?.mode || value.model_configuration_uuid || !value.llm_fallback || value.embeddings === undefined) return false;
    return ROLES.every(role => !value[role] || Boolean(value[role].provider_connection_uuid))
        && isComplete(specFromPatch(value));
}

/** Every service the mode needs has an account chosen; embeddings may be off, but not half chosen. */
export function isComplete(spec: ConfigurationSpec): boolean {
    if (spec.llm_fallback?.rules.some(rule => !rule.target.provider_connection_uuid)) return false;
    return activeRoles(spec.mode).every(role => {
        const selection = spec[role];
        if (role === "embeddings" && selection == null) return true;
        return Boolean(selection?.provider_connection_uuid);
    });
}

/** Do not replace an unavailable account or autosave an unrelated edit over it. */
export function modelSetupIssue(spec: ConfigurationSpec, catalog: ModelConnectionCatalog, connections: ProviderConnection[]): string | null {
    if (!isComplete(spec)) return "Choose a provider for each service to save your draft.";
    const available = (role: ServiceRole, uuid: string) => connections.some(item =>
        item.is_active && item.uuid === uuid && catalog.services[role]?.[item.provider]);
    for (const role of activeRoles(spec.mode)) {
        const selection = spec[role];
        if (selection && !available(role, selection.provider_connection_uuid)) {
            return `The saved ${ROLE_LABELS[role]} provider is unavailable. Choose a replacement to save this draft.`;
        }
    }
    for (const { condition, target } of spec.llm_fallback?.rules ?? []) {
        if (!available("llm", target.provider_connection_uuid)) return "Choose a working LLM fallback provider or turn off the rule.";
        if (duplicatesPrimaryLLM(spec.llm, target, catalog, connections)) return "Choose a different LLM fallback or turn off the rule to save your draft.";
        if (condition.type === "no_output") {
            const delay = condition.after_ms ?? 1500;
            if (!Number.isInteger(delay) || delay < 100 || delay > 10000) return "Set the LLM fallback delay to a whole number from 100 to 10,000 ms.";
        }
    }
    return null;
}

/**
 * The override stores the complete active mode, so the agent's
 * settings never depend on what any shared configuration says. Setting the
 * mode tells the resolver to take the named services as given, and the
 * explicit empty fallback policy stops the organization default's fallbacks
 * from being inherited (they could target the account chosen as primary, or
 * be rejected in Dograh mode).
 */
export function customOverride(spec: ConfigurationSpec, saved?: ConfigurationSpec | null): ModelConfigurationOverride {
    const override: Record<string, unknown> = { mode: spec.mode };
    const active = activeRoles(spec.mode);
    // API callers can switch modes per call. Keep their saved selections on
    // ordinary edits, without ever copying an inactive editor draft.
    const retained = saved?.mode === spec.mode ? saved : null;
    for (const role of ROLES) {
        const selection = active.includes(role) ? spec[role] : retained?.[role];
        if (selection) override[role] = { provider_connection_uuid: selection.provider_connection_uuid, settings: { ...selection.settings } };
        else if (role === "embeddings") override.embeddings = null;
    }
    override.llm_fallback = spec.llm_fallback?.rules.length ? spec.llm_fallback : { rules: [] };
    return override as ModelConfigurationOverride;
}

/** Workflow configurations with the override replaced and retired inline keys dropped. */
export function withOverride(workflowConfigurations: WorkflowConfigurations, override: ModelConfigurationOverride): WorkflowConfigurations {
    const next: WorkflowConfigurations = { ...workflowConfigurations, model_configuration_override: override };
    delete next.model_overrides;
    delete next.model_configuration_v2_override;
    delete next.model_configuration_review_required;
    return next;
}

/** Chip-sized summary: the brain model and the voice the agent speaks with. */
export function summarizeConfiguration(spec: ConfigurationSpec | null, connections: ProviderConnection[]): string {
    if (!spec) return "Not configured";
    const name = (uuid?: string) => connections.find(item => item.uuid === uuid)?.name;
    const model = (role: "llm" | "realtime") => String(spec[role]?.settings?.model || name(spec[role]?.provider_connection_uuid) || "provider default");
    const voice = (role: "tts" | "realtime") => String(spec[role]?.settings?.voice || "default voice");
    if (spec.mode === "realtime") return `${model("realtime")} / ${voice("realtime")}`;
    if (configurationMode(spec, connections) === "dograh") return `Dograh / ${voice("tts")}`;
    return `${model("llm")} / ${voice("tts")}`;
}
