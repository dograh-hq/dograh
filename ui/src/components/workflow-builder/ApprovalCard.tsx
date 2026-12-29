'use client';

import { useId, useState } from 'react';

import type { BuilderInterrupt, BuilderToolApproval } from '@/client/types.gen';
import { Button } from '@/components/ui/button';
import { Textarea } from '@/components/ui/textarea';
import { uiText } from "@/lib/uiText";

const CATEGORY_LABELS: Record<string, string> = {
    http_api: uiText("API call"),
    transfer_call: uiText("Call transfer"),
    transfer_agent: uiText("Agent transfer"),
    end_call: uiText("End call"),
    calculator: 'Calculator',
    mcp: uiText("MCP server"),
};

type Action = NonNullable<BuilderInterrupt['action']>;

const ACTIONS: Record<Action, { approve: string; note: string; reject: string }> = {
    create_tool: {
        approve: 'Approve & create',
        note: uiText("Approving adds this tool to your account so the agent can use it."),
        reject: uiText("For example, point it at a different endpoint, or leave this tool out."),
    },
    update_tool: {
        approve: uiText("Approve edit"),
        note: uiText("Approving updates the tool for every agent that uses it."),
        reject: uiText("For example, create a separate tool instead of editing the shared one."),
    },
    update_agent_settings: {
        approve: uiText("Approve change"),
        note: uiText("Approving changes these settings for this agent."),
        reject: uiText("For example, keep the current voice, or try a different one."),
    },
    replace_agent: {
        approve: uiText("Replace this agent"),
        note: uiText("Approving rewrites this agent. You can undo it afterwards."),
        reject: uiText("For example, change only the greeting, or say you want a separate agent."),
    },
};

function toolCategory(tool: Record<string, unknown> | null | undefined): string | undefined {
    const category = tool?.category;
    if (typeof category === 'string') return category;
    const definition = tool?.definition;
    if (definition && typeof definition === 'object' && 'type' in definition) {
        const type = (definition as { type?: unknown }).type;
        if (typeof type === 'string') return type;
    }
    return undefined;
}

function show(value: unknown): string {
    if (value === null || value === undefined || value === '') return 'Not set';
    return typeof value === 'string' ? value : JSON.stringify(value);
}

/**
 * One approval card for every change the builder makes outside the agent's
 * draft: creating or editing a tool, changing voice or model settings, or
 * replacing a saved agent. Nothing changes until the user approves; rejecting
 * sends the builder the reason instead.
 */
export function ApprovalCard({ interrupt, disabled, onSubmit }: {
    interrupt: BuilderInterrupt;
    disabled: boolean;
    onSubmit: (approval: BuilderToolApproval) => void;
}) {
    const [feedback, setFeedback] = useState('');
    const [rejecting, setRejecting] = useState(false);
    const feedbackId = useId();
    const action = (interrupt.action ?? 'create_tool') as Action;
    const labels = ACTIONS[action];
    const decide = (decision: 'approve' | 'deny') => onSubmit({
        interrupt_id: interrupt.id,
        decision,
        feedback: decision === 'deny' ? feedback.trim() : '',
    });
    const tool = interrupt.tool as Record<string, unknown> | null | undefined;
    const category = toolCategory(tool);
    const details = interrupt.details ?? [];

    return <article className="min-w-0 space-y-4 rounded-xl border bg-background p-4 text-sm leading-5 sm:p-5" aria-label={uiText("Change awaiting approval")}>
        <header className="space-y-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
                <h2 className="font-semibold break-words">{interrupt.title ?? uiText("Approve this change")}</h2>
                {category && <span className="rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground">{CATEGORY_LABELS[category] ?? category}</span>}
            </div>
            {interrupt.plain_language && <p className="whitespace-pre-wrap break-words text-muted-foreground">{interrupt.plain_language}</p>}
        </header>
        {!!details.length && <dl className="divide-y rounded-lg border">
            {details.map((detail, index) => <div key={index} className="grid gap-1 px-3 py-2 sm:grid-cols-[minmax(0,1fr)_minmax(0,2fr)]">
                <dt className="font-medium break-words">{detail.label}</dt>
                <dd className="break-words text-muted-foreground">{detail.before !== undefined && detail.before !== null || detail.after !== undefined && detail.after !== null
                    ? <><span className="line-through">{show(detail.before)}</span>{' → '}<span className="text-foreground">{show(detail.after)}</span></>
                    : show(detail.value)}</dd>
            </div>)}
        </dl>}
        {(interrupt.warning || typeof interrupt.used_by_count === 'number') && <div className="rounded-lg border border-amber-500/30 bg-amber-500/5 px-3 py-2 text-xs leading-5">
            {interrupt.warning}{typeof interrupt.used_by_count === 'number' ? ` Used by ${interrupt.used_by_count} ${interrupt.used_by_count === 1 ? 'agent' : 'agents'}.` : ''}
        </div>}
        {tool && <details className="group">
            <summary className="cursor-pointer text-xs font-medium text-muted-foreground hover:text-foreground">{uiText("Tool definition")}</summary>
            <div className="mt-3 border-l-2 pl-3">
                {interrupt.tool_uuid && <p className="mb-2 text-xs text-muted-foreground">{uiText("Tool ID:")} {interrupt.tool_uuid}</p>}
                <pre className="overflow-x-auto whitespace-pre-wrap break-words text-xs leading-5">{JSON.stringify(tool, null, 2)}</pre>
            </div>
        </details>}
        <div className="space-y-3 border-t pt-4">
            {rejecting ? <>
                <label htmlFor={feedbackId} className="text-xs font-medium">{uiText("What should change? (optional)")}</label>
                <Textarea id={feedbackId} autoFocus value={feedback} onChange={event => setFeedback(event.target.value)} maxLength={12000} disabled={disabled} placeholder={labels.reject} />
                <div className="flex flex-wrap gap-2">
                    <Button type="button" disabled={disabled} onClick={() => decide('deny')}>{uiText("Send feedback")}</Button>
                    <Button type="button" variant="ghost" disabled={disabled} onClick={() => { setFeedback(''); setRejecting(false); }}>{uiText("Cancel")}</Button>
                </div>
            </> : <div className="flex flex-wrap gap-2">
                <Button type="button" disabled={disabled} onClick={() => decide('approve')}>{labels.approve}</Button>
                <Button type="button" variant="outline" disabled={disabled} onClick={() => setRejecting(true)}>{uiText("Reject")}</Button>
            </div>}
            <p className="text-xs text-muted-foreground">{labels.note}</p>
        </div>
    </article>;
}
