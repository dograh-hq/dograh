import { act, fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';

import type { WorkflowRunsTableProps } from '@/components/workflow-runs';
import type { ActiveFilter } from '@/types/filters';

import { CampaignRuns } from './CampaignRuns';

const mocks = vi.hoisted(() => ({
    request: vi.fn(),
    push: vi.fn(),
}));

const statusFilter: ActiveFilter = {
    attribute: { id: 'status', type: 'radio', label: 'Status', config: {} },
    value: { status: 'completed' },
    isValid: true,
};

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: mocks.push }) }));
vi.mock('@/client/sdk.gen', () => ({
    getCampaignRunsApiV1CampaignCampaignIdRunsGet: mocks.request,
}));
vi.mock('@/lib/auth', () => ({
    useAuth: () => ({ isAuthenticated: true, loading: false }),
}));
vi.mock('@/hooks/useDispositionCodes', () => ({
    useDispositionCodes: () => ({ codes: [] }),
}));
vi.mock('@/components/workflow-runs', () => ({
    WorkflowRunsTable: (props: WorkflowRunsTableProps) => (
        <>
            {!props.loading && <button onClick={() => props.onPageChange(2)}>Next page</button>}
            <button onClick={() => props.onFiltersChange([statusFilter])}>Set status filter</button>
            <button onClick={props.onApplyFilters}>Apply filters</button>
            <p>Page {props.currentPage}</p>
            <p>{props.error}</p>
            {props.runs.map(run => <p key={run.id}>Run {run.id}</p>)}
        </>
    ),
}));

function runsPage(page: number, id: number) {
    return { data: { runs: [{ id }], page, total_pages: 3, total_count: 100 } };
}

beforeEach(() => {
    mocks.request.mockReset();
    mocks.push.mockReset();
});

it.each(['success', 'API error', 'network rejection'])('ignores a late %s from an obsolete page request', async (outcome) => {
    const pageTwo = Promise.withResolvers<ReturnType<typeof runsPage> | { error: { detail: string } }>();
    const filtered = Promise.withResolvers<ReturnType<typeof runsPage>>();
    mocks.request.mockImplementation(({ query }) => {
        if (query.filters) return filtered.promise;
        return query.page === 2 ? pageTwo.promise : Promise.resolve(runsPage(1, 101));
    });

    render(<CampaignRuns campaignId={7} workflowId={9} />);
    await screen.findByText('Run 101');
    fireEvent.click(screen.getByRole('button', { name: 'Next page' }));
    fireEvent.click(screen.getByRole('button', { name: 'Set status filter' }));
    fireEvent.click(screen.getByRole('button', { name: 'Apply filters' }));

    await act(async () => filtered.resolve(runsPage(1, 303)));
    expect(screen.getByText('Run 303')).toBeTruthy();

    await act(async () => {
        if (outcome === 'success') {
            pageTwo.resolve(runsPage(2, 202));
        } else if (outcome === 'API error') {
            pageTwo.resolve({ error: { detail: 'Earlier request failed' } });
        } else {
            pageTwo.reject(new Error('Earlier request failed'));
        }
    });
    expect(screen.getByText('Run 303')).toBeTruthy();
    expect(screen.queryByText('Run 202')).toBeNull();
    expect(screen.queryByText('Failed to load campaign runs')).toBeNull();
    expect(screen.getByText('Page 1')).toBeTruthy();
    expect(mocks.request.mock.calls.map(([request]) => [
        request.query.page,
        Boolean(request.query.filters),
    ])).toEqual([[1, false], [2, false], [1, true]]);
    expect(mocks.request.mock.calls[1][0].signal.aborted).toBe(true);
});
