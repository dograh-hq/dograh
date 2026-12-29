"use client";

import Link from "next/link";

import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { uiText } from "@/lib/uiText";

import { compatibleConnections, duplicatesPrimaryLLM, selectionForConnection } from "./configuration";
import { ConfigurationSelect } from "./ConfigurationSelect";
import { SchemaFields } from "./SchemaFields";
import type { ConfigurationSpec, FallbackCondition, FallbackRule, ModelConnectionCatalog, ProviderConnection } from "./types";

const CONDITIONS: { type: FallbackCondition["type"]; title: string; description: string }[] = [
    { type: "no_output", title: uiText("Slow response"), description: uiText("Start another LLM if the primary has not produced answer text or a tool call within your time limit.") },
    { type: "error", title: uiText("Request error"), description: uiText("Try another LLM on any error before output, including rate limits, billing errors, connection failures, and empty responses.") },
];

export function LLMFallbackEditor({ configuration, catalog, connections, onChange }: {
    configuration: ConfigurationSpec;
    catalog: ModelConnectionCatalog;
    connections: ProviderConnection[];
    onChange: (configuration: ConfigurationSpec) => void;
}) {
    const rules = configuration.llm_fallback?.rules ?? [];
    const setRules = (update: (current: FallbackRule[]) => FallbackRule[]) =>
        onChange({ ...configuration, llm_fallback: { version: 1, rules: update(rules) } });
    const available = compatibleConnections(catalog, connections, "llm");
    const primary = connections.find(connection => connection.uuid === configuration.llm.provider_connection_uuid);
    const primaryModel = configuration.llm.settings.model || (primary && catalog.services.llm?.[primary.provider]?.settings_schema.properties?.model?.default);
    const update = (type: FallbackCondition["type"], rule: FallbackRule) => setRules(current => current.map(item => item.condition.type === type ? rule : item));

    return <details className="w-full space-y-4">
        <summary className="cursor-pointer text-sm font-medium">{uiText("LLM fallbacks")}{rules.length > 0 && ` (${rules.length})`}</summary>
        <div className="space-y-2">
            <p className="max-w-2xl text-sm text-muted-foreground">{uiText("Keep conversations moving when an LLM is slow or unavailable. Each response starts with your primary LLM. The first answer from an eligible request serves that response.")}</p>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border bg-muted/30 p-4">
            <div><p className="text-xs font-medium uppercase tracking-wide text-muted-foreground">{uiText("Primary LLM")}</p><p className="mt-1 font-medium">{primary?.name || uiText("Unavailable connection")} <span className="font-normal text-muted-foreground">· {String(primaryModel || uiText("Provider default"))}</span></p></div>
        </div>
        {configuration.mode === "realtime" && <p className="text-sm text-muted-foreground">{uiText("These rules apply to the separate text LLM. They do not switch the realtime audio model.")}</p>}
        <fieldset className="space-y-4">
            {CONDITIONS.map(({ type, title, description }) => {
                const rule = rules.find(item => item.condition.type === type);
                const connection = available.find(item => item.uuid === rule?.target.provider_connection_uuid);
                const entry = connection && catalog.services.llm?.[connection.provider];
                return <section key={type} className="rounded-lg border bg-card">
                    <div className="flex items-start justify-between gap-4 p-5">
                        <div className="space-y-1"><Label htmlFor={`fallback-${type}`} className="text-base font-semibold">{title}</Label><p className="max-w-2xl text-sm text-muted-foreground">{description}</p></div>
                        <Switch id={`fallback-${type}`} checked={Boolean(rule)} onCheckedChange={enabled => {
                            if (!enabled) { setRules(current => current.filter(item => item.condition.type !== type)); return; }
                            const target = available.find(item => item.uuid !== configuration.llm.provider_connection_uuid) || available[0];
                            setRules(current => [...current, {
                                condition: type === "no_output" ? { type, after_ms: 1500 } : { type },
                                target: target ? selectionForConnection(catalog, "llm", target) : { provider_connection_uuid: "", settings: {} },
                            }]);
                        }} />
                    </div>
                    {rule && <div className="space-y-5 border-t p-5">
                        {rule.condition.type === "no_output" && <div className="space-y-1.5">
                            <Label htmlFor="fallback-delay">{uiText("Wait before starting fallback (ms)")}</Label>
                            <Input id="fallback-delay" type="number" required min={100} max={10000} step={1} className="max-w-52" value={rule.condition.after_ms || ""}
                                onChange={event => update(type, { ...rule, condition: { type: "no_output", after_ms: Number(event.target.value) } })} />
                            <p className="text-xs text-muted-foreground">{uiText("The primary keeps running until one request produces output. Choose 100–10,000 ms.")}</p>
                        </div>}
                        <div className="space-y-1.5">
                            <Label htmlFor={`fallback-connection-${type}`}>{uiText("Provider connection")}</Label>
                            <ConfigurationSelect id={`fallback-connection-${type}`} required value={connection?.uuid || ""} placeholder={uiText("Select an LLM connection")}
                                options={available.map(item => ({ value: item.uuid, label: `${item.name} · ${catalog.services.llm?.[item.provider]?.title || item.provider}` }))}
                                onValueChange={uuid => {
                                    const next = available.find(item => item.uuid === uuid);
                                    if (next) update(type, { ...rule, target: selectionForConnection(catalog, "llm", next, rule.target, connections) });
                                }} />
                            <p className="text-xs text-muted-foreground">{uiText("Use a different connection or model from the primary. Add or manage connections in")} <Link href="/provider-connections" className="underline">{uiText("Providers")}</Link>.</p>
                        </div>
                        {entry && <SchemaFields key={connection.provider} provider={connection.provider} role="llm" schema={entry.settings_schema} values={rule.target.settings} context={connection.connection_settings}
                            onChange={(name, value) => {
                                const settings = { ...rule.target.settings, [name]: value };
                                if (value === undefined) delete settings[name];
                                update(type, { ...rule, target: { ...rule.target, settings } });
                            }} />}
                        {duplicatesPrimaryLLM(configuration.llm, rule.target, catalog, connections) && <p role="alert" className="text-sm text-destructive">{uiText("Choose a different connection or model from the primary LLM.")}</p>}
                    </div>}
                </section>;
            })}
        </fieldset>
        <div className="flex flex-wrap items-start justify-between gap-4 border-t pt-5">
            <p className="max-w-2xl text-xs leading-relaxed text-muted-foreground">{uiText("Fallbacks apply only before answer output or tool execution begins. Backup requests can add cost and send conversation data to their configured provider and region. Changes apply to future runs.")}</p>
        </div>
    </details>;
}
