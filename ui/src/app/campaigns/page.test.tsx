import { fireEvent, render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';

import CampaignsPage from './page';

const mocks = vi.hoisted(() => ({
    list: vi.fn(),
    replace: vi.fn(),
    user: { id: 1 },
}));

vi.mock('next/navigation', () => ({
    useSearchParams: () => new URLSearchParams('page=2&sort_by=created_at&sort_order=asc'),
    useRouter: () => ({ replace: mocks.replace }),
}));
vi.mock('@/lib/auth', () => ({ useAuth: () => ({ user: mocks.user, loading: false }) }));
vi.mock('@/hooks/useOrganizationTimezone', () => ({ useOrganizationTimezone: () => 'UTC' }));
vi.mock('@/client/sdk.gen', () => ({ getCampaignsApiV1CampaignGet: mocks.list }));

it('keeps the sort when paging and goes to page one when reversing the sort', async () => {
    mocks.list.mockResolvedValue({
        data: {
            total_pages: 3,
            campaigns: [{ id: 51, name: 'Follow-up', state: 'created', created_at: '2026-01-01T00:00:00Z' }],
        },
    });
    render(<CampaignsPage />);
    await screen.findByText('Page 2 of 3');
    expect(mocks.list.mock.calls[0][0].query).toEqual({
        page: 2, limit: 50, sort_by: 'created_at', sort_order: 'asc',
    });
    fireEvent.click(screen.getByRole('button', { name: 'Next' }));
    expect(mocks.replace.mock.lastCall?.[0]).toBe('/campaigns?page=3&sort_by=created_at&sort_order=asc');
    fireEvent.click(screen.getByRole('button', { name: 'Created' }));
    expect(mocks.replace.mock.lastCall?.[0]).toBe('/campaigns?page=1&sort_by=created_at&sort_order=desc');
});
