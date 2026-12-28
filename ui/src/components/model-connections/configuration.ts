import type { ModelConfigurationOverride } from "@/client/types.gen";

import type { ConfigurationEditorMode, ConfigurationSpec, FallbackPolicy, FieldSchema, ModelConnectionCatalog, ProviderCatalogEntry, ProviderConnection, ServiceRole, ServiceSelection } from "./types";
import { ROLES } from "./types";

const modelPatterns = new Map<string, RegExp | null>();

function matchesModel(pattern: string, model: string): boolean {
    if (!modelPatterns.has(pattern)) {
        try { modelPatterns.set(pattern, new RegExp(pattern)); }
        catch { modelPatterns.set(pattern, null); }
    }
    return modelPatterns.get(pattern)?.test(model) ?? false;
}

export function connectionProviders(catalog: ModelConnectionCatalog): Record<string, ProviderCatalogEntry> {
    const providers: Record<string, ProviderCatalogEntry> = {};
    for (const role of ROLES) {
        for (const [provider, entry] of Object.entries(catalog.services[role] || {})) {
            const previous = providers[provider];
            providers[provider] = previous ? {
                ...previous,
                credential_fields: { ...entry.credential_fields, ...previous.credential_fields },
                connection_fields: { ...entry.connection_fields, ...previous.connection_fields },
                // Some providers accept different authentication shapes across
                // services. Show every connection field without requiring the
                // credentials of every service just to add a provider account.
                credential_required: previous.credential_required?.filter(field => entry.credential_required?.includes(field)),
                connection_required: previous.connection_required?.filter(field => entry.connection_required?.includes(field)),
            } : { ...entry };
        }
    }
    return providers;
}

export function resolveFieldSchema(schema: FieldSchema, root?: FieldSchema): FieldSchema {
    if (!schema.$ref) return schema;
    const name = schema.$ref.split("/").pop() || "";
    return { ...root?.$defs?.[name], ...schema };
}

export function fieldForModel(schema: FieldSchema, values: Record<string, unknown>): FieldSchema {
    let result = schema;
    if (schema.custom_endpoint) {
        const endpoint = schema.custom_endpoint;
        let isCustom = false;
        try {
            isCustom = Boolean(values[endpoint.field]) && new URL(String(values[endpoint.field])).hostname !== endpoint.default_hostname;
        } catch { /* Incomplete URL: retain standard constraints until valid. */ }
        result = { ...result, maximum: isCustom ? undefined : endpoint.maximum,
            anyOf: result.anyOf?.map(option => option.type === "number" ? { ...option, maximum: isCustom ? undefined : endpoint.maximum } : option) };
        if (isCustom) {
            result.description = endpoint.description;
            result.model_constraints = endpoint.model_constraints ?? schema.model_constraints;
        }
    }
    const model = String(values.model || "");
    const rule = result.model_constraints?.find(item => matchesModel(item.pattern, model));
    if (rule) result = { ...result, ...rule };
    return result;
}

export function isFieldVisible(schema: FieldSchema, model?: unknown, language?: unknown): boolean {
    return schema.supported !== false
        && (!schema.visible_for_models || schema.visible_for_models.includes(String(model || "")))
        && (!schema.visible_for_languages || schema.visible_for_languages.includes(String(language || "").split("-", 1)[0].toLowerCase()))
        && (!schema.hidden_for_models || !schema.hidden_for_models.includes(String(model || "")))
        && !schema.readOnly;
}

export function schemaDefaults(schema?: FieldSchema, settings?: Record<string, unknown> | null): Record<string, unknown> {
    const defaults = Object.fromEntries(Object.entries(schema?.properties || {})
        .filter(([, field]) => !field.readOnly && field.default !== undefined)
        .map(([name, field]) => [name, field.default]));
    // Legacy TTS selections may name only a voice. Use the same model family
    // as the runtime before deciding which settings are visible or changed.
    const voice = settings?.voice;
    if (settings?.model == null && typeof voice === "string") {
        const match = schema?.properties?.model?.default_by_voice_prefix?.find(([prefix]) => voice.startsWith(prefix));
        if (match) defaults.model = match[1];
    }
    return defaults;
}

export function compatibleConnections(catalog: ModelConnectionCatalog, connections: ProviderConnection[], role: ServiceRole) {
    return connections.filter(connection => {
        const entry = catalog.services[role]?.[connection.provider];
        return connection.is_active && connection.provider !== "dograh" && entry
            && (entry.credential_required || []).every(field => connection.configured_credentials.includes(field))
            && (entry.connection_required || []).every(field => Boolean(connection.connection_settings[field]));
    });
}

export function configurationMode(
    configuration: Pick<ModelConfigurationOverride, "mode" | "llm" | "stt" | "tts" | "embeddings">,
    connections: readonly Pick<ProviderConnection, "uuid" | "provider">[],
): ConfigurationEditorMode {
    if (configuration.mode === "realtime") return "realtime";
    const uuid = configuration.llm?.provider_connection_uuid;
    const managed = connections.find(connection => connection.uuid === uuid)?.provider === "dograh"
        && (["stt", "tts"] as const).every(role => configuration[role]?.provider_connection_uuid === uuid)
        && (!configuration.embeddings || configuration.embeddings.provider_connection_uuid === uuid);
    return managed ? "dograh" : "cascade";
}

export function dograhConfiguration(catalog: ModelConnectionCatalog, connection?: ProviderConnection, previous?: ConfigurationSpec, connections: ProviderConnection[] = []): ConfigurationSpec {
    const result: ConfigurationSpec = { version: 3, mode: "pipeline", llm: { provider_connection_uuid: "", settings: {} } };
    for (const role of ["llm", "stt", "tts", "embeddings"] as const) {
        result[role] = connection
            ? selectionForConnection(catalog, role, connection, previous?.[role], connections)
            : { provider_connection_uuid: "", settings: {} };
    }
    return result;
}

export function selectionForConnection(catalog: ModelConnectionCatalog, role: ServiceRole, connection: ProviderConnection, previous?: ServiceSelection | null, connections: ProviderConnection[] = []): ServiceSelection {
    const oldConnection = connections.find(item => item.uuid === previous?.provider_connection_uuid);
    return {
        provider_connection_uuid: connection.uuid,
        settings: oldConnection?.provider === connection.provider
            ? { ...previous?.settings }
            : schemaDefaults(catalog.services[role]?.[connection.provider]?.settings_schema),
    };
}

export function emptyConfiguration(catalog: ModelConnectionCatalog, connections: ProviderConnection[], mode?: ConfigurationEditorMode): ConfigurationSpec {
    const dograh = connections.find(connection => connection.is_active && connection.provider === "dograh");
    const selectedMode = mode || (dograh ? "dograh" : "cascade");
    if (selectedMode === "dograh") return dograhConfiguration(catalog, dograh);
    const result: ConfigurationSpec = { version: 3, mode: selectedMode === "realtime" ? "realtime" : "pipeline", llm: { provider_connection_uuid: "", settings: {} }, embeddings: null };
    for (const role of selectedMode === "realtime" ? ["llm", "realtime"] as const : ["llm", "stt", "tts"] as const) {
        const connection = compatibleConnections(catalog, connections, role)[0];
        result[role] = connection ? selectionForConnection(catalog, role, connection) : { provider_connection_uuid: "", settings: {} };
    }
    return result;
}

export function configurationForMode(mode: ConfigurationEditorMode, configuration: ConfigurationSpec, catalog: ModelConnectionCatalog, connections: ProviderConnection[]): ConfigurationSpec {
    if (mode === "dograh") {
        const dograh = connections.find(connection => connection.is_active && connection.provider === "dograh" && connection.uuid === configuration.llm.provider_connection_uuid)
            || connections.find(connection => connection.is_active && connection.provider === "dograh");
        return dograhConfiguration(catalog, dograh, configuration, connections);
    }
    const result = emptyConfiguration(catalog, connections, mode);
    result.llm_fallback = configuration.llm_fallback;
    for (const role of mode === "realtime" ? ["llm", "realtime", "embeddings"] as const : ["llm", "stt", "tts", "embeddings"] as const) {
        const previous = configuration[role];
        if (previous && compatibleConnections(catalog, connections, role).some(connection => connection.uuid === previous.provider_connection_uuid)) result[role] = previous;
    }
    return result;
}

export function cleanSettings(settings: Record<string, unknown>, schema?: FieldSchema, connectionSettings: Record<string, unknown> = {}) {
    const values = { ...schemaDefaults(schema, settings), ...connectionSettings, ...settings };
    return Object.fromEntries(Object.entries(settings).filter(([name]) => {
        const field = schema?.properties?.[name];
        return Boolean(field && isFieldVisible(fieldForModel(field, values), values.model, values.language));
    }));
}

/** Clear or re-default fields whose value was scoped to the sibling that just changed.
 *  If the dependent field provides model_options for the new choice, its first option
 *  is selected as default. Otherwise, the value is set to null rather than removed
 *  so the form does not show the schema default belonging to the previous choice. */
export function resetDependentFields(settings: Record<string, unknown>, schema: FieldSchema | undefined, changed: string): Record<string, unknown> {
    const dependents = Object.entries(schema?.properties || {})
        .filter(([name, field]) => name !== changed && resolveFieldSchema(field, schema).reset_on_change?.includes(changed))
        .map(([name, field]) => {
            const resolved = resolveFieldSchema(field, schema);
            const parentValue = String(settings[changed] ?? "");
            const modelDefault = resolved.model_options?.[parentValue]?.[0];
            return [name, modelDefault ?? null];
        });
    if (!dependents.length) return settings;
    return { ...settings, ...Object.fromEntries(dependents) };
}

export function cleanFallbackPolicy(policy: FallbackPolicy, catalog: ModelConnectionCatalog, connections: ProviderConnection[]): FallbackPolicy {
    return { ...policy, rules: policy.rules.map(rule => {
        const connection = connections.find(item => item.uuid === rule.target.provider_connection_uuid);
        return { ...rule, target: { ...rule.target, settings: cleanSettings(rule.target.settings, connection ? catalog.services.llm?.[connection.provider]?.settings_schema : undefined, connection?.connection_settings) } };
    }) };
}

export function duplicatesPrimaryLLM(primary: ServiceSelection, target: ServiceSelection, catalog: ModelConnectionCatalog, connections: ProviderConnection[]): boolean {
    if (!primary.provider_connection_uuid || primary.provider_connection_uuid !== target.provider_connection_uuid) return false;
    const connection = connections.find(item => item.uuid === primary.provider_connection_uuid);
    const schema = connection && catalog.services.llm?.[connection.provider]?.settings_schema;
    if (!schema) return false;
    // The resolver compares the effective settings on the same account. A
    // saved service may omit defaults that the picker fills in explicitly.
    const effective = (selection: ServiceSelection) => ({
        ...schemaDefaults(schema),
        ...cleanSettings(selection.settings, schema, connection.connection_settings),
    });
    const a = effective(primary);
    const b = effective(target);
    return Object.keys(schema.properties ?? {}).every(key => JSON.stringify(a[key]) === JSON.stringify(b[key]));
}

export function activeRoles(mode: ConfigurationSpec["mode"]): ServiceRole[] {
    return mode === "realtime" ? ["llm", "realtime", "embeddings"] : ["llm", "stt", "tts", "embeddings"];
}

export function cleanConfiguration(configuration: ConfigurationSpec, catalog: ModelConnectionCatalog, connections: ProviderConnection[]): ConfigurationSpec {
    const mode = configurationMode(configuration, connections);
    const result = { ...configuration };
    if (mode === "dograh") {
        delete result.llm_fallback;
    } else if (result.llm_fallback) {
        result.llm_fallback = cleanFallbackPolicy(result.llm_fallback, catalog, connections);
    }
    // An unchanged selection can still predate the current provider schema.
    const roles = activeRoles(configuration.mode);
    for (const role of ROLES) {
        if (!roles.includes(role)) { delete result[role]; continue; }
        const selection = result[role];
        if (!selection) continue;
        const connection = connections.find(item => item.uuid === selection.provider_connection_uuid);
        result[role] = { ...selection, settings: cleanSettings(selection.settings, connection ? catalog.services[role]?.[connection.provider]?.settings_schema : undefined, connection?.connection_settings) };
    }
    return result;
}
