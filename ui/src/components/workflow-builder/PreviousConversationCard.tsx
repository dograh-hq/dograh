'use client';

import { ChevronDown, Loader2 } from 'lucide-react';
import { useState } from 'react';

import { getBuilderSessionApiV1WorkflowBuilderSessionIdGet } from '@/client/sdk.gen';
import type { BuilderConversation, BuilderMessage } from '@/client/types.gen';
import { Button } from '@/components/ui/button';
import { formatConversationDate } from '@/components/workflow-builder/ConversationHistory';
import { detailFromError } from '@/lib/apiError';
import { uiText } from "@/lib/uiText";

/**
 * Shown above a fresh conversation so starting over never looks like lost
 * work: the last conversation's title, date and what it changed, expandable in
 * place. Its messages are loaded only when the user asks to see them.
 */
export function PreviousConversationCard({ previous, disabled, getAccessToken, onOpen }: {
    previous: BuilderConversation;
    disabled?: boolean;
    getAccessToken: () => Promise<string | null>;
    onOpen: () => void;
}) {
    const [expanded, setExpanded] = useState(false);
    const [messages, setMessages] = useState<BuilderMessage[] | null>(null);
    const [error, setError] = useState<string | null>(null);

    const toggle = async () => {
        const next = !expanded;
        setExpanded(next);
        if (!next || messages) return;
        setError(null);
        try {
            const token = await getAccessToken();
            const result = await getBuilderSessionApiV1WorkflowBuilderSessionIdGet({ path: { session_id: previous.id }, headers: { Authorization: `Bearer ${token}` } });
            if (result.error) throw new Error(detailFromError(result.error, uiText("Could not load the previous conversation.")));
            setMessages((result.data?.messages ?? []).filter(message => message.content));
        } catch (err) { setError(err instanceof Error ? err.message : uiText("Could not load the previous conversation.")); }
    };

    return <article aria-label={uiText("Previous conversation")} className="rounded-xl border bg-background p-4 text-left text-sm">
        <button type="button" className="flex w-full items-start justify-between gap-3 text-left" aria-expanded={expanded} onClick={() => void toggle()}>
            <span className="min-w-0">
                <span className="block text-xs font-medium text-muted-foreground">{uiText("Previous conversation")}</span>
                <span className="mt-1 block font-medium break-words">{previous.title}</span>
                <span className="mt-1 block text-xs text-muted-foreground">{formatConversationDate(previous.last_activity_at)} · {previous.changes_summary ?? uiText("No changes")}</span>
            </span>
            <ChevronDown className={`mt-1 h-4 w-4 shrink-0 text-muted-foreground transition-transform ${expanded ? 'rotate-180' : ''}`} />
        </button>
        {expanded && <div className="mt-3 space-y-3 border-t pt-3">
            {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
            {!messages && !error && <p className="flex items-center gap-2 text-xs text-muted-foreground"><Loader2 className="h-3 w-3 animate-spin" />{uiText("Loading…")}</p>}
            {messages?.length === 0 && <p className="text-xs text-muted-foreground">{uiText("This conversation has no messages.")}</p>}
            {!!messages?.length && <div className="max-h-64 space-y-2 overflow-y-auto">
                {messages.map(message => <p key={message.id} className="whitespace-pre-wrap break-words text-xs leading-5">
                    <span className="font-medium">{message.role === 'user' ? uiText("You: ") : 'Dograh: '}</span><span className="text-muted-foreground">{message.content}</span>
                </p>)}
            </div>}
            <Button size="sm" variant="outline" disabled={disabled} onClick={onOpen}>{uiText("Open this conversation")}</Button>
        </div>}
        <p className="mt-3 text-xs text-muted-foreground">{uiText("A new conversation starts after a few idle hours. The builder keeps what matters in the agent notes.")}</p>
    </article>;
}
