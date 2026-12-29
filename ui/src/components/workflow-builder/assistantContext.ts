/**
 * A choice offered on an empty conversation. A choice with a message is sent
 * as the user's request and names the specialist that request belongs to, so
 * the conversation starts with it and no step is spent working out who should
 * take it. A choice with a link goes to the page where that job is done.
 */
import { uiText } from "@/lib/uiText";
export type Starter =
    | { label: string; message: string; capability: StarterSpecialist }
    | { label: string; href: string };

/** The specialists a starting choice can name. */
export type StarterSpecialist = 'calls' | 'telephony';

/** The sections of the product the assistant can be opened from. */
export type AssistantSection =
    | 'agents' | 'calls' | 'telephony' | 'tools' | 'knowledge' | 'models' | 'campaigns' | 'home'
    | 'call' | 'settings' | 'agent' | 'other';

/** For a conversation about one agent. */
export const AGENT_STARTERS: Starter[] = [
    { label: uiText("Look at recent calls"), message: uiText("Look at this agent's recent calls and tell me what went wrong."), capability: 'calls' },
    { label: uiText("Check phone setup"), message: uiText("Can this agent take and place phone calls? Tell me what is missing."), capability: 'telephony' },
];

/** For a conversation with no agent open. */
export const ACCOUNT_STARTERS: Starter[] = [
    { label: uiText("Build an agent"), href: '/workflow/create' },
    { label: uiText("Look at recent calls"), message: uiText("Look at my agents' recent calls and tell me what went wrong."), capability: 'calls' },
    { label: uiText("Check phone setup"), message: uiText("Is my telephony set up to take and place phone calls? Tell me what is missing."), capability: 'telephony' },
];

const SECTIONS: Array<[RegExp, AssistantSection]> = [
    [/^\/workflow$/, 'agents'],
    [/^\/(usage|reports)(\/|$)/, 'calls'],
    [/^\/telephony-configurations(\/|$)/, 'telephony'],
    [/^\/tools(\/|$)/, 'tools'],
    [/^\/(files|recordings)(\/|$)/, 'knowledge'],
    [/^\/(model-configurations|provider-connections)(\/|$)/, 'models'],
    [/^\/campaigns(\/|$)/, 'campaigns'],
    [/^\/overview(\/|$)/, 'home'],
];

/**
 * Sent on `window` when the assistant beside a page saved a change to an
 * agent; `detail` is the agent's id. A page that keeps that agent's saved
 * values in memory listens for it and loads them again.
 */
export const AGENT_SAVED_EVENT = 'dograh:agent-saved';

/** The section the user is in, and the agent the page is about, if any. */
export type AssistantPage = { kind: AssistantSection; workflow_id?: number };

/**
 * Where the user is, for the assistant opened beside a page. It decides which
 * agent's conversation opens; it is not sent to the assistant. Returns null on
 * the pages that already hold the panel: creating an agent and an agent's
 * editor.
 */
export function assistantPage(pathname: string): AssistantPage | null {
    if (pathname === '/workflow/create') return null;
    const agent = pathname.match(/^\/workflow\/(\d+)(?:\/(.*))?$/);
    if (agent) {
        const workflow_id = Number(agent[1]);
        const rest = agent[2] ?? '';
        if (!rest) return null;
        if (/^run\/\d+/.test(rest)) return { kind: 'call', workflow_id };
        if (rest.startsWith('runs')) return { kind: 'calls', workflow_id };
        if (rest.startsWith('settings')) return { kind: 'settings', workflow_id };
        return { kind: 'agent', workflow_id };
    }
    const section = SECTIONS.find(([pattern]) => pattern.test(pathname));
    return { kind: section ? section[1] : 'other' };
}
