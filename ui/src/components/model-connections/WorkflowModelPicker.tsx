"use client";

import { Loader2 } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { toast } from "sonner";

import { initializeWorkspaceServices } from "@/client/sdk.gen";
import { Button } from "@/components/ui/button";
import { useAccess } from "@/context/AccessContext";
import { Perm } from "@/lib/access/permissions";
import { detailFromError } from "@/lib/apiError";
import { uiText } from "@/lib/uiText";

import { ConfigurationFields, type ConfigurationFieldsDensity } from "./ConfigurationFields";
import { DograhProviderSetup } from "./DograhAccountConnect";
import { LLMFallbackEditor } from "./LLMFallbackEditor";
import type { WorkflowModelOverride } from "./useWorkflowModelOverride";

/** One agent-owned configuration, shared between the canvas and settings views. */
export function WorkflowModelPicker({ model, density = "full", fields }: {
    model: WorkflowModelOverride;
    density?: ConfigurationFieldsDensity;
    fields?: string[];
}) {
    const { can } = useAccess();
    const [initializing, setInitializing] = useState(false);
    const { configuration, catalog, connections, loading, loadError, reload, error, saving } = model;
    if (loading && !catalog) return <p className="text-sm text-muted-foreground">{uiText("Loading model settings…")}</p>;
    if (loadError || !catalog || !configuration) return <div role="alert" className="space-y-2 rounded-md border border-destructive/40 p-3 text-sm text-destructive">
        {loadError || uiText("Failed to load model settings")}
        <div><Button type="button" size="sm" variant="outline" onClick={() => void reload()}>{uiText("Retry")}</Button></div>
    </div>;

    const setup = !model.configured && !model.edited;
    return <div className={density === "compact" ? "space-y-3" : "space-y-4"}>
        {model.binding.kind === "none" && <DograhProviderSetup reload={reload} />}
        {setup && <div role="status" className="space-y-2 rounded-md border bg-muted/30 p-3 text-sm">
            <p>{model.binding.kind === "none" ? uiText("This agent needs model settings.") : uiText("The saved settings are unavailable. Review the replacement before saving.")}
                {" "}{uiText("Choose a provider for each service. Suggestions stay unsaved until you edit or accept them.")}</p>
            {!model.incomplete && <Button type="button" size="sm" variant="outline" onClick={() => model.edit(configuration)}>{uiText("Use these settings")}</Button>}
        </div>}
        {model.setupIssue && !setup && <p role="status" className="text-sm text-muted-foreground">{model.setupIssue}</p>}
        <ConfigurationFields configuration={configuration} catalog={catalog} connections={connections} modeDrafts={model.modeDrafts}
            onChange={model.edit} onConnectionAdded={model.addConnection} density={density} fields={fields}
            llmActions={<LLMFallbackEditor configuration={configuration} catalog={catalog} connections={connections} onChange={model.edit} />} />
        {error && <div role="alert" className="flex flex-wrap items-center gap-2 text-xs text-destructive">
            <span>{error}</span>
            {model.dirty && <Button type="button" size="sm" variant="outline" className="h-6 px-2 text-xs" disabled={saving} onClick={model.retry}>{uiText("Retry")}</Button>}
        </div>}
        <p className="inline-flex items-center gap-2 text-xs text-muted-foreground">
            {saving ? <><Loader2 className="h-3 w-3 animate-spin" />{uiText("Saving to draft…")}</>
                : <span>{uiText("Manage shared credentials in")} <Link href="/provider-connections" className="underline underline-offset-2">{uiText("Providers")}</Link>.</span>}
        </p>
        {model.onWorkspaceInitialized && model.configured && !model.incomplete && !model.edited && !saving && can(Perm.CREDENTIALS_MANAGE) &&
            <details className="space-y-2 rounded-md border p-3 text-sm">
                <summary className="cursor-pointer font-medium">{uiText("Set up workspace services")}</summary>
                <p className="text-muted-foreground">{uiText("Copy these settings once for knowledge base indexing, new agents and agents without model settings. Agents with saved settings keep their own copies.")}</p>
                <Button type="button" variant="outline" size="sm" disabled={initializing} onClick={async () => {
                    setInitializing(true);
                    try {
                        const result = await initializeWorkspaceServices({ body: configuration });
                        if (result.error) throw new Error(detailFromError(result.error, uiText("Workspace setup failed")));
                        await model.onWorkspaceInitialized?.();
                        toast.success(uiText("Workspace services configured"));
                    } catch (cause) {
                        toast.error(cause instanceof Error ? cause.message : uiText("Workspace setup failed"));
                    } finally { setInitializing(false); }
                }}>{uiText("Initialize workspace services")}</Button>
            </details>}
    </div>;
}
