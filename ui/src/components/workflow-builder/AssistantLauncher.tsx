'use client';

import { Sparkles } from 'lucide-react';
import { usePathname } from 'next/navigation';
import posthog from 'posthog-js';
import { useState } from 'react';

import { Button } from '@/components/ui/button';
import { Sheet, SheetContent, SheetDescription, SheetTitle } from '@/components/ui/sheet';
import { AGENT_SAVED_EVENT, assistantPage } from '@/components/workflow-builder/assistantContext';
import { WorkflowBuilder } from '@/components/workflow-builder/WorkflowBuilder';
import { PostHogEvent } from '@/constants/posthog-events';
import { uiText } from "@/lib/uiText";

/**
 * Opens the assistant beside any page. On a page about one agent the
 * conversation is that agent's, the same one its editor shows. Elsewhere it is
 * a conversation with no agent open. The assistant is not told which page it
 * was opened from: it reads the request and decides who should take it.
 */
export function AssistantLauncher() {
    const pathname = usePathname();
    const [open, setOpen] = useState(false);
    const page = assistantPage(pathname ?? '');
    if (!page) return null;
    return <>
        <Button variant="outline" size="sm" aria-label={uiText("Ask Dograh")} onClick={() => {
            setOpen(true);
            posthog.capture(PostHogEvent.ASSISTANT_OPENED, { page: page.kind, workflow_id: page.workflow_id ?? null });
        }}>
            <Sparkles className="h-4 w-4" aria-hidden />
            <span className="hidden sm:inline">{uiText("Ask Dograh")}</span>
        </Button>
        <Sheet open={open} onOpenChange={setOpen}>
            <SheetContent side="right" className="w-full gap-0 overflow-y-auto p-5 pt-12 sm:max-w-2xl">
                <SheetTitle className="sr-only">{uiText("Dograh assistant")}</SheetTitle>
                <SheetDescription className="sr-only">{uiText("Ask about your agents, calls and setup, or describe what you need.")}</SheetDescription>
                {/* Keyed by agent, so an earlier conversation being read is not carried to the next agent's page. */}
                {open && <WorkflowBuilder key={page.workflow_id ?? 'account'} surface="assistant" workflowId={page.workflow_id ?? undefined}
                    onSaved={async () => { window.dispatchEvent(new CustomEvent(AGENT_SAVED_EVENT, { detail: page.workflow_id })); }} />}
            </SheetContent>
        </Sheet>
    </>;
}
