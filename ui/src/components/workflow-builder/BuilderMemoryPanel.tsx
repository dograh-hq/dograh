'use client';

import { ChevronDown, ExternalLink, Loader2 } from 'lucide-react';
import Link from 'next/link';
import { useEffect, useId, useState } from 'react';

import { updateBuilderMemoryApiV1WorkflowBuilderWorkflowWorkflowIdMemoryPatch } from '@/client/sdk.gen';
import type { BuilderChecklistItem, BuilderMemory, BuilderNotes } from '@/client/types.gen';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { Textarea } from '@/components/ui/textarea';
import { detailFromError } from '@/lib/apiError';
import { uiText } from "@/lib/uiText";

const NOTE_SECTIONS: { key: keyof BuilderNotes; label: string; hint: string }[] = [
    { key: 'purpose', label: uiText("Purpose and business"), hint: uiText("What this agent is for.") },
    { key: 'decisions', label: uiText("Decisions and constraints"), hint: uiText("Rules you have stated that every future change must keep.") },
    { key: 'findings', label: uiText("Findings from tests and calls"), hint: uiText("What you learned from trying the agent.") },
];
const NOTES_LIMIT = 2000;

const size = (notes: BuilderNotes) => NOTE_SECTIONS.reduce((total, section) => total + (notes[section.key]?.length ?? 0), 0);

/**
 * What the builder keeps about the agent between conversations: a setup
 * checklist of connections and settings still open, and short notes. Both are
 * loaded into every new conversation, and the user can edit them here.
 */
export function BuilderMemoryPanel({ workflowId, checklist, notes, disabled, getAccessToken, onChange, onToggle }: {
    workflowId?: number;
    checklist: BuilderChecklistItem[];
    notes: BuilderNotes;
    disabled?: boolean;
    getAccessToken: () => Promise<string | null>;
    onChange: (memory: BuilderMemory) => void;
    onToggle?: (status: 'open' | 'done') => void;
}) {
    const [draft, setDraft] = useState<BuilderNotes>(notes);
    const [editing, setEditing] = useState(false);
    const [saving, setSaving] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const notesId = useId();
    // Follow the server while the user is not editing.
    useEffect(() => { if (!editing) setDraft(notes); }, [notes, editing]);

    const open = checklist.filter(item => item.status === 'open');
    const hasNotes = size(notes) > 0;
    if (!checklist.length && !hasNotes) return null;

    const update = async (body: { notes?: BuilderNotes; checklist?: Record<string, 'open' | 'done'> }) => {
        if (!workflowId) return false;
        setSaving(true); setError(null);
        try {
            const token = await getAccessToken();
            const result = await updateBuilderMemoryApiV1WorkflowBuilderWorkflowWorkflowIdMemoryPatch({ path: { workflow_id: workflowId }, body, headers: { Authorization: `Bearer ${token}` } });
            if (result.error) throw new Error(detailFromError(result.error, uiText("Could not save this change.")));
            if (result.data) onChange(result.data);
            return true;
        } catch (err) { setError(err instanceof Error ? err.message : uiText("Could not save this change.")); return false; }
        finally { setSaving(false); }
    };

    return <section aria-label={uiText("Agent setup and notes")} className="mx-4 mt-4 space-y-3 rounded-xl border bg-background p-3 text-sm md:mx-7">
        {!!checklist.length && <details open={open.length > 0} className="group">
            <summary className="flex cursor-pointer list-none items-center justify-between gap-2 font-medium">
                <span>{uiText("Setup checklist")}<span className="ml-2 rounded-full bg-muted px-2 py-0.5 text-xs font-normal text-muted-foreground">{open.length ? `${open.length} open` : uiText("All done")}</span></span>
                <ChevronDown className="h-4 w-4 text-muted-foreground transition-transform group-open:rotate-180" />
            </summary>
            <ul className="mt-3 space-y-2">
                {checklist.map(item => <li key={item.id} className="flex items-start gap-2">
                    <Checkbox id={`${notesId}-${item.id}`} className="mt-0.5" checked={item.status === 'done'} disabled={disabled || saving || !workflowId}
                        onCheckedChange={checked => { const status = checked ? 'done' : 'open'; onToggle?.(status); void update({ checklist: { [item.id]: status } }); }} />
                    <label htmlFor={`${notesId}-${item.id}`} className={`min-w-0 flex-1 break-words leading-5 ${item.status === 'done' ? 'text-muted-foreground line-through' : ''}`}>{item.text}</label>
                    {item.href && item.status === 'open' && <Link href={item.href} className="inline-flex shrink-0 items-center gap-1 text-xs text-muted-foreground underline hover:text-foreground">{uiText("Open")}<ExternalLink className="h-3 w-3" /></Link>}
                </li>)}
            </ul>
            {!workflowId && <p className="mt-2 text-xs text-muted-foreground">{uiText("You can tick items off once the agent is saved.")}</p>}
        </details>}
        {(hasNotes || editing) && <details className="group" open={editing || undefined}>
            <summary className="flex cursor-pointer list-none items-center justify-between gap-2 font-medium">
                <span>{uiText("Agent notes")}<span className="ml-2 text-xs font-normal text-muted-foreground">{uiText("What the builder remembers about this agent")}</span></span>
                <ChevronDown className="h-4 w-4 text-muted-foreground transition-transform group-open:rotate-180" />
            </summary>
            <div className="mt-3 space-y-3">
                {NOTE_SECTIONS.map(section => editing ? <div key={section.key} className="space-y-1">
                    <label htmlFor={`${notesId}-${section.key}`} className="text-xs font-medium">{section.label}</label>
                    <Textarea id={`${notesId}-${section.key}`} value={draft[section.key] ?? ''} placeholder={section.hint} disabled={saving} className="min-h-[72px] text-sm"
                        onChange={event => setDraft(current => ({ ...current, [section.key]: event.target.value }))} />
                </div> : !!notes[section.key] && <div key={section.key}>
                    <h3 className="text-xs font-medium">{section.label}</h3>
                    <p className="mt-1 whitespace-pre-wrap break-words text-muted-foreground">{notes[section.key]}</p>
                </div>)}
                {editing ? <div className="flex flex-wrap items-center gap-2">
                    <Button size="sm" disabled={saving || size(draft) > NOTES_LIMIT} onClick={async () => { if (await update({ notes: draft })) setEditing(false); }}>{saving && <Loader2 className="mr-2 h-3 w-3 animate-spin" />}{uiText("Save notes")}</Button>
                    <Button size="sm" variant="ghost" disabled={saving} onClick={() => { setDraft(notes); setEditing(false); }}>{uiText("Cancel")}</Button>
                    <span className={`text-xs ${size(draft) > NOTES_LIMIT ? 'text-destructive' : 'text-muted-foreground'}`}>{size(draft)} / {NOTES_LIMIT} {uiText("characters")}</span>
                </div> : workflowId && <Button size="sm" variant="outline" disabled={disabled} onClick={() => setEditing(true)}>{uiText("Edit notes")}</Button>}
            </div>
        </details>}
        {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
    </section>;
}
