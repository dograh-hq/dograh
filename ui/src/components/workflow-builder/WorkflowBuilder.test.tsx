import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';

import { WorkflowBuilder } from './WorkflowBuilder';

const can = vi.hoisted(() => vi.fn(() => true));
const access = vi.hoisted(() => ({ loaded: true }));
vi.mock('@/context/AccessContext', () => ({ useAccess: () => ({ access: access.loaded ? {} : null, can }) }));

const mocks = vi.hoisted(() => ({ signedIn: true, get: vi.fn(), open: vi.fn(), events: vi.fn(), cancel: vi.fn(), send: vi.fn(), save: vi.fn(), push: vi.fn(), list: vi.fn(), rename: vi.fn(), remove: vi.fn(), continueFrom: vi.fn(), undo: vi.fn(), restore: vi.fn(), memory: vi.fn(), token: vi.fn(async () => 'token'), dograhStatus: 'connected', deploymentMode: 'oss', refreshDograh: vi.fn() }));
vi.mock('next/navigation', () => ({ useRouter: () => ({ push: mocks.push }) }));
vi.mock('@/context/DograhAccountContext', () => ({ useDograhAccount: () => ({ status: mocks.dograhStatus, refresh: mocks.refreshDograh }) }));
vi.mock('@/context/AppConfigContext', () => ({ useAppConfig: () => ({ config: { deploymentMode: mocks.deploymentMode } }) }));
vi.mock('@/context/OnboardingContext', () => ({ useOnboarding: () => ({ loading: false, hasCompletedAction: () => false, markActionCompleted: vi.fn() }) }));
vi.mock('@/components/model-connections/DograhAccountConnect', () => ({
    DograhAccountConnectFlow: ({ onConnected }: { onConnected: () => Promise<void> }) => <button onClick={() => void onConnected()}>Approve on Dograh</button>,
}));
vi.mock('@/lib/auth', () => ({ useAuth: () => ({ user: mocks.signedIn ? { id: '1', organizationId: '7' } : null, loading: false, getAccessToken: mocks.token }) }));
vi.mock('@/client/sdk.gen', () => ({
    getBuilderSessionApiV1WorkflowBuilderSessionIdGet: mocks.get,
    openWorkflowBuilderSessionApiV1WorkflowBuilderWorkflowWorkflowIdSessionPost: mocks.open,
    saveBuilderSessionApiV1WorkflowBuilderSessionIdSavePost: mocks.save,
    sendBuilderTurnApiV1WorkflowBuilderSessionIdTurnPost: mocks.send,
    getBuilderRunEventsApiV1WorkflowBuilderSessionIdRunsRunIdEventsGet: mocks.events,
    cancelBuilderRunApiV1WorkflowBuilderSessionIdRunsRunIdCancelPost: mocks.cancel,
    listBuilderConversationsApiV1WorkflowBuilderConversationsGet: mocks.list,
    renameBuilderConversationApiV1WorkflowBuilderSessionIdPatch: mocks.rename,
    deleteBuilderConversationApiV1WorkflowBuilderSessionIdDelete: mocks.remove,
    continueBuilderConversationApiV1WorkflowBuilderSessionIdContinuePost: mocks.continueFrom,
    undoBuilderEditApiV1WorkflowBuilderSessionIdUndoPost: mocks.undo,
    restoreBuilderStartApiV1WorkflowBuilderSessionIdRestorePost: mocks.restore,
    updateBuilderMemoryApiV1WorkflowBuilderWorkflowWorkflowIdMemoryPatch: mocks.memory,
}));

const session = {
    id: 'retained-session', checkpoint: 'old', messages: [{ id: 'message', role: 'user', content: 'Build a receptionist' }],
    pending: [], can_continue: false, proposal: { name: 'Agent', code: 'source', summary: 'Ready', workflow: { nodes: [], edges: [] } },
};

beforeEach(() => {
    vi.clearAllMocks();
    can.mockReturnValue(true);
    access.loaded = true;
    mocks.signedIn = true;
    mocks.dograhStatus = 'connected';
    mocks.deploymentMode = 'oss';
    Element.prototype.scrollIntoView = vi.fn();
    window.history.replaceState({}, '', '/workflow/create?session=retained-session');
    mocks.get.mockResolvedValue({ data: session });
    mocks.open.mockResolvedValue({ data: session });
    mocks.send.mockImplementation(async ({ path }) => ({ stream: (async function* () {
        yield { type: 'session', session: { ...session, id: path.session_id, workflow_id: 41, checkpoint: 'new', messages: [...session.messages, { id: 'reply', role: 'assistant', content: 'Updated greeting' }] } };
        yield { type: 'saved', workflow_id: 41 };
        yield { type: 'done' };
    })() }));
    mocks.save.mockResolvedValue({ data: { workflow_id: 41 } });
});

it('offers testing instead of a preview and opens the saved workflow in the builder', async () => {
    mocks.get.mockResolvedValue({ data: { ...session, messages: [...session.messages, {
        id: 'ready', role: 'assistant', content: 'Your agent is ready.\n\nReview the preview and save a draft when ready.',
    }] } });
    let finishSave!: (value: { data: { workflow_id: number } }) => void;
    mocks.save.mockReturnValue(new Promise(resolve => { finishSave = resolve; }));
    render(<WorkflowBuilder />);

    const testAgent = await screen.findByRole('button', { name: 'Test agent' });
    expect(screen.getByText('Your agent is ready.')).toBeTruthy();
    expect(screen.queryByText('Save changes')).toBeNull();
    expect(screen.queryByText('Click a node to read its prompt.')).toBeNull();
    expect(mocks.get.mock.calls[0][0].path).toEqual({ session_id: 'retained-session' });
    fireEvent.click(testAgent);

    expect((await screen.findByRole('button', { name: 'Preparing agent…' }) as HTMLButtonElement).disabled).toBe(true);
    expect(mocks.push).not.toHaveBeenCalled();
    await waitFor(() => expect(mocks.save).toHaveBeenCalledOnce());
    expect(mocks.save.mock.calls[0][0]).toMatchObject({ path: { session_id: 'retained-session' }, body: { checkpoint: 'old' } });
    finishSave({ data: { workflow_id: 41 } });
    await waitFor(() => expect(mocks.push).toHaveBeenCalledWith('/workflow/41?view=builder'));
});

it('keeps the conversation available to retry when preparing the agent fails', async () => {
    mocks.save.mockResolvedValue({ error: { detail: 'The latest proposal could not be saved.' } });
    render(<WorkflowBuilder />);
    fireEvent.click(await screen.findByRole('button', { name: 'Test agent' }));
    expect((await screen.findByRole('alert')).textContent).toContain('The latest proposal could not be saved.');
    expect(mocks.push).not.toHaveBeenCalled();
    expect((screen.getByRole('button', { name: 'Test agent' }) as HTMLButtonElement).disabled).toBe(false);
});

it('waits for a proposal before offering to test the agent', async () => {
    mocks.get.mockResolvedValue({ data: { ...session, proposal: null } });
    render(<WorkflowBuilder />);
    await screen.findByText('Build a receptionist');
    expect(screen.queryByRole('button', { name: 'Test agent' })).toBeNull();
});

it('blocks testing an unfinished build', async () => {
    mocks.get.mockResolvedValue({ data: { ...session, can_continue: true } });
    render(<WorkflowBuilder />);
    const testAgent = await screen.findByRole('button', { name: 'Test agent' });
    expect((testAgent as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(testAgent);
    expect(mocks.save).not.toHaveBeenCalled();
});

it('applies completed changes automatically to the same workflow and refreshes the editor', async () => {
    const onSaved = vi.fn(async () => undefined);
    const onBusyChange = vi.fn();
    render(<WorkflowBuilder workflowId={41} onSaved={onSaved} onBusyChange={onBusyChange} />);
    await screen.findByText('Build a receptionist');
    expect(mocks.open.mock.calls[0][0].path).toEqual({ workflow_id: 41 });
    expect(screen.getByRole('button', { name: 'New conversation' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /save/i })).toBeNull();
    expect(screen.queryByRole('tab', { name: /workflow|code/i })).toBeNull();
    expect(mocks.save).not.toHaveBeenCalled();
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Change the greeting' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    await screen.findByText('Updated greeting');
    expect(mocks.send.mock.calls[0][0]).toMatchObject({ path: { session_id: 'retained-session' }, body: { message: 'Change the greeting', checkpoint: 'old', workflow_id: 41 } });
    await waitFor(() => expect(onSaved).toHaveBeenCalledOnce());
    await waitFor(() => expect(onBusyChange).toHaveBeenLastCalledWith(false));
    expect(onBusyChange).toHaveBeenCalledWith(true);
    expect(mocks.save).not.toHaveBeenCalled();
    expect(mocks.push).not.toHaveBeenCalled();
});

it('blocks builder writes while the canvas has unsaved edits', async () => {
    mocks.open.mockResolvedValue({ data: { ...session, workflow_id: 41 } });
    render(<WorkflowBuilder workflowId={41} disabled />);
    await screen.findByText('Build a receptionist');
    expect((screen.getByRole('textbox') as HTMLTextAreaElement).disabled).toBe(true);
    expect(screen.queryByRole('button', { name: /save/i })).toBeNull();
    expect(mocks.save).not.toHaveBeenCalled();
    expect(screen.getByRole('status').textContent).toContain('Save your canvas changes');
});

it('shows automatic update errors without navigating or refreshing the editor', async () => {
    mocks.open.mockResolvedValue({ data: { ...session, workflow_id: 41 } });
    mocks.send.mockImplementation(async () => ({ stream: (async function* () {
        yield { type: 'error', message: 'The workflow changed since this proposal was built.' };
    })() }));
    const onSaved = vi.fn(async () => undefined);
    render(<WorkflowBuilder workflowId={41} onSaved={onSaved} />);
    await screen.findByText('Build a receptionist');
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Change the greeting' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    expect((await screen.findByRole('alert')).textContent).toContain('The workflow changed');
    expect(onSaved).not.toHaveBeenCalled();
});

it.each(['allowed', 'refused', 'not loaded'])('handles a credit denial with billing access %s', async billing => {
    const canViewBilling = billing === 'allowed';
    can.mockReturnValue(billing !== 'refused');
    access.loaded = billing !== 'not loaded';
    mocks.deploymentMode = 'saas';
    mocks.send.mockImplementation(async () => ({ stream: (async function* () {
        yield { type: 'error', error_code: 'dograh-insufficient-credits', message: 'This workspace needs more credits.', status_code: 402, upstream_status_code: 403 };
    })() }));
    render(<WorkflowBuilder />);
    await screen.findByText('Build a receptionist');
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Change the greeting' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    const alert = await screen.findByRole('alert');
    if (billing !== 'not loaded') expect(can).toHaveBeenCalledWith('billing.read');
    if (canViewBilling) {
        expect(alert.textContent).toContain('This workspace needs more credits.');
        expect(screen.getByRole('link', { name: 'Open Billing page' }).getAttribute('href')).toBe('/billing');
    } else {
        expect(alert.textContent).toContain('This workspace needs more credits. Ask a workspace admin to add credits.');
        expect(screen.queryByRole('link', { name: 'Open Billing page' })).toBeNull();
    }
    expect(screen.queryByRole('link', { name: 'Open Providers page' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Reconnect' })).toBeNull();
    expect(mocks.refreshDograh).not.toHaveBeenCalled();
    expect(mocks.send).toHaveBeenCalledOnce();
});

it('keeps testing blocked until the worker has saved the changes', async () => {
    let finish!: () => void;
    const saved = new Promise<void>(resolve => { finish = resolve; });
    mocks.send.mockImplementation(async () => ({ stream: (async function* () {
        yield { type: 'status', message: 'Updating your agent…' };
        await saved;
        yield { type: 'saved', workflow_id: 41 };
        yield { type: 'done' };
    })() }));
    const onBusyChange = vi.fn();
    const onSaved = vi.fn(async () => undefined);
    render(<WorkflowBuilder workflowId={41} onSaved={onSaved} onBusyChange={onBusyChange} />);
    await screen.findByText('Build a receptionist');
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Change the greeting' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    await screen.findByText('Updating your agent…');
    await waitFor(() => expect(onBusyChange).toHaveBeenLastCalledWith(true));
    expect(onSaved).not.toHaveBeenCalled();
    finish();
    await waitFor(() => expect(onBusyChange).toHaveBeenLastCalledWith(false));
    expect(onSaved).toHaveBeenCalledOnce();
    expect(mocks.save).not.toHaveBeenCalled();
});

it.each(['unfinished', 'interrupted'])('does not apply an %s build', async state => {
    mocks.send.mockImplementation(async () => ({ stream: (async function* () {
        yield { type: 'session', session: { ...session, workflow_id: 41, can_continue: state === 'unfinished' } };
        if (state !== 'interrupted') yield { type: 'done' };
    })() }));
    const onBusyChange = vi.fn();
    render(<WorkflowBuilder workflowId={41} onBusyChange={onBusyChange} />);
    await screen.findByText('Build a receptionist');
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Change the greeting' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    if (state === 'interrupted') {
        await screen.findByRole('button', { name: 'Reconnect' });
        expect(onBusyChange).toHaveBeenLastCalledWith(true);
    } else await waitFor(() => expect(onBusyChange).toHaveBeenLastCalledWith(false));
    expect(mocks.save).not.toHaveBeenCalled();
});


it('opens a new persistent conversation for a workflow that has never used the builder', async () => {
    mocks.open.mockResolvedValue({ data: { id: 'new-session', messages: [], pending: [], can_continue: false } });
    const { unmount } = render(<WorkflowBuilder workflowId={41} />);
    await screen.findByText('What would you like to change?');
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Update this existing agent' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    await screen.findByText('Updated greeting');
    expect(mocks.send.mock.calls[0][0]).toMatchObject({ path: { session_id: 'new-session' }, body: { workflow_id: 41, checkpoint: null } });
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'One more change' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    await waitFor(() => expect(mocks.send).toHaveBeenCalledTimes(2));
    expect(mocks.send.mock.calls[1][0]).toMatchObject({ path: { session_id: 'new-session' }, body: { checkpoint: 'new' } });
    unmount();
    mocks.open.mockResolvedValue({ data: { ...session, id: 'new-session' } });
    render(<WorkflowBuilder workflowId={41} />);
    await screen.findByText('Build a receptionist');
    expect(mocks.open).toHaveBeenCalledTimes(2);
});

it('reconnects to a restored run and stops work through the server', async () => {
    mocks.open.mockResolvedValue({ data: { ...session, active_run_id: 'running', run_status: 'running' } });
    let finish!: () => void;
    const stopped = new Promise<void>(resolve => { finish = resolve; });
    mocks.events.mockImplementation(async () => ({ stream: (async function* () {
        yield { type: 'run', run_id: 'running' };
        await stopped;
        yield { type: 'cancelled', seq: 1 };
    })() }));
    mocks.cancel.mockImplementation(async () => { finish(); return { data: { cancel_requested: true } }; });
    render(<WorkflowBuilder workflowId={41} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Stop' }));
    await waitFor(() => expect(mocks.cancel).toHaveBeenCalledOnce());
    expect(mocks.cancel.mock.calls[0][0].path).toEqual({ session_id: session.id, run_id: 'running' });
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Stop' })).toBeNull());
    expect(mocks.send).not.toHaveBeenCalled();
});

it('resumes progress from the last event without resending the user message', async () => {
    mocks.send.mockImplementation(async () => ({ stream: (async function* () {
        yield { type: 'run', run_id: 'running' };
        yield { type: 'status', message: 'Editing', seq: 2 };
    })() }));
    mocks.events.mockImplementation(async () => ({ stream: (async function* () { yield { type: 'done', seq: 3 }; })() }));
    render(<WorkflowBuilder workflowId={41} />);
    await screen.findByText('Build a receptionist');
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Change the greeting' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Reconnect' }));
    await waitFor(() => expect(mocks.events).toHaveBeenCalledOnce());
    expect(mocks.events.mock.calls[0][0].query).toEqual({ after: 2 });
    expect(mocks.send).toHaveBeenCalledOnce();
});

it('retries an uncertain admission with the same request ID', async () => {
    mocks.send.mockImplementationOnce(async () => ({ stream: (async function* () {})() }));
    render(<WorkflowBuilder workflowId={41} />);
    await screen.findByText('Build a receptionist');
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Change the greeting' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Reconnect' }));
    await waitFor(() => expect(mocks.send).toHaveBeenCalledTimes(2));
    expect(mocks.send.mock.calls[1][0].body).toEqual(mocks.send.mock.calls[0][0].body);
});

it('shows rejected admissions and releases the composer instead of waiting for a nonexistent run', async () => {
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({ detail: 'Conversation changed; reload and try again' }), { status: 409 }));
    mocks.send.mockImplementation(async options => ({ stream: (async function* () { await options.fetch('/test'); })() }));
    try {
        render(<WorkflowBuilder workflowId={41} />);
        await screen.findByText('Build a receptionist');
        fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Change the greeting' } });
        fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
        expect((await screen.findByRole('alert')).textContent).toContain('Conversation changed');
        expect((screen.getByRole('textbox') as HTMLTextAreaElement).disabled).toBe(false);
        expect(screen.queryByRole('button', { name: 'Reconnect' })).toBeNull();
    } finally { fetch.mockRestore(); }
});

it('shows a queued request as waiting instead of thinking', async () => {
    let finish!: () => void;
    const release = new Promise<void>(resolve => { finish = resolve; });
    mocks.send.mockImplementation(async () => ({ stream: (async function* () {
        yield { type: 'run' };
        yield { type: 'status', message: 'Your request is queued. Waiting for the builder to start…' };
        await release;
        yield { type: 'done' };
    })() }));
    render(<WorkflowBuilder workflowId={41} />);
    await screen.findByText('Build a receptionist');
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Change the greeting' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    const queued = await screen.findByText('Your request is queued. Waiting for the builder to start…');
    // The queued message is the whole status line: nothing beside it claims work has started.
    expect(queued.textContent).toBe('Your request is queued. Waiting for the builder to start…');
    expect(screen.queryByText(/Working|Thinking/)).toBeNull();
    expect(screen.getByRole('button', { name: 'Stop' })).toBeTruthy();
    finish();
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Stop' })).toBeNull());
});

it('retries a failed session restore without reloading the page', async () => {
    mocks.open.mockResolvedValueOnce({ error: { detail: 'Temporary failure' } }).mockResolvedValue({ data: session });
    render(<WorkflowBuilder workflowId={41} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Retry restoring conversation' }));
    await screen.findByText('Build a receptionist');
    expect((screen.getByRole('textbox') as HTMLTextAreaElement).disabled).toBe(false);
    expect(mocks.open).toHaveBeenCalledTimes(2);
});


it('shows a sign-in action when authentication finishes without a user', () => {
    mocks.signedIn = false;
    render(<WorkflowBuilder />);
    expect(screen.getByRole('link', { name: 'Sign in' }).getAttribute('href')).toBe('/handler/sign-in');
    expect(screen.queryByText('Restoring conversation…')).toBeNull();
    expect(mocks.open).not.toHaveBeenCalled();
    expect(mocks.get).not.toHaveBeenCalled();
});

it.each(['missing', 'invalid'])('waits for submission before offering setup when the Dograh key is %s, then sends the preserved prompt', async (status) => {
    mocks.dograhStatus = status;
    window.history.replaceState({}, '', '/workflow/create');
    render(<WorkflowBuilder />);
    const composer = await screen.findByRole('textbox');
    expect(screen.getByText('What should your agent do?')).toBeTruthy();
    expect(screen.queryByRole('dialog')).toBeNull();
    fireEvent.change(composer, { target: { value: 'Build my receptionist' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    expect(await screen.findByRole('dialog', { name: 'Set up AI models' })).toBeTruthy();
    expect((composer as HTMLTextAreaElement).value).toBe('Build my receptionist');
    expect(mocks.send).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Approve on Dograh' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Continue' }));
    await waitFor(() => expect(mocks.send).toHaveBeenCalledOnce());
    expect(mocks.send.mock.calls[0][0].body.message).toBe('Build my receptionist');
    expect(mocks.refreshDograh).toHaveBeenCalledOnce();
    expect(mocks.push).not.toHaveBeenCalled();
});

it('retains an edit request when setup is skipped and asks again on resubmission', async () => {
    mocks.dograhStatus = 'missing';
    render(<WorkflowBuilder workflowId={41} />);
    await screen.findByText('Build a receptionist');
    const composer = screen.getByRole('textbox');
    fireEvent.change(composer, { target: { value: 'Change the greeting' } });
    fireEvent.keyDown(composer, { key: 'Enter' });
    fireEvent.click(await screen.findByRole('button', { name: 'Skip for now' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect((composer as HTMLTextAreaElement).value).toBe('Change the greeting');
    expect(mocks.send).not.toHaveBeenCalled();
    fireEvent.keyDown(composer, { key: 'Enter' });
    expect(await screen.findByRole('dialog', { name: 'Set up AI models' })).toBeTruthy();
});

it.each([
    ['oss', 'allowed', '/billing'],
    ['oss', 'refused', null],
    ['oss', 'not loaded', null],
    ['saas', 'refused', '/provider-connections'],
] as const)('routes %s setup errors with billing access %s', async (deployment, billing, href) => {
    mocks.deploymentMode = deployment;
    can.mockReturnValue(billing !== 'refused');
    access.loaded = billing !== 'not loaded';
    const message = deployment === 'oss' ? 'Connect your Dograh account in Billing.' : 'Add a Dograh connection on the Providers page.';
    mocks.send.mockImplementation(async () => ({ stream: (async function* () {
        yield { type: 'error', message, status_code: 400 };
    })() }));
    render(<WorkflowBuilder />);
    await screen.findByText('Build a receptionist');
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Change the greeting' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    const alert = await screen.findByRole('alert');
    if (href) {
        expect(within(alert).getByRole('link', { name: 'Manage connection' }).getAttribute('href')).toBe(href);
    } else {
        expect(alert.textContent).toContain('Ask a workspace admin');
        expect(within(alert).queryByRole('link')).toBeNull();
    }
});

it('asks hosted organizations to fix their Dograh connection on the Providers page', async () => {
    mocks.dograhStatus = 'invalid';
    mocks.deploymentMode = 'saas';
    render(<WorkflowBuilder workflowId={41} />);
    const gate = await screen.findByRole('region', { name: 'Agent builder setup' });
    expect(gate.textContent).toContain('no longer accepts');
    expect(screen.getByRole('link', { name: 'Open Providers page' }).getAttribute('href')).toBe('/provider-connections');
    expect(screen.queryByRole('button', { name: 'Connect Dograh account' })).toBeNull();
    // Editing an agent already has a canvas.
    expect(screen.queryByRole('button', { name: 'Start from a blank canvas' })).toBeNull();
    expect(screen.queryByRole('textbox')).toBeNull();
});

it('holds sending until the Dograh status is known', async () => {
    mocks.dograhStatus = 'loading';
    window.history.replaceState({}, '', '/workflow/create');
    render(<WorkflowBuilder />);
    const composer = await screen.findByRole('textbox');
    fireEvent.change(composer, { target: { value: 'Build a receptionist' } });
    expect((screen.getByRole('button', { name: 'Send message' }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.keyDown(composer, { key: 'Enter' });
    expect(mocks.send).not.toHaveBeenCalled();
});

const conversation = (overrides = {}) => ({
    id: 'retained-session', title: 'Build a receptionist', status: 'open', read_only: false, workflow_id: 41,
    created_at: '2026-12-01T10:00:00Z', last_activity_at: '2026-12-01T10:05:00Z', expires_at: '2099-01-01T00:00:00Z',
    changes_summary: '2 edits', can_restore: false, can_undo: false, ...overrides,
});

it('starts a new conversation in the editor on request and shows the previous one collapsed', async () => {
    const previous = conversation({ id: 'older', title: 'Change the greeting', status: 'closed', read_only: true });
    mocks.open.mockImplementation(async ({ query }) => ({ data: query?.new
        ? { id: 'fresh', messages: [], pending: [], can_continue: false, conversation: conversation({ id: 'fresh', title: 'Untitled conversation' }), previous }
        : { ...session, proposal: null, conversation: conversation() } }));
    mocks.get.mockResolvedValue({ data: { id: 'older', messages: [{ id: 'm1', role: 'user', content: 'Make the greeting warmer' }], pending: [] } });
    render(<WorkflowBuilder workflowId={41} />);
    await screen.findByText('Build a receptionist');
    fireEvent.click(screen.getByRole('button', { name: 'New conversation' }));
    await screen.findByText('What would you like to change?');
    expect(mocks.open.mock.calls[1][0].query).toEqual({ new: true });
    // Starting over never looks like lost work: the last conversation is one click away.
    const card = screen.getByRole('article', { name: 'Previous conversation' });
    expect(card.textContent).toContain('Change the greeting');
    expect(card.textContent).toContain('2 edits');
    expect(mocks.get).not.toHaveBeenCalled();
    fireEvent.click(within(card).getByRole('button', { expanded: false }));
    await screen.findByText('Make the greeting warmer');
    expect(mocks.get.mock.calls[0][0].path).toEqual({ session_id: 'older' });
    // The next message goes to the new conversation.
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Add a goodbye' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    await waitFor(() => expect(mocks.send).toHaveBeenCalledOnce());
    expect(mocks.send.mock.calls[0][0]).toMatchObject({ path: { session_id: 'fresh' }, body: { checkpoint: null, workflow_id: 41 } });
});

it('rolls an idle conversation over before sending instead of adding to old chat', async () => {
    mocks.open
        .mockResolvedValueOnce({ data: { ...session, proposal: null, conversation: conversation({ expires_at: '2020-01-01T00:00:00Z' }) } })
        .mockResolvedValueOnce({ data: { id: 'fresh', messages: [], pending: [], can_continue: false, conversation: conversation({ id: 'fresh' }) } });
    render(<WorkflowBuilder workflowId={41} />);
    await screen.findByText('Build a receptionist');
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Change the goodbye' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    await waitFor(() => expect(mocks.send).toHaveBeenCalledOnce());
    expect(mocks.open).toHaveBeenCalledTimes(2);
    expect(mocks.send.mock.calls[0][0]).toMatchObject({ path: { session_id: 'fresh' }, body: { message: 'Change the goodbye', checkpoint: null } });
});

it('lists history and opens a past conversation read-only with continue and restore', async () => {
    const onSaved = vi.fn(async () => undefined);
    mocks.open.mockResolvedValue({ data: { ...session, proposal: null, conversation: conversation() } });
    mocks.list.mockResolvedValue({ data: { conversations: [conversation(), conversation({ id: 'older', title: 'Add a transfer', status: 'closed', read_only: true, changes_summary: '1 tool created' })] } });
    mocks.get.mockResolvedValue({ data: {
        id: 'older', workflow_id: 41, pending: [], can_continue: false,
        messages: [{ id: 'm1', role: 'user', content: 'Add a transfer to the front desk' }, { id: 'm2', role: 'assistant', content: 'Added the transfer.', receipt: 'Created 1 tool.' }],
        conversation: conversation({ id: 'older', title: 'Add a transfer', status: 'closed', read_only: true, changes_summary: '1 tool created', can_restore: true }),
    } });
    mocks.continueFrom.mockResolvedValue({ data: { id: 'continued', messages: [], pending: [], can_continue: false, conversation: conversation({ id: 'continued', continued_from: 'older' }) } });
    mocks.restore.mockResolvedValue({ data: { workflow_id: 41 } });
    render(<WorkflowBuilder workflowId={41} onSaved={onSaved} />);
    await screen.findByText('Build a receptionist');
    fireEvent.click(screen.getByRole('button', { name: 'History' }));
    fireEvent.click(await screen.findByText('Add a transfer'));
    expect(mocks.list.mock.calls[0][0].query).toEqual({ workflow_id: 41 });
    // The old conversation is shown as it was, and cannot be written to.
    await screen.findByText('Added the transfer.');
    expect(screen.getByTestId('receipt').textContent).toBe('Created 1 tool.');
    expect(screen.queryByRole('textbox')).toBeNull();
    expect(screen.getByRole('status').textContent).toContain('read-only');
    fireEvent.click(screen.getByRole('button', { name: 'Restore the agent to before this conversation' }));
    await waitFor(() => expect(mocks.restore).toHaveBeenCalledOnce());
    expect(mocks.restore.mock.calls[0][0].path).toEqual({ session_id: 'older' });
    await waitFor(() => expect(onSaved).toHaveBeenCalledOnce());
    fireEvent.click(await screen.findByRole('button', { name: 'Continue from this' }));
    await screen.findByText('What would you like to change?');
    expect(mocks.continueFrom.mock.calls[0][0].path).toEqual({ session_id: 'older' });
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Also announce the transfer' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    await waitFor(() => expect(mocks.send).toHaveBeenCalledOnce());
    expect(mocks.send.mock.calls[0][0].path).toEqual({ session_id: 'continued' });
});

it('lets the user skip a question card and build with assumptions', async () => {
    window.history.replaceState({}, '', '/workflow/create?session=retained-session');
    mocks.get.mockResolvedValue({ data: { ...session, proposal: null, mode: 'plan', loaded_packs: [], conversation: conversation({ workflow_id: null, expires_at: null }),
        pending: [{ id: 'q1', kind: 'questions', skippable: true, questions: [{ id: 'hours', title: 'What are your opening hours?', kind: 'text', options: [], allow_custom: true }] }] } });
    render(<WorkflowBuilder />);
    await screen.findByText('What are your opening hours?');
    fireEvent.click(screen.getByRole('button', { name: 'Build with these assumptions' }));
    await waitFor(() => expect(mocks.send).toHaveBeenCalledOnce());
    expect(mocks.send.mock.calls[0][0].body).toMatchObject({ skip_questions: true, checkpoint: 'old' });
    expect(mocks.send.mock.calls[0][0].body.answers).toBeUndefined();
});

it('asks for approval before a change outside the draft and sends the decision', async () => {
    mocks.open.mockResolvedValue({ data: { ...session, proposal: null, conversation: conversation(), pending: [{
        id: 'a1', kind: 'approval', action: 'update_agent_settings', title: 'Change voice and model settings', plain_language: 'Switches to the Aria voice.',
        details: [{ label: 'Voice', before: 'luna', after: 'aria' }],
    }] } });
    render(<WorkflowBuilder workflowId={41} />);
    await screen.findByText('Change voice and model settings');
    // A typed message can never stand in for the decision.
    expect((screen.getByRole('textbox') as HTMLTextAreaElement).disabled).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: 'Approve change' }));
    await waitFor(() => expect(mocks.send).toHaveBeenCalledOnce());
    expect(mocks.send.mock.calls[0][0].body).toMatchObject({ tool_approval: { interrupt_id: 'a1', decision: 'approve', feedback: '' } });
});

it('shows what was checked, the agreed requirements, and undoes the latest edit', async () => {
    const onSaved = vi.fn(async () => undefined);
    mocks.open.mockResolvedValue({ data: { ...session, proposal: null, workflow_id: 41, conversation: conversation({ can_undo: true }), messages: [
        { id: 'u1', role: 'user', content: 'Build a receptionist' },
        { id: 'b1', role: 'assistant', content: '', card: { kind: 'brief', brief: { goal: 'Greet callers', direction: 'inbound', success_criteria: ['Name collected'], needs_setup: ['Booking: needs your API endpoint'], not_supported: ['SMS confirmation: use a webhook instead'] } } },
        { id: 'a1', role: 'assistant', content: 'Updated the greeting.', receipt: 'Applied 1 edit. Validated. Not tested on a call.' },
    ] } });
    mocks.undo.mockResolvedValue({ data: { workflow_id: 41 } });
    render(<WorkflowBuilder workflowId={41} onSaved={onSaved} />);
    await screen.findByText('Updated the greeting.');
    expect(screen.getByTestId('receipt').textContent).toBe('Applied 1 edit. Validated. Not tested on a call.');
    const brief = screen.getByRole('article', { name: 'Agreed requirements' });
    expect(brief.textContent).toContain('Needs setup before it works');
    expect(brief.textContent).toContain('SMS confirmation: use a webhook instead');
    expect(brief.querySelector('button')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Undo this change' }));
    await waitFor(() => expect(mocks.undo).toHaveBeenCalledOnce());
    expect(mocks.undo.mock.calls[0][0].path).toEqual({ session_id: 'retained-session' });
    // The canvas reloads and the conversation is read again.
    await waitFor(() => expect(onSaved).toHaveBeenCalledOnce());
    await waitFor(() => expect(mocks.open).toHaveBeenCalledTimes(2));
});

it('shows the setup checklist and lets the user tick items and edit notes', async () => {
    mocks.open.mockResolvedValue({ data: { ...session, proposal: null, workflow_id: 41, conversation: conversation(),
        checklist: [{ id: 'c1', text: 'Connect the booking API', kind: 'tool', status: 'open', href: '/tools' }, { id: 'c2', text: 'Add a phone number', kind: 'telephony', status: 'done', href: '/telephony-configurations' }],
        notes: { purpose: 'Front desk for a dental clinic', decisions: '', findings: '' } } });
    mocks.memory.mockImplementation(async ({ body }) => ({ data: {
        checklist: [{ id: 'c1', text: 'Connect the booking API', kind: 'tool', status: body.checklist?.c1 ?? 'open', href: '/tools' }, { id: 'c2', text: 'Add a phone number', kind: 'telephony', status: 'done' }],
        notes: body.notes ?? { purpose: 'Front desk for a dental clinic', decisions: '', findings: '' },
    } }));
    render(<WorkflowBuilder workflowId={41} />);
    const panel = await screen.findByRole('region', { name: 'Agent setup and notes' });
    expect(panel.textContent).toContain('1 open');
    expect((screen.getByRole('link', { name: /Open/ }) as HTMLAnchorElement).getAttribute('href')).toBe('/tools');
    fireEvent.click(screen.getByRole('checkbox', { name: 'Connect the booking API' }));
    await waitFor(() => expect(mocks.memory).toHaveBeenCalledOnce());
    expect(mocks.memory.mock.calls[0][0]).toMatchObject({ path: { workflow_id: 41 }, body: { checklist: { c1: 'done' } } });
    await waitFor(() => expect(panel.textContent).toContain('All done'));
    expect(panel.textContent).toContain('Front desk for a dental clinic');
    fireEvent.click(screen.getByRole('button', { name: 'Edit notes' }));
    fireEvent.change(screen.getByLabelText('Decisions and constraints'), { target: { value: 'Never quote prices' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save notes' }));
    await waitFor(() => expect(mocks.memory).toHaveBeenCalledTimes(2));
    expect(mocks.memory.mock.calls[1][0].body).toEqual({ notes: { purpose: 'Front desk for a dental clinic', decisions: 'Never quote prices', findings: '' } });
});

it('offers a new conversation when the server says this one has ended', async () => {
    mocks.open.mockResolvedValue({ data: { ...session, proposal: null, conversation: conversation() } });
    mocks.send.mockImplementation(async (options: { fetch: typeof fetch }) => {
        await options.fetch('http://builder.test/turn', {});
        return { stream: (async function* () {})() };
    });
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ detail: 'This conversation has ended. Start a new conversation to continue.' }), { status: 409, headers: { 'Content-Type': 'application/json' } })));
    try {
        render(<WorkflowBuilder workflowId={41} />);
        await screen.findByText('Build a receptionist');
        fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Change the goodbye' } });
        fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
        expect((await screen.findByRole('alert')).textContent).toContain('has ended');
        expect(screen.getByRole('button', { name: 'Start a new conversation' })).toBeTruthy();
    } finally {
        vi.unstubAllGlobals();
    }
});

const empty = { ...session, messages: [], proposal: null };

it('offers starting choices in the editor and sends the chosen specialist with the request', async () => {
    mocks.open.mockResolvedValue({ data: { ...empty, conversation: conversation() } });
    render(<WorkflowBuilder workflowId={41} />);
    await screen.findByText('What would you like to change?');
    // Building is what the create page is for, so only the other jobs are offered here.
    expect(screen.queryByRole('link', { name: 'Build an agent' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Look at recent calls' }));
    await waitFor(() => expect(mocks.send).toHaveBeenCalledOnce());
    expect(mocks.send.mock.calls[0][0].body).toMatchObject({
        message: "Look at this agent's recent calls and tell me what went wrong.",
        capability: 'calls', workflow_id: 41,
    });
    // Where the user is is not sent: the assistant goes by the request.
    expect(mocks.send.mock.calls[0][0].body.page).toBeUndefined();
});

it('keeps the create page about building: example requests, no starting choices', async () => {
    window.history.replaceState({}, '', '/workflow/create');
    render(<WorkflowBuilder />);
    await screen.findByText('What should your agent do?');
    expect(screen.queryByRole('button', { name: 'Look at recent calls' })).toBeNull();
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Build a receptionist' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }));
    await waitFor(() => expect(mocks.send).toHaveBeenCalledOnce());
    expect(mocks.send.mock.calls[0][0].body).toMatchObject({ message: 'Build a receptionist' });
    expect(mocks.send.mock.calls[0][0].body.capability).toBeUndefined();
});

it('opens as an assistant beside another page: its own conversation and a way to each job', async () => {
    window.localStorage.clear();
    render(<WorkflowBuilder surface="assistant" />);
    await screen.findByText('How can I help?');
    expect(screen.getByRole('heading', { name: 'Dograh assistant' })).toBeTruthy();
    // The address belongs to the page underneath; its session is not this conversation.
    expect(mocks.get).not.toHaveBeenCalled();
    expect((screen.getByRole('link', { name: 'Build an agent' }) as HTMLAnchorElement).getAttribute('href')).toBe('/workflow/create');
    fireEvent.click(screen.getByRole('button', { name: 'Check phone setup' }));
    await waitFor(() => expect(mocks.send).toHaveBeenCalledOnce());
    const { path, body } = mocks.send.mock.calls[0][0];
    expect(body).toMatchObject({ capability: 'telephony' });
    expect(body.workflow_id).toBeUndefined();
    expect(window.localStorage.getItem('dograh.assistant.session:7:1')).toBe(path.session_id);
    expect(window.location.search).toBe('?session=retained-session');
});

it('returns to the remembered assistant conversation, or starts a new one when it is gone', async () => {
    window.localStorage.setItem('dograh.assistant.session:7:1', 'remembered');
    mocks.get.mockResolvedValue({ data: { ...session, id: 'remembered', proposal: null, messages: [{ id: 'm', role: 'user', content: 'Why did calls fail?' }] } });
    const first = render(<WorkflowBuilder surface="assistant" />);
    await screen.findByText('Why did calls fail?');
    expect(mocks.get.mock.calls[0][0].path).toEqual({ session_id: 'remembered' });
    first.unmount();

    mocks.get.mockResolvedValue({ error: { detail: 'Builder session not found' }, response: { status: 404 } });
    render(<WorkflowBuilder surface="assistant" />);
    await screen.findByText('How can I help?');
    expect(screen.queryByRole('alert')).toBeNull();
    expect(window.localStorage.getItem('dograh.assistant.session:7:1')).toBeNull();
});

it('keeps the remembered conversation and says so when it cannot be loaded right now', async () => {
    window.localStorage.setItem('dograh.assistant.session:7:1', 'remembered');
    mocks.get.mockResolvedValue({ error: { detail: 'The server is restarting' }, response: { status: 503 } });
    render(<WorkflowBuilder surface="assistant" />);
    expect((await screen.findByRole('alert')).textContent).toContain('The server is restarting');
    // Not mistaken for a conversation that no longer exists.
    expect(window.localStorage.getItem('dograh.assistant.session:7:1')).toBe('remembered');
});

it('shows bold in a reply as bold, and leaves what the user typed as typed', async () => {
    mocks.get.mockResolvedValue({ data: { ...session, proposal: null, messages: [
        { id: 'u', role: 'user', content: 'Explain **Dograh** to a customer' },
        { id: 'a', role: 'assistant', content: '**In one sentence:** Dograh runs voice agents.\n- Phone and web calls' },
    ] } });
    render(<WorkflowBuilder />);
    expect((await screen.findByText('In one sentence:')).tagName).toBe('STRONG');
    expect(screen.getByText('Explain **Dograh** to a customer')).toBeTruthy();
    expect(screen.queryByText(/\*\*In one sentence/)).toBeNull();
});
