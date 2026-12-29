'use client';

import { Check, History, Loader2, Pencil, Trash2, X } from 'lucide-react';
import { useCallback, useEffect, useState } from 'react';

import { deleteBuilderConversationApiV1WorkflowBuilderSessionIdDelete, listBuilderConversationsApiV1WorkflowBuilderConversationsGet, renameBuilderConversationApiV1WorkflowBuilderSessionIdPatch } from '@/client/sdk.gen';
import type { BuilderConversation } from '@/client/types.gen';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle, SheetTrigger } from '@/components/ui/sheet';
import { detailFromError } from '@/lib/apiError';
import { uiText } from "@/lib/uiText";

export function formatConversationDate(value: string): string {
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? '' : date.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
}

/**
 * The user's own builder conversations for this agent, or, on the create page,
 * the ones whose agent was never saved. A past conversation opens read-only.
 */
export function ConversationHistory({ workflowId, currentId, disabled, getAccessToken, onOpen, onOpened, onDeleted }: {
    workflowId?: number;
    currentId: string;
    disabled?: boolean;
    getAccessToken: () => Promise<string | null>;
    onOpen: (conversation: BuilderConversation) => void;
    onOpened?: () => void;
    onDeleted?: (id: string) => void;
}) {
    const [open, setOpen] = useState(false);
    const [items, setItems] = useState<BuilderConversation[] | null>(null);
    const [error, setError] = useState<string | null>(null);
    const [renaming, setRenaming] = useState<{ id: string; title: string } | null>(null);
    const [confirming, setConfirming] = useState<string | null>(null);
    const [working, setWorking] = useState<string | null>(null);

    const load = useCallback(async () => {
        setError(null);
        try {
            const token = await getAccessToken();
            const result = await listBuilderConversationsApiV1WorkflowBuilderConversationsGet({ query: { workflow_id: workflowId }, headers: { Authorization: `Bearer ${token}` } });
            if (result.error) throw new Error(detailFromError(result.error, uiText("Could not load your conversations.")));
            setItems(result.data?.conversations ?? []);
        } catch (err) { setError(err instanceof Error ? err.message : uiText("Could not load your conversations.")); }
    }, [getAccessToken, workflowId]);

    useEffect(() => { if (open) { setItems(null); void load(); } }, [open, load]);

    const rename = async () => {
        if (!renaming?.title.trim()) return;
        setWorking(renaming.id); setError(null);
        try {
            const token = await getAccessToken();
            const result = await renameBuilderConversationApiV1WorkflowBuilderSessionIdPatch({ path: { session_id: renaming.id }, body: { title: renaming.title.trim() }, headers: { Authorization: `Bearer ${token}` } });
            if (result.error) throw new Error(detailFromError(result.error, uiText("Could not rename this conversation.")));
            setItems(current => current?.map(item => item.id === renaming.id ? { ...item, title: renaming.title.trim() } : item) ?? null);
            setRenaming(null);
        } catch (err) { setError(err instanceof Error ? err.message : uiText("Could not rename this conversation.")); }
        finally { setWorking(null); }
    };
    const remove = async (id: string) => {
        setWorking(id); setError(null);
        try {
            const token = await getAccessToken();
            const result = await deleteBuilderConversationApiV1WorkflowBuilderSessionIdDelete({ path: { session_id: id }, headers: { Authorization: `Bearer ${token}` } });
            if (result.error) throw new Error(detailFromError(result.error, uiText("Could not delete this conversation.")));
            setItems(current => current?.filter(item => item.id !== id) ?? null);
            setConfirming(null);
            onDeleted?.(id);
        } catch (err) { setError(err instanceof Error ? err.message : uiText("Could not delete this conversation.")); }
        finally { setWorking(null); }
    };

    return <Sheet open={open} onOpenChange={value => { setOpen(value); if (value) onOpened?.(); }}>
        <SheetTrigger asChild><Button variant="outline" size="sm" disabled={disabled}><History className="mr-2 h-4 w-4" />{uiText("History")}</Button></SheetTrigger>
        <SheetContent className="flex w-full flex-col gap-0 sm:max-w-md">
            <SheetHeader>
                <SheetTitle>{uiText("Conversation history")}</SheetTitle>
                <SheetDescription>{workflowId ? uiText("Your builder conversations for this agent. Only you can see them.") : uiText("Conversations whose agent was never saved. Only you can see them.")}</SheetDescription>
            </SheetHeader>
            <div className="min-h-0 flex-1 space-y-2 overflow-y-auto px-4 pb-4">
                {error && <p role="alert" className="rounded-md border border-destructive/30 bg-destructive/5 p-3 text-sm text-destructive">{error}</p>}
                {items === null && !error && <p className="flex items-center gap-2 text-sm text-muted-foreground"><Loader2 className="h-4 w-4 animate-spin" />{uiText("Loading conversations…")}</p>}
                {items?.length === 0 && <p className="text-sm text-muted-foreground">{uiText("No earlier conversations yet.")}</p>}
                {items?.map(item => <article key={item.id} className={`rounded-lg border p-3 text-sm ${item.id === currentId ? 'border-primary/50 bg-primary/5' : ''}`}>
                    {renaming?.id === item.id ? <form className="flex items-center gap-2" onSubmit={event => { event.preventDefault(); void rename(); }}>
                        <Input autoFocus aria-label={uiText("Conversation title")} maxLength={200} value={renaming.title} onChange={event => setRenaming({ id: item.id, title: event.target.value })} />
                        <Button type="submit" size="icon" variant="ghost" aria-label={uiText("Save title")} disabled={working === item.id || !renaming.title.trim()}><Check className="h-4 w-4" /></Button>
                        <Button type="button" size="icon" variant="ghost" aria-label={uiText("Cancel renaming")} onClick={() => setRenaming(null)}><X className="h-4 w-4" /></Button>
                    </form> : <button type="button" className="block w-full text-left" onClick={() => { setOpen(false); onOpen(item); }}>
                        <span className="block font-medium break-words">{item.title}</span>
                        <span className="mt-1 block text-xs text-muted-foreground">{formatConversationDate(item.last_activity_at)} · {item.changes_summary ?? uiText("No changes")}{item.id === currentId ? uiText(" · Showing now") : item.status === 'open' ? uiText(" · Open") : ''}</span>
                    </button>}
                    {renaming?.id !== item.id && <div className="mt-2 flex items-center gap-1">
                        {confirming === item.id ? <>
                            <span className="mr-1 text-xs text-muted-foreground">{uiText("Delete this conversation? The agent is not changed.")}</span>
                            <Button size="sm" variant="destructive" disabled={working === item.id} onClick={() => void remove(item.id)}>{uiText("Delete")}</Button>
                            <Button size="sm" variant="ghost" onClick={() => setConfirming(null)}>{uiText("Cancel")}</Button>
                        </> : <>
                            <Button size="sm" variant="ghost" aria-label={`Rename ${item.title}`} onClick={() => setRenaming({ id: item.id, title: item.title })}><Pencil className="mr-1 h-3 w-3" />{uiText("Rename")}</Button>
                            <Button size="sm" variant="ghost" aria-label={`Delete ${item.title}`} onClick={() => setConfirming(item.id)}><Trash2 className="mr-1 h-3 w-3" />{uiText("Delete")}</Button>
                        </>}
                    </div>}
                </article>)}
            </div>
        </SheetContent>
    </Sheet>;
}
