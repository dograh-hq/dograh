"use client";

import { Archive, ChevronRight, ExternalLink, Pencil, Plus, RotateCcw } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { toast } from "sonner";

import { archiveProviderConnection, restoreProviderConnection } from "@/client/sdk.gen";
import { LIST_ROW_ACTIONS_CLASS, LIST_ROW_CLASS, LIST_ROW_TARGET_CLASS } from "@/components/layout/ListRow";
import { PageLayout, PageSection } from "@/components/layout/PageLayout";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Skeleton } from "@/components/ui/skeleton";
import { useOrgConfig } from "@/context/OrgConfigContext";
import { detailFromError } from "@/lib/apiError";
import { uiText } from "@/lib/uiText";

import { connectionProviders } from "./configuration";
import { DograhProviderSetup } from "./DograhAccountConnect";
import { useModelConnections } from "./useModelConnections";

export default function ProviderConnectionsManager({ docsUrl }: { docsUrl?: string }) {
    const { catalog, connections, loading, error, reload } = useModelConnections({ includeArchived: true });
    const { refreshConfig } = useOrgConfig();
    const [archive, setArchive] = useState<{ uuid: string; name: string } | null>(null);
    const [busy, setBusy] = useState(false);
    const [actionError, setActionError] = useState<string | null>(null);
    const [archivedOpen, setArchivedOpen] = useState(false);
    const [restoringUuid, setRestoringUuid] = useState<string | null>(null);

    const refresh = async () => { await reload(); await refreshConfig(); };
    const activeConnections = connections.filter(item => item.is_active);
    const archivedItems = connections.filter(item => !item.is_active);
    const providers = catalog ? connectionProviders(catalog) : {};

    const restore = async (uuid: string) => {
        setBusy(true); setRestoringUuid(uuid); setActionError(null);
        try {
            const response = await restoreProviderConnection({ path: { connection_uuid: uuid } });
            if (response.error) throw new Error(detailFromError(response.error, uiText("Unable to restore this item")));
            await refresh(); toast.success(uiText("Restored"));
        } catch (cause) { setActionError(cause instanceof Error ? cause.message : uiText("Unable to restore this item")); }
        finally { setBusy(false); setRestoringUuid(null); }
    };

    return <PageLayout title={uiText("Providers")}
        description={<>{uiText("Connect provider accounts here, then choose them in each agent’s model settings.")}
            {docsUrl && <> <a href={docsUrl} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-1 underline">{uiText("Learn more")}<ExternalLink className="h-3 w-3" /></a></>}</>}
    >
        <DograhProviderSetup reload={reload} />
        <PageSection title={uiText("Provider Connections")} description={uiText("Add multiple accounts from any provider, including Dograh.")}
            actions={<Button asChild><Link href="/provider-connections/new"><Plus className="h-4 w-4" />{uiText("Add Provider")}</Link></Button>}>
            {loading && !catalog && <div className="grid gap-3"><Skeleton className="h-24 w-full" /><Skeleton className="h-24 w-full" /></div>}
            {(error || actionError) && <div role="alert" className="flex items-center justify-between gap-3 rounded-md border border-destructive/40 p-4 text-sm text-destructive">
                <span>{actionError || error}</span>{error && <Button type="button" size="sm" variant="outline" onClick={() => void reload()}>{uiText("Retry")}</Button>}
            </div>}
            {catalog && <>
                {activeConnections.length === 0 && <p className="rounded-md border border-dashed p-6 text-sm text-muted-foreground">{uiText("No provider connections yet. Add a provider to get started.")}</p>}
                <div className="space-y-4">
                    {activeConnections.map(connection => {
                        const entry = providers[connection.provider];
                        return <div key={connection.uuid} className={LIST_ROW_CLASS}>
                            <div className="min-w-0 flex-1 space-y-1">
                                <h3 className="truncate font-medium"><Link href={`/provider-connections/${connection.uuid}`} className={LIST_ROW_TARGET_CLASS}>{connection.name}</Link></h3>
                                <p className="text-sm text-muted-foreground">{entry?.title || connection.provider}</p>
                            </div>
                            <div className={LIST_ROW_ACTIONS_CLASS}>
                                <Button asChild variant="ghost" size="sm"><Link href={`/provider-connections/${connection.uuid}`}><Pencil className="h-3.5 w-3.5" />{uiText("Edit")}</Link></Button>
                                <Button type="button" variant="ghost" size="sm" onClick={() => { setActionError(null); setArchive({ uuid: connection.uuid, name: connection.name }); }}>{uiText("Archive")}</Button>
                            </div>
                        </div>;
                    })}
                </div>
                {archivedItems.length > 0 && <Collapsible open={archivedOpen} onOpenChange={setArchivedOpen}>
                    <CollapsibleTrigger asChild>
                        <button type="button" aria-label={uiText("Toggle Archived")} className="group flex w-full items-center gap-2.5 rounded-md px-2 py-2 text-left transition-colors hover:bg-accent">
                            <ChevronRight size={16} className={`shrink-0 text-muted-foreground transition-transform duration-200 ${archivedOpen ? "rotate-90" : ""}`} />
                            <Archive size={16} className="shrink-0 text-muted-foreground" />
                            <span className="font-medium text-muted-foreground">{uiText("Archived")}</span>
                            <Badge variant="secondary" className="ml-1 font-normal">{archivedItems.length}</Badge>
                        </button>
                    </CollapsibleTrigger>
                    <CollapsibleContent className="space-y-3 pt-3">
                        {archivedItems.map(item => {
                            return <div key={item.uuid} className="flex flex-col justify-between gap-3 rounded-lg border p-4 sm:flex-row sm:items-center">
                                <div className="min-w-0 flex-1 space-y-1">
                                    <div className="opacity-60">
                                        <h3 className="font-medium">{item.name}</h3>
                                        <p className="text-sm text-muted-foreground">{providers[item.provider]?.title || item.provider}</p>
                                    </div>
                                </div>
                                <div className="flex w-full flex-wrap items-center justify-end gap-1 sm:w-auto">
                                    <Button type="button" variant="outline" size="sm" disabled={busy || loading} onClick={() => void restore(item.uuid)}>
                                        <RotateCcw className="h-3.5 w-3.5" />{restoringUuid === item.uuid ? uiText("Restoring…") : uiText("Restore")}
                                    </Button>
                                </div>
                            </div>;
                        })}
                    </CollapsibleContent>
                </Collapsible>}
                <Dialog open={archive !== null} onOpenChange={open => { if (!open && !busy) setArchive(null); }}>
                    <DialogContent onOpenAutoFocus={() => undefined}>
                        <DialogHeader>
                            <DialogTitle>{uiText("Archive")} {archive?.name}?</DialogTitle>
                            <DialogDescription>
                                {uiText("Archived providers are unavailable for future runs. First replace this provider in workspace services and in the draft and published versions of active agents. If a campaign is pinned to a version that uses this provider, finish the campaign or update its pinned version first.")}
                            </DialogDescription>
                        </DialogHeader>
                        {actionError && <p role="alert" className="text-sm text-destructive">{actionError}</p>}
                        <div className="flex justify-end gap-2"><Button variant="outline" disabled={busy} onClick={() => setArchive(null)}>{uiText("Cancel")}</Button>
                            <Button disabled={busy} onClick={async () => {
                                if (!archive) return;
                                setBusy(true); setActionError(null);
                                try {
                                    const result = await archiveProviderConnection({ path: { connection_uuid: archive.uuid } });
                                    if (result.error) throw new Error(detailFromError(result.error, uiText("Unable to archive this item")));
                                    setArchive(null); await refresh(); toast.success(uiText("Archived"));
                                } catch (cause) { setActionError(cause instanceof Error ? cause.message : uiText("Unable to archive this item")); }
                                finally { setBusy(false); }
                            }}>{busy ? uiText("Archiving…") : uiText("Archive")}</Button>
                        </div>
                    </DialogContent>
                </Dialog>
            </>}
        </PageSection>
    </PageLayout>;
}
