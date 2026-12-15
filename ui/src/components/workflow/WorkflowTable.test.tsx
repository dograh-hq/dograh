import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { expect, it, vi } from 'vitest';

import { WorkflowTable } from './WorkflowTable';

const mocks = vi.hoisted(() => ({
    list: vi.fn(),
    replace: vi.fn(),
    user: { id: 1 },
}));

vi.mock('next/navigation', () => ({
    useSearchParams: () => new URLSearchParams('page=3&folder_7_page=2'),
    useRouter: () => ({ replace: mocks.replace }),
}));
vi.mock('@/lib/auth', () => ({ useAuth: () => ({ user: mocks.user, loading: false }) }));
vi.mock('@/hooks/useOrganizationTimezone', () => ({ useOrganizationTimezone: () => 'UTC' }));
vi.mock('@/client/sdk.gen', () => ({ listAgentsApiV1WorkflowListingGet: mocks.list }));

it('pages and sorts one folder independently and clamps the page after moving an agent', async () => {
    mocks.list.mockResolvedValue({
        data: [{ id: 51, name: 'Sales', status: 'active', created_at: '2026-01-01T00:00:00Z' }],
    });
    const props = { prefix: 'folder_7_', currentFolderId: 7, showArchived: false };
    const { rerender } = render(<WorkflowTable {...props} count={51} />);
    await screen.findByText('Sales');
    expect(mocks.list.mock.calls[0][0].query).toMatchObject({
        folder_id: 7, page: 2, limit: 50, sort_by: 'created_at', sort_order: 'desc',
    });
    fireEvent.click(screen.getByRole('button', { name: 'Previous' }));
    expect(mocks.replace.mock.lastCall?.[0]).toBe('/workflow?page=3&folder_7_page=1');
    const header = screen.getByRole('button', { name: 'Agent Name' });
    expect(header.classList.contains('cursor-pointer')).toBe(true);
    fireEvent.click(header);
    expect(mocks.replace.mock.lastCall?.[0]).toBe('/workflow?page=3&folder_7_page=1&folder_7_sort_by=name&folder_7_sort_order=asc');
    rerender(<WorkflowTable {...props} count={50} />);
    await waitFor(() => expect(mocks.list.mock.lastCall?.[0].query.page).toBe(1));
    expect(screen.queryByText('Page 2 of 2')).toBeNull();
});
