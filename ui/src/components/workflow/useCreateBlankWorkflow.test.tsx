import { act, fireEvent, render, screen } from '@testing-library/react';
import { Suspense, use, useState } from 'react';
import { describe, expect, it, vi } from 'vitest';

import { createWorkflowApiV1WorkflowCreateDefinitionPost } from '@/client/sdk.gen';

import { useCreateBlankWorkflow } from './useCreateBlankWorkflow';

const { push } = vi.hoisted(() => ({ push: vi.fn() }));
vi.mock('next/navigation', () => ({ useRouter: () => ({ push }) }));
vi.mock('@/lib/auth', () => ({
    useAuth: () => ({ user: {}, loading: false, getAccessToken: async () => 'token' }),
}));
vi.mock('@/client/sdk.gen', () => ({ createWorkflowApiV1WorkflowCreateDefinitionPost: vi.fn() }));

describe('blank canvas creation', () => {
    it('keeps the action pending from selection until the editor commits', async () => {
        const creation = Promise.withResolvers<{ data: { id: number } }>();
        const editor = Promise.withResolvers<string>();
        vi.mocked(createWorkflowApiV1WorkflowCreateDefinitionPost).mockImplementation(
            () => creation.promise as ReturnType<typeof createWorkflowApiV1WorkflowCreateDefinitionPost>,
        );

        function WorkflowList() {
            const { createBlankWorkflow, pendingLabel } = useCreateBlankWorkflow();
            return <button disabled={Boolean(pendingLabel)} onClick={createBlankWorkflow}>
                {pendingLabel ?? 'Blank Canvas'}
            </button>;
        }

        function Router() {
            const [opening, setOpening] = useState(false);
            push.mockImplementation(() => setOpening(true));
            return opening ? use(editor.promise) : <WorkflowList />;
        }

        render(<Suspense fallback="Loading"><Router /></Suspense>);
        fireEvent.click(screen.getByRole('button', { name: 'Blank Canvas' }));
        expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Creating Agent…' }).disabled).toBe(true);

        await act(async () => creation.resolve({ data: { id: 42 } }));
        const definition = vi.mocked(createWorkflowApiV1WorkflowCreateDefinitionPost).mock.calls[0][0].body.workflow_definition;
        expect(definition).toHaveProperty('nodes.0.type', 'startCall');
        for (const flag of ['selected', 'dragging', 'selected_through_edge', 'hovered_through_edge', 'invalid', 'validationMessage']) {
            expect(definition).not.toHaveProperty(`nodes.0.data.${flag}`);
        }
        expect(push).toHaveBeenCalledWith('/workflow/42');
        expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Opening Agent…' }).disabled).toBe(true);

        await act(async () => editor.resolve('Workflow editor'));
        expect(screen.getByText('Workflow editor')).toBeTruthy();
    });
});
