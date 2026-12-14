import { act, render, screen, waitFor } from '@testing-library/react';
import { useState } from 'react';
import { beforeEach, expect, it, vi } from 'vitest';

import { AGENT_SAVED_EVENT } from '@/components/workflow-builder/assistantContext';

import WorkflowSettingsPage from './page';

const mocks = vi.hoisted(() => ({
    workflow: vi.fn(),
    toastError: vi.fn(),
    auth: { user: { id: '1' }, loading: false, redirectToLogin: () => undefined },
    state: { workflowName: 'Agent', workflowConfigurations: { max_call_duration: 300 }, loadSaved: vi.fn() },
}));
vi.mock('next/navigation', () => ({
    useParams: () => ({ workflowId: '12' }),
    useRouter: () => ({ push: vi.fn() }),
}));
vi.mock('sonner', () => ({ toast: { error: mocks.toastError } }));
vi.mock('@/lib/auth', () => ({ useAuth: () => mocks.auth }));
vi.mock('@/client/sdk.gen', () => ({ getWorkflowApiV1WorkflowFetchWorkflowIdGet: mocks.workflow }));
vi.mock('../hooks/useWorkflowState', () => ({ useWorkflowState: () => mocks.state }));
// A form like the real ones: it copies the saved value when it mounts.
vi.mock('./WorkflowSettingsSections', () => ({
    WorkflowSettingsSections: ({ workflowConfigurations }: { workflowConfigurations: { max_call_duration: number } }) => {
        const [duration] = useState(workflowConfigurations.max_call_duration);
        return <output data-testid="duration">{duration}</output>;
    },
}));

const saved = (max_call_duration: number) => ({
    data: { id: 12, name: 'Agent', workflow_definition: { nodes: [], edges: [] }, workflow_configurations: { max_call_duration } },
});
const assistantSaved = (workflowId: number) => act(async () => {
    window.dispatchEvent(new CustomEvent(AGENT_SAVED_EVENT, { detail: workflowId }));
});

beforeEach(() => {
    vi.clearAllMocks();
    mocks.state.workflowConfigurations = { max_call_duration: 300 };
    mocks.state.loadSaved.mockImplementation(workflow => { mocks.state.workflowConfigurations = workflow.workflow_configurations; });
    mocks.workflow.mockResolvedValue(saved(300));
});

it('starts its forms again from what the assistant saved', async () => {
    render(<WorkflowSettingsPage />);
    expect((await screen.findByTestId('duration')).textContent).toBe('300');
    mocks.workflow.mockResolvedValue(saved(600));

    await assistantSaved(12);

    await waitFor(() => expect(screen.getByTestId('duration').textContent).toBe('600'));
    expect(mocks.state.loadSaved).toHaveBeenCalledWith(saved(600).data);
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

    await waitFor(() => expect(mocks.toastError).toHaveBeenCalledOnce());
    expect(mocks.toastError.mock.calls[0][0]).toContain('Reload the page before saving');
    expect(mocks.state.loadSaved).not.toHaveBeenCalled();
});
