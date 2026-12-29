"use client";

import { useState } from "react";

import { createProviderConnection, updateProviderConnection } from "@/client/sdk.gen";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { clearVoiceCache } from "@/components/VoiceSelector";
import { clearVoiceInfoCache } from "@/components/VoiceSelectorModal";
import { detailFromError } from "@/lib/apiError";
import { uiText } from "@/lib/uiText";

import { connectionProviders, schemaDefaults } from "./configuration";
import { ConfigurationSelect } from "./ConfigurationSelect";
import { SchemaFields } from "./SchemaFields";
import type { ModelConnectionCatalog, ProviderCatalogEntry, ProviderConnection, ServiceRole } from "./types";

// The providers to offer, in the order of `keys` when given, so the first is chosen to start.
function forService(providers: Record<string, ProviderCatalogEntry>, catalog: ModelConnectionCatalog, keys?: string[], role?: ServiceRole) {
    if (!keys && !role) return providers;
    return Object.fromEntries((keys || Object.keys(providers)).flatMap(key => {
        const entry = providers[key];
        if (!entry) return [];
        const service = role ? catalog.services[role]?.[key] : undefined;
        if (role && !service) return [];
        return [[key, service ? { ...entry, credential_required: service.credential_required, connection_required: service.connection_required } : entry]];
    }));
}

export function ConnectionEditor({ catalog, connection, onSaved, providerKeys, role, embedded = false }: {
    catalog: ModelConnectionCatalog;
    connection?: ProviderConnection;
    onSaved: (uuid: string, connection: ProviderConnection) => Promise<void>;
    /** Offer only these providers. */
    providerKeys?: string[];
    /** Require what this service needs, so the new connection can be used for it at once. */
    role?: ServiceRole;
    /** Inside a dialog, which supplies the heading. */
    embedded?: boolean;
}) {
    const providers = forService(connectionProviders(catalog), catalog, providerKeys, role);
    const initialProvider = connection?.provider || Object.keys(providers)[0] || "";
    const [provider, setProvider] = useState(initialProvider);
    const [name, setName] = useState(connection?.name || "");
    const [settings, setSettings] = useState<Record<string, unknown>>(connection?.connection_settings || schemaDefaults({ properties: providers[initialProvider]?.connection_fields }));
    const [credentials, setCredentials] = useState<Record<string, unknown>>({});
    const [saving, setSaving] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const entry = providers[provider];

    const changeProvider = (nextProvider: string) => {
        setProvider(nextProvider);
        setCredentials({});
        setSettings(schemaDefaults({ properties: providers[nextProvider]?.connection_fields }));
    };
    const changeField = (previous: Record<string, unknown>, field: string, value: unknown) => {
        const next = { ...previous, [field]: value };
        if (value === undefined) delete next[field];
        return next;
    };
    return <form className="space-y-5" onSubmit={async event => {
        event.preventDefault();
        // In a dialog this form portals out of the model configuration form,
        // but React still bubbles the submit to it.
        event.stopPropagation();
        setSaving(true);
        setError(null);
        try {
            // Ignore unfilled extra credential rows.
            const normalizedCredentials = Object.fromEntries(Object.entries(credentials).map(([key, value]) => [key, Array.isArray(value) ? value.map(item => typeof item === "string" ? item.trim() : item).filter(Boolean) : value]));
            const body = { name: name.trim(), connection_settings: settings, credentials: normalizedCredentials };
            const result = connection
                ? await updateProviderConnection({ path: { connection_uuid: connection.uuid }, body: { ...body, revision: connection.revision } })
                : await createProviderConnection({ body: { ...body, provider } });
            if (result.error) throw new Error(detailFromError(result.error, uiText("Failed to save provider connection")));
            if (!result.data) throw new Error(uiText("Failed to save provider connection"));
            clearVoiceCache(result.data.uuid);
            clearVoiceInfoCache(result.data.uuid);
            await onSaved(result.data.uuid, result.data);
        } catch (cause) { setError(cause instanceof Error ? cause.message : uiText("Failed to save provider connection")); }
        finally { setSaving(false); }
    }}>
        {!embedded && <div className="space-y-2">
            <h1 className="text-2xl font-bold">{connection ? uiText("Edit Provider Connection") : uiText("Add Provider")}</h1>
            <p className="text-sm text-muted-foreground">{uiText("Connect provider accounts with their credentials, then reuse them in your model configurations.")}</p>
        </div>}
        {error && <p role="alert" className="rounded-md border border-destructive/40 p-3 text-sm text-destructive">{error}</p>}
        <div className="space-y-1.5">
            <Label htmlFor="connection-provider">{uiText("Provider")}</Label>
            <ConfigurationSelect id="connection-provider" value={provider} required disabled={Boolean(connection)} onValueChange={changeProvider}
                options={Object.entries(providers)
                    .map(([key, schema]) => ({ value: key, label: schema.title || key }))
                    .sort((a, b) => a.label.localeCompare(b.label, undefined, { sensitivity: "base" }))} />
        </div>
        <div className="space-y-1.5"><Label htmlFor="connection-name">{uiText("Connection name")}</Label>
            <Input id="connection-name" required maxLength={128} placeholder={uiText("Production account")} value={name} onChange={event => setName(event.target.value)} /></div>
        {provider === "dograh" && <p className="text-sm text-muted-foreground">
            {uiText("Get a service key using your email at")} <a className="underline" href="https://app.dograh.com/get-service-key" target="_blank" rel="noopener noreferrer">Dograh</a>{uiText(", then paste it below.")}
        </p>}
        {entry && <>
            {Object.keys(entry.connection_fields).length > 0 && <fieldset className="space-y-3">
                <legend className="mb-2 text-sm font-semibold">{uiText("Connection settings")}</legend>
                <SchemaFields key={`connection-${provider}`} schema={{ properties: entry.connection_fields, required: entry.connection_required }} values={settings}
                    onChange={(field, value) => setSettings(previous => changeField(previous, field, value))} />
            </fieldset>}
            {Object.keys(entry.credential_fields).length > 0 && <fieldset className="space-y-3">
                <legend className="mb-2 text-sm font-semibold">{uiText("Credentials")}</legend>
                <SchemaFields key={`credentials-${provider}`} secret provider={provider} schema={{ properties: entry.credential_fields, required: entry.credential_required }} values={credentials}
                    configuredFields={connection?.configured_credentials} onChange={(field, value) => setCredentials(previous => changeField(previous, field, value))} />
            </fieldset>}
        </>}
        <div className="flex justify-end"><Button type="submit" disabled={saving || !entry || !name.trim()}>{saving ? uiText("Validating and saving…") : uiText("Save Connection")}</Button></div>
    </form>;
}
