import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { beforeEach, expect, it, vi } from 'vitest';

import type { WorkflowVersionResponse } from '@/client/types.gen';

import { useWorkflow } from './contexts/WorkflowContext';
import RenderWorkflow from './RenderWorkflow';

const mocks = vi.hoisted(() => ({
    query: 'version=3&source=campaign',
    push: vi.fn(),
    replace: vi.fn(),
    versions: vi.fn(),
    workflow: vi.fn(),
    tools: vi.fn(),
    updateMetadata: vi.fn(),
    save: vi.fn(),
    state: {
        rfInstance: { current: null },
        nodes: [], edges: [], workflowValidationErrors: [],
        workflowName: 'Agent', isDirty: false, templateContextVariables: {},
        setNodes: vi.fn(), setEdges: vi.fn(), setIsDirty: vi.fn(), setIsAddNodePanelOpen: vi.fn(), loadSaved: vi.fn(),
    },
}));
vi.mock('@xyflow/react/dist/style.css', () => ({}));
vi.mock('next/navigation', () => ({
    useRouter: () => ({ push: mocks.push, replace: mocks.replace }),
    useSearchParams: () => new URLSearchParams(mocks.query),
}));
vi.mock('@/client', () => ({
    getWorkflowApiV1WorkflowFetchWorkflowIdGet: mocks.workflow,
    getWorkflowVersionsApiV1WorkflowWorkflowIdVersionsGet: mocks.versions,
    createWorkflowDraftApiV1WorkflowWorkflowIdCreateDraftPost: vi.fn(),
    listDocumentsApiV1KnowledgeBaseDocumentsGet: async () => ({ data: { documents: [] } }),
    listToolsApiV1ToolsGet: mocks.tools,
    listRecordingsApiV1WorkflowRecordingsGet: async () => ({ data: { recordings: [] } }),
}));
vi.mock('@/client/sdk.gen', () => ({
    updateWorkflowVersionMetadataApiV1WorkflowWorkflowIdVersionsDefinitionIdMetadataPatch: mocks.updateMetadata,
}));
vi.mock('./hooks/useWorkflowState', () => ({ useWorkflowState: () => ({ ...mocks.state, saveWorkflow: mocks.save }) }));
vi.mock('@/components/flow/renderer', () => ({ useNodeSpecs: () => ({ specs: [] }) }));
vi.mock('@/components/model-connections/useWorkflowModelOverride', () => ({ useWorkflowModelConnections: () => ({}) }));
vi.mock('@/context/OnboardingContext', () => ({ useOnboarding: () => ({ hasCompletedAction: () => true }) }));
vi.mock('@/components/lead-forms/HireExpertNudge', () => ({ HireExpertNudge: () => null }));
vi.mock('@/components/flow/AddNodePanel', () => ({ default: () => null }));
vi.mock('@/components/flow/edges/CustomEdge', () => ({ default: () => null }));
vi.mock('@/components/flow/nodes/GenericNode', () => ({ GenericNode: () => null }));
vi.mock('./components/PhoneCallDialog', () => ({ PhoneCallDialog: () => null }));
vi.mock('./components/EditorSetup', () => ({
    isEditorView: (value: string | null) => ['builder', 'canvas', 'model', 'variables', 'settings'].includes(value ?? ''),
    EditorSetup: ({ view, onViewChange, onBuilderSaved, onBuilderBusyChange }: { view: string; onViewChange: (view: string) => void; onBuilderSaved: () => Promise<void>; onBuilderBusyChange: (busy: boolean) => void }) => {
        const { tools } = useWorkflow();
        return <>
        <span data-testid="tool-catalog">{tools?.map(tool => tool.name).join(', ')}</span>
        <button onClick={() => onViewChange(view === 'model' ? 'canvas' : 'model')}>View: {view}</button>
        <button onClick={onBuilderSaved}>Builder saved</button>
        <button onClick={() => onBuilderBusyChange(true)}>Start builder update</button>
        <button onClick={() => onBuilderBusyChange(false)}>Finish builder update</button>
    </>;
    },
}));
vi.mock('./components/WorkflowVersionDiffDialog', () => ({ WorkflowVersionDiffDialog: () => null }));
vi.mock('./components/WorkflowTesterPanel', () => ({
    WorkflowTesterPanel: ({ disabled }: { disabled: boolean }) => <div data-testid="tester" data-disabled={disabled} />,
}));
vi.mock('@xyflow/react', () => ({
    Background: () => null,
    BackgroundVariant: { Dots: 'dots' },
    Panel: ({ children }: { children: ReactNode }) => children,
    ReactFlow: ({ nodesDraggable, children }: { nodesDraggable: boolean; children: ReactNode }) => <div data-testid="canvas" data-editable={nodesDraggable}>{children}</div>,
}));
vi.mock('./components/WorkflowEditorHeader', () => ({
    WorkflowEditorHeader: ({ activeVersionLabel, onHistoryClick, onBackToDraft, saveWorkflow, draft, onPublished }: {
        draft?: { version_number: number };
        onPublished: () => void;
        activeVersionLabel: string;
        onHistoryClick: () => void;
        onBackToDraft: () => void;
        saveWorkflow: () => void;
    }) => <div>
        <span data-testid="version-label">{activeVersionLabel}</span>
        <button onClick={onHistoryClick}>History</button>
        <button onClick={onBackToDraft}>Back to draft</button>
        <button onClick={saveWorkflow}>Save</button>
        {draft && <button onClick={onPublished}>Publish v{draft.version_number}</button>}
    </div>,
}));

const version = (number: number, status: string): WorkflowVersionResponse => ({
    id: 100 + number, version_number: number, status,
    workflow_json: { nodes: [], edges: [] }, created_at: '2026-01-01T00:00:00Z',
});

beforeEach(() => {
    vi.clearAllMocks();
    mocks.query = 'version=3&source=campaign';
    mocks.versions.mockResolvedValue({ data: [version(21, 'draft'), version(20, 'published')] });
    mocks.tools.mockResolvedValue({ data: [] });
});

it('refreshes the canvas and draft version after saving a retained builder session', async () => {
    mocks.query = 'view=builder';
    const nodes = [{ id: 'updated', data: { name: 'Updated step' } }];
    const saved = { name: 'Agent', workflow_definition: { nodes, edges: [] }, workflow_configurations: { max_call_duration: 600 }, version_number: 22, version_status: 'draft' };
    mocks.workflow.mockResolvedValue({ data: saved });
    render(<RenderWorkflow workflowId={12} initialWorkflowName="Agent" initialVersionNumber={21} initialVersionStatus="published" user={{ id: '1' }} />);
    expect(screen.getByRole('button', { name: 'View: builder' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Builder saved' }));
    await waitFor(() => expect(mocks.state.setNodes).toHaveBeenCalledWith(nodes));
    expect(mocks.state.setEdges).toHaveBeenCalledWith([]);
    // Settings the assistant changed are taken too, so a later save in the
    // editor does not send the old ones back.
    expect(mocks.state.loadSaved).toHaveBeenCalledWith(saved);
    expect(mocks.state.setIsDirty).toHaveBeenCalledWith(false);
    expect(screen.getByTestId('version-label').textContent).toContain('v22');
    expect(mocks.replace).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Publish v22' })).toBeDefined();
});

it('keeps the published state when an older history request arrives late', async () => {
    mocks.query = 'view=canvas';
    let finish!: (response: unknown) => void;
    mocks.versions.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
    render(<RenderWorkflow workflowId={12} initialWorkflowName="Agent" initialVersionNumber={21} initialVersionStatus="draft"
        initialDraft={version(21, 'draft')} user={{ id: '1' }} />);
    fireEvent.click(screen.getByRole('button', { name: 'History' }));
    fireEvent.click(screen.getByRole('button', { name: 'Close version history' }));
    fireEvent.click(screen.getByRole('button', { name: 'Publish v21' }));
    await act(async () => finish({ data: [version(21, 'draft'), version(20, 'published')] }));
    expect(screen.getByTestId('version-label').textContent).toBe('v21 (Published)');
    expect(screen.queryByRole('button', { name: 'Publish v21' })).toBeNull();
    expect(mocks.versions).toHaveBeenCalledOnce();
});

it('holds test calls while the builder is applying changes', () => {
    mocks.query = 'view=builder';
    render(<RenderWorkflow workflowId={12} initialWorkflowName="Agent" initialVersionNumber={21} initialVersionStatus="draft" user={{ id: '1' }} />);
    expect(screen.getByTestId('tester').getAttribute('data-disabled')).toBe('false');
    fireEvent.click(screen.getByRole('button', { name: 'Start builder update' }));
    expect(screen.getByTestId('tester').getAttribute('data-disabled')).toBe('true');
    fireEvent.click(screen.getByRole('button', { name: 'Finish builder update' }));
    expect(screen.getByTestId('tester').getAttribute('data-disabled')).toBe('false');
});

it('refreshes the tool catalog after the builder creates and attaches a tool', async () => {
    mocks.query = 'view=builder';
    const nodes = [{ id: 'agent', data: { name: 'Agent', tool_uuids: ['new-tool'] } }];
    mocks.workflow.mockResolvedValue({ data: { workflow_definition: { nodes, edges: [] }, version_number: 22, version_status: 'draft' } });
    render(<RenderWorkflow workflowId={12} initialWorkflowName="Agent" user={{ id: '1' }} />);
    await waitFor(() => expect(mocks.tools).toHaveBeenCalledOnce());
    mocks.tools.mockResolvedValue({ data: [{ tool_uuid: 'new-tool', name: 'Transfer to support' }] });

    fireEvent.click(screen.getByRole('button', { name: 'Builder saved' }));

    await screen.findByText('Transfer to support');
    expect(mocks.tools).toHaveBeenCalledTimes(2);
    expect(mocks.state.setNodes).toHaveBeenCalledWith(nodes);
    expect(mocks.save).not.toHaveBeenCalled();
});

it('loads the saved tool bindings even when refreshing the catalog fails', async () => {
    const logError = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    try {
        mocks.query = 'view=builder';
        const nodes = [{ id: 'agent', data: { name: 'Agent', tool_uuids: ['new-tool'] } }];
        mocks.workflow.mockResolvedValue({ data: { workflow_definition: { nodes, edges: [] }, version_number: 22, version_status: 'draft' } });
        render(<RenderWorkflow workflowId={12} initialWorkflowName="Agent" user={{ id: '1' }} />);
        await waitFor(() => expect(mocks.tools).toHaveBeenCalledOnce());
        mocks.tools.mockResolvedValue({ error: { detail: 'Unavailable' } });

        fireEvent.click(screen.getByRole('button', { name: 'Builder saved' }));

        await waitFor(() => expect(mocks.state.setNodes).toHaveBeenCalledWith(nodes));
        expect(screen.getByTestId('version-label').textContent).toContain('v22');
        expect(mocks.save).not.toHaveBeenCalled();
        expect(logError).toHaveBeenCalled();
    } finally {
        logError.mockRestore();
    }
});

it.each(['archived', 'published'])('opens a linked %s version read-only before history loads', async status => {
    render(<RenderWorkflow workflowId={12} initialWorkflowName="Agent" user={{ id: '1' }} initialSelectedVersion={version(3, status)} />);
    expect(screen.getByTestId('canvas').getAttribute('data-editable')).toBe('false');
    expect(screen.getByTestId('tester').getAttribute('data-disabled')).toBe('true');
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(mocks.save).not.toHaveBeenCalled();
    expect(mocks.versions).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'History' }));
    await screen.findByRole('button', { name: /^v20/ });
    expect(screen.getByTestId('version-label').textContent).toContain('v3');
    expect(screen.getByTestId('canvas').getAttribute('data-editable')).toBe('false');
});

it('updates version metadata in history while preserving the selected historical version', async () => {
    mocks.updateMetadata.mockResolvedValueOnce({ data: { id: 120, version_name: 'Updated release', change_description: 'Corrected notes' } });
    render(<RenderWorkflow workflowId={12} initialWorkflowName="Agent" user={{ id: '1' }} initialSelectedVersion={version(3, 'archived')} />);
    fireEvent.click(screen.getByRole('button', { name: 'History' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Edit details for v20' }));
    fireEvent.change(screen.getByLabelText('Version name (optional)'), { target: { value: 'Updated release' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
    await screen.findByText('Updated release');
    expect(screen.getByText('Corrected notes')).toBeTruthy();
    expect(screen.getByTestId('version-label').textContent).toContain('v3');
    expect(mocks.push).not.toHaveBeenCalled();
    expect(mocks.versions).toHaveBeenCalledOnce();
});

it('updates shareable URLs from history and clears only the version when returning to the draft', async () => {
    render(<RenderWorkflow workflowId={12} initialWorkflowName="Agent" user={{ id: '1' }} initialSelectedVersion={version(3, 'archived')} />);
    fireEvent.click(screen.getByRole('button', { name: 'History' }));
    fireEvent.click(await screen.findByRole('button', { name: /^v20/ }));
    expect(mocks.push).toHaveBeenCalledWith('/workflow/12?version=20&source=campaign', { scroll: false });
    fireEvent.click(screen.getByRole('button', { name: 'Back to draft' }));
    await waitFor(() => expect(mocks.push).toHaveBeenCalledWith('/workflow/12?source=campaign', { scroll: false }));
});

it.each(['current', 'historical'])('selects the editable published version from the %s view when no draft exists', async view => {
    mocks.query = view === 'current' ? 'source=campaign' : 'version=3&source=campaign';
    mocks.versions.mockResolvedValue({ data: [version(20, 'published'), version(3, 'archived')] });
    render(<RenderWorkflow
        workflowId={12}
        initialWorkflowName="Agent"
        initialVersionNumber={20}
        initialVersionStatus="published"
        initialSelectedVersion={view === 'historical' ? version(3, 'archived') : undefined}
        user={{ id: '1' }}
    />);

    fireEvent.click(screen.getByRole('button', { name: 'History' }));
    fireEvent.click(await screen.findByRole('button', { name: /^v20/ }));

    expect(mocks.push).toHaveBeenCalledWith('/workflow/12?source=campaign', { scroll: false });
});

it.each([
    ['source=campaign&view=canvas', 'canvas', '/workflow/12?source=campaign&view=model'],
    ['source=campaign&view=model', 'model', '/workflow/12?source=campaign&view=canvas'],
])('keeps the editor view in the URL (%s)', (query, view, next) => {
    mocks.query = query;
    mocks.versions.mockResolvedValue({ data: [version(20, 'draft')] });
    render(<RenderWorkflow workflowId={12} initialWorkflowName="Agent" initialVersionNumber={20} initialVersionStatus="draft" user={{ id: '1' }} />);

    fireEvent.click(screen.getByRole('button', { name: `View: ${view}` }));

    expect(mocks.replace).toHaveBeenCalledWith(next, { scroll: false });
});

it.each(['source=campaign', 'source=campaign&view=recordings'])('rewrites a URL without a known view to the canvas (%s)', query => {
    mocks.query = query;
    mocks.versions.mockResolvedValue({ data: [version(20, 'draft')] });
    render(<RenderWorkflow workflowId={12} initialWorkflowName="Agent" initialVersionNumber={20} initialVersionStatus="draft" user={{ id: '1' }} />);

    expect(screen.getByRole('button', { name: 'View: canvas' })).toBeTruthy();
    expect(mocks.replace).toHaveBeenCalledWith('/workflow/12?source=campaign&view=canvas', { scroll: false });
});

it('blocks canvas edits and saves during a builder run, then restores editing', () => {
    mocks.query = 'view=builder';
    render(<RenderWorkflow workflowId={12} initialWorkflowName="Agent" user={{ id: '1' }} />);
    fireEvent.click(screen.getByRole('button', { name: 'Start builder update' }));
    expect(screen.getByTestId('canvas').getAttribute('data-editable')).toBe('false');
    expect(screen.getByTestId('canvas').parentElement?.hasAttribute('inert')).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(mocks.save).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Finish builder update' }));
    expect(screen.getByTestId('canvas').getAttribute('data-editable')).toBe('true');
});
