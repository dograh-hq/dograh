import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useState } from 'react';
import { beforeEach, expect, it, vi } from 'vitest';

import { AGENT_SAVED_EVENT } from '@/components/workflow-builder/assistantContext';
import { useUnsavedChanges } from '@/context/UnsavedChangesContext';

import WorkflowSettingsPage from './page';

type Saved = { max_call_duration: number; dictionary: string };
const mocks = vi.hoisted(() => ({
    workflow: vi.fn(),
    toast: { error: vi.fn(), info: vi.fn() },
    auth: { user: { id: '1' }, loading: false, redirectToLogin: () => undefined },
    // As in the store: the dictionary is held beside the settings document.
    state: { workflowName: 'Agent', workflowConfigurations: { max_call_duration: 300, dictionary: '' }, dictionary: '', loadSaved: vi.fn() },
}));
vi.mock('next/navigation', () => ({
    useParams: () => ({ workflowId: '12' }),
    useRouter: () => ({ push: vi.fn() }),
}));
vi.mock('sonner', () => ({ toast: mocks.toast }));
vi.mock('@/lib/auth', () => ({ useAuth: () => mocks.auth }));
vi.mock('@/client/sdk.gen', () => ({ getWorkflowApiV1WorkflowFetchWorkflowIdGet: mocks.workflow }));
vi.mock('../hooks/useWorkflowState', () => ({ useWorkflowState: () => mocks.state }));
// Forms like the real ones: each copies the saved value when it mounts and
// reports whether it has unsaved edits.
function Duration({ saved }: { saved: number }) {
    const [value] = useState(saved);
    useUnsavedChanges('general', false);
    return <output data-testid="duration">{value}</output>;
}
function Dictionary({ saved }: { saved: string }) {
    const [value, setValue] = useState(saved);
    useUnsavedChanges('dictionary', value !== saved);
    return <input aria-label="Dictionary" value={value} onChange={event => setValue(event.target.value)} />;
}
vi.mock('./WorkflowSettingsSections', () => ({
    WorkflowSettingsSections: ({ workflowConfigurations, dictionary, formKey }: { workflowConfigurations: Saved; dictionary: string; formKey: (section: string) => number }) => <>
        <Duration key={`general-${formKey('general')}`} saved={workflowConfigurations.max_call_duration} />
        <Dictionary key={`dictionary-${formKey('dictionary')}`} saved={dictionary} />
    </>,
}));

const saved = (workflow_configurations: Saved) => ({
    data: { id: 12, name: 'Agent', workflow_definition: { nodes: [], edges: [] }, workflow_configurations },
});
const assistantSaved = (workflowId: number) => act(async () => {
    window.dispatchEvent(new CustomEvent(AGENT_SAVED_EVENT, { detail: workflowId }));
});
const duration = () => screen.getByTestId('duration').textContent;
const dictionary = () => (screen.getByLabelText('Dictionary') as HTMLInputElement).value;

beforeEach(() => {
    vi.clearAllMocks();
    mocks.state.workflowConfigurations = { max_call_duration: 300, dictionary: '' };
    mocks.state.dictionary = '';
    mocks.state.loadSaved.mockImplementation(workflow => {
        mocks.state.workflowConfigurations = workflow.workflow_configurations;
        mocks.state.dictionary = workflow.workflow_configurations.dictionary;
    });
    mocks.workflow.mockResolvedValue(saved({ max_call_duration: 300, dictionary: '' }));
});

it('starts its forms again from what the assistant saved', async () => {
    render(<WorkflowSettingsPage />);
    expect((await screen.findByTestId('duration')).textContent).toBe('300');
    const now = saved({ max_call_duration: 600, dictionary: 'Dograh' });
    mocks.workflow.mockResolvedValue(now);

    await assistantSaved(12);

    await waitFor(() => expect(duration()).toBe('600'));
    expect(dictionary()).toBe('Dograh');
    expect(mocks.state.loadSaved).toHaveBeenCalledWith(now.data);
    expect(mocks.toast.info).not.toHaveBeenCalled();
});

it('keeps a form with unsaved edits and says so', async () => {
    render(<WorkflowSettingsPage />);
    await screen.findByTestId('duration');
    fireEvent.change(screen.getByLabelText('Dictionary'), { target: { value: 'Dograh, Twilio' } });
    mocks.workflow.mockResolvedValue(saved({ max_call_duration: 600, dictionary: '' }));

    await assistantSaved(12);

    // The untouched form takes the saved value; the edited one is as it was.
    await waitFor(() => expect(duration()).toBe('600'));
    expect(dictionary()).toBe('Dograh, Twilio');
    expect(mocks.toast.info).toHaveBeenCalledOnce();

    // It is still kept through a second change, and starts again once its
    // edits are gone.
    mocks.workflow.mockResolvedValue(saved({ max_call_duration: 900, dictionary: 'Vonage' }));
    await assistantSaved(12);
    await waitFor(() => expect(duration()).toBe('900'));
    expect(dictionary()).toBe('Dograh, Twilio');
    fireEvent.change(screen.getByLabelText('Dictionary'), { target: { value: 'Vonage' } });
    mocks.workflow.mockResolvedValue(saved({ max_call_duration: 900, dictionary: 'Plivo' }));
    await assistantSaved(12);
    await waitFor(() => expect(dictionary()).toBe('Plivo'));
});

it('leaves its forms alone when the assistant changed another agent', async () => {
    render(<WorkflowSettingsPage />);
    await screen.findByTestId('duration');

    await assistantSaved(13);

    expect(mocks.workflow).toHaveBeenCalledOnce();
    expect(mocks.state.loadSaved).not.toHaveBeenCalled();
});

it('says so when the change could not be loaded', async () => {
    render(<WorkflowSettingsPage />);
    await screen.findByTestId('duration');
    mocks.workflow.mockResolvedValue({ error: { detail: 'Unavailable' } });

    await assistantSaved(12);

    await waitFor(() => expect(mocks.toast.error).toHaveBeenCalledOnce());
    expect(mocks.toast.error.mock.calls[0][0]).toContain('Reload the page before saving');
    expect(mocks.state.loadSaved).not.toHaveBeenCalled();
});
