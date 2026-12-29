'use client';

import { ArrowUp, Loader2, Play, Plus, RotateCcw, Square, Undo2 } from 'lucide-react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import posthog from 'posthog-js';
import { useEffect, useRef, useState } from 'react';

import { continueBuilderConversationApiV1WorkflowBuilderSessionIdContinuePost, getBuilderSessionApiV1WorkflowBuilderSessionIdGet, openWorkflowBuilderSessionApiV1WorkflowBuilderWorkflowWorkflowIdSessionPost, restoreBuilderStartApiV1WorkflowBuilderSessionIdRestorePost, saveBuilderSessionApiV1WorkflowBuilderSessionIdSavePost, undoBuilderEditApiV1WorkflowBuilderSessionIdUndoPost } from '@/client/sdk.gen';
import type { BuilderConversation, BuilderSession, BuilderTurnRequest, CallBrief } from '@/client/types.gen';
import { useModelSetup } from '@/components/onboarding/useModelSetup';
import { Button } from '@/components/ui/button';
import { Textarea } from '@/components/ui/textarea';
import { ApprovalCard } from '@/components/workflow-builder/ApprovalCard';
import { ACCOUNT_STARTERS, AGENT_STARTERS, type Starter } from '@/components/workflow-builder/assistantContext';
import { BuilderDograhGate } from '@/components/workflow-builder/BuilderDograhGate';
import { BuilderMemoryPanel } from '@/components/workflow-builder/BuilderMemoryPanel';
import { BUILDER_STARTERS,BuilderPromptPlaceholder } from '@/components/workflow-builder/BuilderPromptPlaceholder';
import { ConversationHistory, formatConversationDate } from '@/components/workflow-builder/ConversationHistory';
import { BriefSummary, PlanApprovalCard } from '@/components/workflow-builder/PlanApprovalCard';
import { PreviousConversationCard } from '@/components/workflow-builder/PreviousConversationCard';
import { QuestionCards } from '@/components/workflow-builder/QuestionCards';
import { type BuilderError, useBuilderExecution } from '@/components/workflow-builder/useBuilderExecution';
import { PostHogEvent } from '@/constants/posthog-events';
import { useAccess } from '@/context/AccessContext';
import { Perm } from '@/lib/access/permissions';
import { detailFromError } from '@/lib/apiError';
import { useAuth } from '@/lib/auth';
import { uiText } from "@/lib/uiText";
import { createUuid } from '@/lib/uuid';

type WorkflowBuilderProps = {
    workflowId?: number;
    disabled?: boolean;
    onSaved?: () => Promise<void>;
    onBusyChange?: (busy: boolean) => void;
    /** `assistant` is the panel opened beside other pages. */
    surface?: 'builder' | 'assistant';
};
type TurnContent = Pick<BuilderTurnRequest, 'message' | 'answers' | 'skip_questions' | 'approval' | 'tool_approval' | 'capability'>;

const ENDED = 'has ended';

function dograhSetupHref(message?: string) {
    if (message?.includes('account in Billing')) return '/billing';
    if (message?.includes('Providers page')) return '/provider-connections';
    return null;
}

/**
 * Replies are shown as plain text. Bold is the one piece of Markdown the model
 * still adds to label parts of a longer answer, so it is shown as bold instead
 * of as asterisks.
 */
function renderReply(text: string) {
    return text.split(/(\*\*[^*\n]+\*\*)/g).map((part, index) =>
        part.length > 4 && part.startsWith('**') && part.endsWith('**') ? <strong key={index}>{part.slice(2, -2)}</strong> : part);
}

/** A conversation attached to an agent ends after a few idle hours. */
function expired(conversation?: BuilderConversation | null): boolean {
    if (!conversation) return false;
    if (conversation.read_only) return true;
    return !!conversation.expires_at && new Date(conversation.expires_at).getTime() <= Date.now();
}

export function WorkflowBuilder({ workflowId, disabled = false, onSaved, onBusyChange, surface = 'builder' }: WorkflowBuilderProps) {
    const router = useRouter();
    const { access, can } = useAccess();
    const { user, loading: authLoading, getAccessToken } = useAuth();
    const organization = user && ('selectedTeam' in user ? user.selectedTeam?.id : 'organizationId' in user ? user.organizationId : '');
    const assistant = surface === 'assistant';
    // The create page keeps its conversation in the address. The assistant
    // opens beside any page, so it remembers its conversation per user instead.
    const rememberKey = `dograh.assistant.session:${organization ?? ''}:${user?.id ?? ''}`;
    const remembered = () => {
        if (!assistant) return new URL(window.location.href).searchParams.get('session');
        try { return window.localStorage.getItem(rememberKey); } catch { return null; }
    };
    const [session, setSession] = useState<BuilderSession | null>(null);
    const [sessionId, setSessionId] = useState('');
    // A past conversation shown read-only in place of the current one.
    const [viewing, setViewing] = useState<string | null>(null);
    // Read by the loader below. Changing what is viewed does not reload by
    // itself: actions that already hold the session to show set it directly.
    const viewingRef = useRef(viewing);
    viewingRef.current = viewing;
    const [input, setInput] = useState('');
    const [restoring, setRestoring] = useState(true);
    const [restoreAttempt, setRestoreAttempt] = useState(0);
    const [saving, setSaving] = useState(false);
    const [status, setStatus] = useState('');
    const [error, setError] = useState<BuilderError | null>(null);
    const needsCredits = error?.code === 'dograh-insufficient-credits';
    // `can` answers yes until permissions load. A link to a page the member
    // cannot open is worse than the hint, so this one waits for them.
    const canViewBilling = access !== null && can(Perm.BILLING_READ);
    const setupHref = dograhSetupHref(error?.message);
    const needsBillingAdmin = setupHref === '/billing' && !canViewBilling;
    const [optimisticMessage, setOptimisticMessage] = useState('');
    const bottom = useRef<HTMLDivElement>(null);
    const composer = useRef<HTMLTextAreaElement>(null);
    const openedTracked = useRef(false);
    const hasTyped = useRef(false);
    const shownInterrupts = useRef<Set<string>>(new Set());
    // OSS users can compose a request before connecting their Dograh account.
    const { dograh, selfHosted, checking: checkingDograh, ensureSetup, setupModal } = useModelSetup('builder');
    const needsDograh = dograh.status === 'missing' || dograh.status === 'invalid';
    const showDograhGate = needsDograh && !selfHosted;
    const refreshDograh = dograh.refresh;

    const execution = useBuilderExecution({
        getAccessToken, onSaved,
        // Progress events carry the conversation's state only; the final one
        // also says how the conversation itself stands (title, undo, expiry).
        onSession: value => { setSession(current => ({ ...value, conversation: value.conversation ?? current?.conversation })); setOptimisticMessage(''); setInput(''); },
        onStatus: setStatus, onError: setError,
    });
    const { busy } = execution;

    useEffect(() => {
        onBusyChange?.(busy || saving || (!!workflowId && restoring));
        return () => onBusyChange?.(false);
    }, [busy, saving, restoring, workflowId, onBusyChange]);

    // Builder opened: fire once the authed user lands on the builder. Dedupe
    // via a ref so re-renders / StrictMode double-mounts count a single open.
    useEffect(() => {
        if (authLoading || !user || openedTracked.current) return;
        openedTracked.current = true;
        posthog.capture(PostHogEvent.BUILDER_OPENED, {
            mode: workflowId ? 'edit' : 'create',
            workflow_id: workflowId ?? null,
            surface,
        });
    }, [authLoading, user, workflowId, surface]);

    const authorized = async (signal?: AbortSignal) => ({ signal, headers: { Authorization: `Bearer ${await getAccessToken()}` } });
    const openForAgent = async (fresh: boolean, signal?: AbortSignal) => {
        const result = await openWorkflowBuilderSessionApiV1WorkflowBuilderWorkflowWorkflowIdSessionPost({ path: { workflow_id: workflowId! }, query: fresh ? { new: true } : undefined, ...await authorized(signal) });
        if (result.error) throw new Error(detailFromError(result.error, uiText("Could not restore this conversation.")));
        if (!result.data) throw new Error(uiText("Could not restore this conversation."));
        return result.data;
    };

    useEffect(() => {
        if (authLoading) return;
        if (!user) { setRestoring(false); return; }
        const controller = new AbortController();
        execution.detach(); setSession(null); setSessionId(''); setError(null); setRestoring(true);
        const past = viewingRef.current;
        const id = past ?? remembered();
        if (!workflowId && !id) { setSessionId(createUuid()); setRestoring(false); }
        else {
            void (async () => {
                try {
                    let data: BuilderSession;
                    if (workflowId && !past) data = await openForAgent(false, controller.signal);
                    else {
                        const result = await getBuilderSessionApiV1WorkflowBuilderSessionIdGet({ path: { session_id: id! }, ...await authorized(controller.signal) });
                        if (result.error) throw Object.assign(new Error(detailFromError(result.error, uiText("Could not restore this conversation."))), { status: result.response?.status });
                        if (!result.data) throw new Error(uiText("Could not restore this conversation."));
                        data = result.data;
                    }
                    if (!controller.signal.aborted) {
                        setSession(data); setSessionId(data.id);
                        if (data.active_run_id) void execution.restore(data.id, data.active_run_id);
                    }
                } catch (err) {
                    if (controller.signal.aborted) return;
                    // A remembered conversation that is gone is not an error
                    // for the assistant: it starts a new one. Anything else
                    // (offline, signed out, a server error) is shown, and the
                    // conversation stays remembered for the next try.
                    const gone = (err as { status?: number } | null)?.status === 404;
                    if (assistant && !workflowId && !past && gone) { setSessionParam(null); setSessionId(createUuid()); }
                    else setError({ message: err instanceof Error ? err.message : uiText("Could not restore this conversation.") });
                }
                finally { if (!controller.signal.aborted) setRestoring(false); }
            })();
        }
        return () => { controller.abort(); execution.detach(); };
    // The authenticated user and organization identify this conversation.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [authLoading, user?.id, organization, workflowId, restoreAttempt]);

    // A refusal that points at account setup means the key changed since the
    // status was read; refresh it so the next submission can offer setup.
    useEffect(() => { if (dograhSetupHref(error?.message)) void refreshDograh(); }, [error, refreshDograh]);
    // Once reconnected here, that refusal no longer applies.
    const onDograhConnected = async () => {
        await refreshDograh();
        setError(current => dograhSetupHref(current?.message) ? null : current);
    };

    useEffect(() => { bottom.current?.scrollIntoView({ behavior: 'smooth', block: 'end' }); }, [session?.messages?.length, session?.pending?.length, status]);

    // "Shown" friction events: fire once per interrupt as the builder surfaces
    // it. Deduped by interrupt id so re-renders don't double-count.
    useEffect(() => {
        for (const item of session?.pending ?? []) {
            if (item.kind === 'mcp' || shownInterrupts.current.has(item.id)) continue;
            shownInterrupts.current.add(item.id);
            if (item.kind === 'questions') {
                posthog.capture(PostHogEvent.BUILDER_QUESTIONS_SHOWN, { session_id: sessionId, question_count: item.questions?.length ?? 0 });
            } else if (item.kind === 'plan_approval') {
                posthog.capture(PostHogEvent.BUILDER_PLAN_SHOWN, { session_id: sessionId, revision: item.brief_revision ?? null });
            } else if (item.kind === 'approval') {
                posthog.capture(PostHogEvent.BUILDER_TOOL_PROPOSED, { session_id: sessionId, action: item.action ?? null, operation: item.operation ?? null, tool_category: (item.tool as { category?: string } | null)?.category ?? null });
            }
        }
    }, [session?.pending, sessionId]);

    const conversation = session?.conversation;
    const readOnly = !!conversation?.read_only;
    const pendingQuestions = session?.pending?.filter(item => item.kind === 'questions') ?? [];
    const pendingBrief = session?.pending?.find(item => item.kind === 'plan_approval');
    const pendingApproval = session?.pending?.find(item => item.kind === 'approval');
    const awaitingUser = !readOnly && (!!pendingQuestions.length || !!pendingBrief || !!pendingApproval);
    // Restored conversations may still contain instructions for the removed preview.
    const messages = session?.messages?.map(message => message.role === 'assistant'
        ? { ...message, content: message.content.replace(/\n\nReview the preview and save a draft when ready\.$/, '') }
        : message);
    const lastAssistant = messages?.findLast(message => message.role === 'assistant' && !message.card)?.id;
    const isStarting = !restoring && !readOnly && !session?.messages?.length && !awaitingUser && !session?.proposal && !busy && !optimisticMessage && !session?.can_continue;
    // Animated starter prompts: only on the empty first screen of a *new* agent,
    // and only until the user types (never re-animate once they've engaged).
    const showAnimatedPlaceholder = isStarting && !workflowId && !assistant && !hasTyped.current && input === '';
    // Starting choices: offered wherever the request may not be a build. The
    // create page is for building, so it shows example requests instead.
    const starters: Starter[] = !isStarting || (!assistant && !workflowId) ? [] : workflowId ? AGENT_STARTERS : ACCOUNT_STARTERS;
    useEffect(() => { if (isStarting) composer.current?.focus(); }, [isStarting]);
    const locked = busy || saving || restoring || disabled;

    const reset = () => {
        shownInterrupts.current.clear();
        hasTyped.current = false; execution.detach(); setInput(''); setError(null); setOptimisticMessage(''); setStatus('');
    };
    const setSessionParam = (id: string | null) => {
        if (assistant) {
            try { if (id) window.localStorage.setItem(rememberKey, id); else window.localStorage.removeItem(rememberKey); } catch { /* storage is optional */ }
            return;
        }
        const url = new URL(window.location.href);
        if (id) url.searchParams.set('session', id); else url.searchParams.delete('session');
        window.history.replaceState(window.history.state, '', url);
    };
    const newConversation = async () => {
        posthog.capture(PostHogEvent.BUILDER_NEW_CONVERSATION, { session_id: sessionId, mode: workflowId ? 'edit' : 'create' });
        reset();
        if (!workflowId) {
            setSession(null); setSessionId(createUuid()); setSessionParam(null); setViewing(null);
            return;
        }
        setRestoring(true);
        try {
            const fresh = await openForAgent(true);
            setSession(fresh); setSessionId(fresh.id); setViewing(null);
        } catch (err) { setError({ message: err instanceof Error ? err.message : uiText("Could not start a new conversation.") }); }
        finally { setRestoring(false); }
    };
    const showConversation = (target: BuilderConversation) => {
        reset();
        if (!workflowId) setSessionParam(target.id);
        // The agent's current conversation is reopened through the agent, so
        // an idle one is replaced by a new one instead of being shown as open.
        else setViewing(target.status === 'open' ? null : target.id);
        setRestoreAttempt(value => value + 1);
    };
    const backToCurrent = () => { reset(); setViewing(null); setRestoreAttempt(value => value + 1); };
    const continueFromThis = async () => {
        if (!session || locked) return;
        posthog.capture(PostHogEvent.BUILDER_CONVERSATION_CONTINUED, { session_id: session.id });
        setRestoring(true); setError(null);
        try {
            const result = await continueBuilderConversationApiV1WorkflowBuilderSessionIdContinuePost({ path: { session_id: session.id }, ...await authorized() });
            if (result.error) throw new Error(detailFromError(result.error, uiText("Could not continue this conversation.")));
            if (!result.data) throw new Error(uiText("Could not continue this conversation."));
            reset();
            if (!workflowId) setSessionParam(result.data.id);
            setSession(result.data); setSessionId(result.data.id); setViewing(null);
        } catch (err) { setError({ message: err instanceof Error ? err.message : uiText("Could not continue this conversation.") }); }
        finally { setRestoring(false); }
    };
    // Undo the builder's latest edit, or put the agent back as it was before a
    // past conversation. Both save a draft; nothing published changes.
    const revert = async (kind: 'undo' | 'restore') => {
        if (!session || locked) return;
        posthog.capture(kind === 'undo' ? PostHogEvent.BUILDER_UNDO_CLICKED : PostHogEvent.BUILDER_RESTORE_CLICKED, { session_id: session.id });
        setSaving(true); setError(null);
        try {
            const call = kind === 'undo' ? undoBuilderEditApiV1WorkflowBuilderSessionIdUndoPost : restoreBuilderStartApiV1WorkflowBuilderSessionIdRestorePost;
            const result = await call({ path: { session_id: session.id }, ...await authorized() });
            if (result.error) throw new Error(detailFromError(result.error, kind === 'undo' ? 'Could not undo this change.' : 'Could not restore the agent.'));
            await onSaved?.();
            setStatus(kind === 'undo' ? 'Undid the last change.' : 'Restored the agent.');
            setRestoreAttempt(value => value + 1);
        } catch (err) { setError({ message: err instanceof Error ? err.message : uiText("Could not change the agent.") }); }
        finally { setSaving(false); }
    };
    const persistProposal = async (builtSession: BuilderSession, signal?: AbortSignal) => {
        const token = await getAccessToken();
        const result = await saveBuilderSessionApiV1WorkflowBuilderSessionIdSavePost({
            path: { session_id: builtSession.id },
            body: { checkpoint: builtSession.checkpoint!, workflow_id: workflowId },
            signal, headers: { Authorization: `Bearer ${token}` },
        });
        if (result.error) throw new Error(detailFromError(result.error, uiText("Could not apply your agent changes. Please try again.")));
        if (!result.data) throw new Error(uiText("The server did not return a workflow."));
        return result.data.workflow_id;
    };
    const send = async (content: TurnContent = {}) => {
        if (!user || !sessionId || busy || saving || restoring || disabled || readOnly || showDograhGate || checkingDograh) return;
        if (!await ensureSetup()) return;
        // The brief: first user message of the session separates "tried" from
        // "just opened". Later turns are iteration, not a fresh attempt.
        if (content.message && !session?.messages?.length) {
            posthog.capture(PostHogEvent.BUILDER_PROMPT_SUBMITTED, {
                mode: workflowId ? 'edit' : 'create',
                prompt_chars: content.message.length,
                session_id: sessionId,
            });
        }
        if (content.answers) {
            const questionCount = Object.values(content.answers).reduce((n, qs) => n + Object.keys(qs ?? {}).length, 0);
            posthog.capture(PostHogEvent.BUILDER_QUESTIONS_ANSWERED, { session_id: sessionId, question_count: questionCount });
        }
        if (content.skip_questions) posthog.capture(PostHogEvent.BUILDER_QUESTIONS_SKIPPED, { session_id: sessionId, mode: session?.mode ?? null });
        if (content.capability) posthog.capture(PostHogEvent.BUILDER_STARTER_CLICKED, { session_id: sessionId, capability: content.capability, surface });
        if (content.approval) {
            posthog.capture(content.approval.decision === 'approve' ? PostHogEvent.BUILDER_PLAN_APPROVED : PostHogEvent.BUILDER_PLAN_REVISE, { session_id: sessionId, revision: content.approval.brief_revision ?? null });
        }
        if (content.tool_approval) {
            posthog.capture(content.tool_approval.decision === 'approve' ? PostHogEvent.BUILDER_TOOL_APPROVED : PostHogEvent.BUILDER_TOOL_DENIED, { session_id: sessionId, action: pendingApproval?.action ?? null, operation: pendingApproval?.operation ?? null });
        }
        setError(null); setOptimisticMessage(content.message ?? '');
        let target = session; let targetId = sessionId;
        if (content.message && workflowId && expired(conversation)) {
            // Idle too long: this request starts a new conversation. The old
            // one stays in History and its facts are in the agent's notes.
            try {
                target = await openForAgent(false); targetId = target.id;
                shownInterrupts.current.clear();
                setSession(target); setSessionId(targetId);
            } catch (err) { setOptimisticMessage(''); setError({ message: err instanceof Error ? err.message : uiText("Could not start a new conversation.") }); return; }
        }
        if (!workflowId) setSessionParam(targetId);
        await execution.start(targetId, {
            request_id: createUuid(), checkpoint: target?.checkpoint ?? null, workflow_id: workflowId,
            ...content,
        });
        setOptimisticMessage('');
    };
    const testAgent = async () => {
        if (!session?.checkpoint || session.can_continue || awaitingUser || busy || saving || restoring || disabled) return;
        posthog.capture(PostHogEvent.BUILDER_TEST_CLICKED, {
            mode: workflowId ? 'edit' : 'create',
            session_id: sessionId,
        });
        setSaving(true); setError(null);
        try {
            const id = await persistProposal(session);
            // From here the conversation belongs to the new agent's editor.
            if (assistant) setSessionParam(null);
            router.push(`/workflow/${id}?view=builder`);
        } catch (err) { setError({ message: err instanceof Error ? err.message : uiText("Could not prepare the agent.") }); }
        finally { setSaving(false); }
    };
    if (!authLoading && !user) return <p className="p-6">{uiText("Sign in to build an agent.")} <Link href="/handler/sign-in" className="underline">{uiText("Sign in")}</Link></p>;
    return <div className="flex min-h-full flex-1 flex-col">
        <header className="mb-6 flex flex-wrap items-center justify-between gap-3">
            <div><h1 className="text-xl font-semibold tracking-tight">{assistant ? uiText("Dograh assistant") : workflowId ? uiText("Agent builder") : uiText("Create an agent")}</h1><p className="mt-1 text-sm text-muted-foreground">{assistant ? uiText("Ask about your agents, calls and setup, or describe what you need.") : workflowId ? uiText("Describe a change, then test your updated agent.") : uiText("Describe what you need. Build and refine it together.")}</p></div>
            {!!user && <div className="flex items-center gap-2">
                <ConversationHistory workflowId={workflowId} currentId={sessionId} disabled={busy || saving} getAccessToken={getAccessToken} onOpen={showConversation}
                    onOpened={() => posthog.capture(PostHogEvent.BUILDER_HISTORY_OPENED, { mode: workflowId ? 'edit' : 'create' })}
                    onDeleted={id => { if (id === sessionId) void newConversation(); }} />
                {(!isStarting || readOnly) && <Button variant="outline" size="sm" onClick={() => void newConversation()} disabled={busy || saving || restoring}><Plus className="mr-2 h-4 w-4" />{uiText("New conversation")}</Button>}
            </div>}
        </header>
        {disabled && <p role="status" className="mb-4 rounded-md border bg-muted p-3 text-sm">{uiText("Save your canvas changes before continuing in the builder.")}</p>}
        <div className={`mx-auto grid w-full max-w-3xl flex-1 ${isStarting ? 'content-center' : ''}`}>
            <section className={`flex min-w-0 flex-col ${isStarting ? '' : 'min-h-[650px] rounded-2xl border bg-muted/20'}`}>
                {readOnly && conversation && <div role="status" className="m-4 space-y-3 rounded-xl border bg-background p-4 text-sm md:mx-7">
                    <p><span className="font-medium">{conversation.title}</span><span className="text-muted-foreground"> {uiText("· ended")} {formatConversationDate(conversation.last_activity_at)} · {conversation.changes_summary ?? uiText("No changes")}</span></p>
                    <p className="text-muted-foreground">{uiText("This conversation is read-only. Continue from it to start a new conversation that begins with its summary.")}</p>
                    <div className="flex flex-wrap gap-2">
                        <Button size="sm" disabled={locked} onClick={() => void continueFromThis()}>{uiText("Continue from this")}</Button>
                        {workflowId && conversation.can_restore && <Button size="sm" variant="outline" disabled={locked} onClick={() => void revert('restore')}><RotateCcw className="mr-2 h-3 w-3" />{uiText("Restore the agent to before this conversation")}</Button>}
                        {workflowId && viewing && <Button size="sm" variant="ghost" disabled={busy || saving} onClick={backToCurrent}>{uiText("Back to current conversation")}</Button>}
                    </div>
                </div>}
                <div className={isStarting ? 'space-y-5 px-4 pb-6 text-center' : 'max-h-[65vh] min-h-[380px] flex-1 space-y-5 overflow-y-auto p-5 md:p-7'} aria-live="polite">
                    {restoring ? <div className="flex items-center gap-2 text-sm text-muted-foreground"><Loader2 className="h-4 w-4 animate-spin" />{uiText("Restoring conversation…")}</div> : isStarting && !showDograhGate && <div>
                        <h2 className="text-2xl font-medium tracking-tight">{assistant ? uiText("How can I help?") : workflowId ? uiText("What would you like to change?") : uiText("What should your agent do?")}</h2>
                        <p className="mt-3 text-sm leading-6 text-muted-foreground">{assistant ? (workflowId ? uiText("Ask about this agent and its calls, or describe a change.") : uiText("Ask about your agents, calls and setup, or start building.")) : workflowId ? uiText("Start a conversation to refine this agent. The builder will use your current saved workflow.") : uiText("Describe who it should speak with and what it needs to do.")}</p>
                        {!!starters.length && <div className="mt-5 flex flex-wrap justify-center gap-2" aria-label={uiText("Ways to start")}>
                            {starters.map(starter => 'href' in starter
                                ? <Button key={starter.label} variant="outline" size="sm" asChild><Link href={starter.href}>{starter.label}</Link></Button>
                                : <Button key={starter.label} variant="outline" size="sm" disabled={locked || checkingDograh} onClick={() => void send({ message: starter.message, capability: starter.capability })}>{starter.label}</Button>)}
                        </div>}
                    </div>}
                    {!restoring && !readOnly && !messages?.length && session?.previous && <PreviousConversationCard previous={session.previous} disabled={locked} getAccessToken={getAccessToken} onOpen={() => showConversation(session.previous!)} />}
                    {messages?.map(message => message.card?.kind === 'brief'
                        ? <article key={message.id} aria-label={uiText("Agreed requirements")} className="min-w-0 space-y-4 rounded-xl border bg-background p-4 text-sm leading-5 sm:p-5"><BriefSummary brief={message.card.brief as CallBrief} /></article>
                        : <div key={message.id} className={message.role === 'user' ? 'ml-8 rounded-2xl bg-muted px-4 py-3' : 'pr-5'}>
                            <div className="mb-1.5 text-xs font-medium text-muted-foreground">{message.role === 'user' ? uiText("You") : 'Dograh'}</div>
                            <div className="whitespace-pre-wrap text-sm leading-6">{message.role === 'assistant' ? renderReply(message.content) : message.content}</div>
                            {message.receipt && <p className="mt-2 text-xs text-muted-foreground" data-testid="receipt">{message.receipt}</p>}
                            {message.id === lastAssistant && workflowId && conversation?.can_undo && !readOnly && !busy && !awaitingUser && <Button variant="ghost" size="sm" className="mt-1 -ml-2 h-7 text-xs" disabled={locked} onClick={() => void revert('undo')}><Undo2 className="mr-1 h-3 w-3" />{uiText("Undo this change")}</Button>}
                        </div>)}
                    {optimisticMessage && <div className="ml-8 rounded-2xl bg-muted px-4 py-3 text-sm">{optimisticMessage}</div>}
                    {!readOnly && !!pendingQuestions.length && <QuestionCards key={pendingQuestions.map(item => item.id).join(':')} pending={pendingQuestions} disabled={busy || saving || disabled} onSubmit={answers => void send({ answers })}
                        onSkip={() => void send({ skip_questions: true })} skipLabel={session?.mode === 'plan' ? 'Build with these assumptions' : 'Skip, use your judgement'} />}
                    {!readOnly && pendingBrief?.brief && pendingBrief.brief_revision != null && <PlanApprovalCard key={pendingBrief.id} interruptId={pendingBrief.id} revision={pendingBrief.brief_revision} brief={pendingBrief.brief} disabled={locked} onSubmit={approval => void send({ approval })} />}
                    {!readOnly && pendingApproval && <ApprovalCard key={pendingApproval.id} interrupt={pendingApproval} disabled={locked} onSubmit={tool_approval => void send({ tool_approval })} />}
                    {busy && !execution.disconnected && <div className="flex items-center gap-2 text-sm text-muted-foreground"><Loader2 className="h-4 w-4 animate-spin" />{status}</div>}
                    {busy && <div className="flex gap-2">
                        {execution.disconnected && <Button variant="outline" size="sm" onClick={execution.reconnect}>{uiText("Reconnect")}</Button>}
                        <Button variant="outline" size="sm" disabled={execution.stopping} onClick={() => { posthog.capture(PostHogEvent.BUILDER_CANCELLED, { mode: workflowId ? 'edit' : 'create', session_id: sessionId }); void execution.stop(); }}><Square className="mr-2 h-3 w-3" />{execution.stopping ? uiText("Stopping…") : uiText("Stop")}</Button>
                    </div>}
                    {error && <div role="alert" className="rounded-xl border border-destructive/30 bg-destructive/5 p-4 text-sm text-destructive">
                        {needsBillingAdmin
                            ? uiText("Ask a workspace admin to connect the Dograh account in Billing.")
                            : needsCredits && !canViewBilling
                                ? `${error.message} Ask a workspace admin to add credits.`
                                : error.message}
                        {!sessionId && !restoring && <Button variant="outline" size="sm" onClick={() => setRestoreAttempt(value => value + 1)}>{uiText("Retry restoring conversation")}</Button>}
                        {error.message.includes(ENDED) && <Button variant="outline" size="sm" className="mt-2 block" onClick={() => void newConversation()}>{uiText("Start a new conversation")}</Button>}
                        {needsCredits && canViewBilling && <Link href="/billing" target="_blank" rel="noopener noreferrer" className="mt-2 block font-medium underline">{uiText("Open Billing page")}</Link>}
                        {setupHref && !needsBillingAdmin && <Link href={setupHref} className="mt-2 block font-medium underline">{uiText("Manage connection")}</Link>}
                    </div>}
                    {!busy && !awaitingUser && !readOnly && !showDograhGate && session?.can_continue && <Button variant="outline" disabled={disabled || saving || checkingDograh} onClick={() => void send()}>{uiText("Resume building")}</Button>}
                    <div ref={bottom} />
                </div>
                {!!session && !restoring && <BuilderMemoryPanel workflowId={workflowId} checklist={session.checklist ?? []} notes={session.notes ?? {}} disabled={locked || readOnly} getAccessToken={getAccessToken}
                    onChange={memory => setSession(current => current && { ...current, checklist: memory.checklist ?? [], notes: memory.notes ?? {} })}
                    onToggle={status => posthog.capture(PostHogEvent.BUILDER_CHECKLIST_TOGGLED, { session_id: sessionId, status })} />}
                {!workflowId && !readOnly && session?.proposal && <div className="px-5 pt-4 md:px-7">
                    <Button onClick={() => void testAgent()} disabled={disabled || busy || saving || restoring || awaitingUser || !!session.can_continue || !session.checkpoint}>
                        {saving ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Play className="mr-2 h-4 w-4" />}
                        {saving ? uiText("Preparing agent…") : uiText("Test agent")}
                    </Button>
                </div>}
                {showDograhGate ? <div className={isStarting ? '' : 'm-4'}>
                    <BuilderDograhGate reason={dograh.status as 'missing' | 'invalid'} offerBlankCanvas={!workflowId && !assistant} onConnected={onDograhConnected} />
                </div> : !readOnly && <form className={`rounded-xl border bg-background p-3 ${isStarting ? 'shadow-sm' : 'm-4'}`} onSubmit={event => { event.preventDefault(); if (input.trim()) void send({ message: input.trim() }); }}>
                    <div className="relative">
                        <Textarea ref={composer} aria-label={uiText("Describe your agent or request a change")} placeholder={showAnimatedPlaceholder ? '' : pendingBrief ? uiText("Review the requirements above to continue…") : pendingApproval ? uiText("Review the change above to continue…") : pendingQuestions.length ? uiText("Answer the questions above to continue…") : assistant && !session?.proposal ? uiText("Ask a question or describe what you need…") : workflowId || session?.proposal ? uiText("Ask for a change to your agent…") : uiText("Build me an agent that…")} className="min-h-[80px] resize-none border-0 shadow-none focus-visible:ring-0" value={input} maxLength={12000} disabled={busy || saving || restoring || awaitingUser || disabled || !sessionId}
                            onChange={event => { if (event.target.value !== '') hasTyped.current = true; setInput(event.target.value); }} onKeyDown={event => { if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); if (input.trim()) void send({ message: input.trim() }); } }} />
                        <BuilderPromptPlaceholder examples={BUILDER_STARTERS} active={showAnimatedPlaceholder} />
                    </div>
                    <div className="flex items-center justify-between"><span className="pl-3 text-xs text-muted-foreground">{uiText("Shift + Enter for a new line")}</span><Button type="submit" size="icon" aria-label={uiText("Send message")} disabled={!input.trim() || !sessionId || busy || saving || restoring || disabled || authLoading || !user || awaitingUser || checkingDograh}><ArrowUp className="h-4 w-4" /></Button></div>
                </form>}
            </section>
        </div>
        {setupModal}
    </div>;
}
