import { fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';

import { campaignListPath } from '@/lib/campaignNavigation';

import CampaignsPage from './page';

const mocks = vi.hoisted(() => ({
    list: vi.fn(),
    replace: vi.fn((url: string) => window.history.replaceState(null, "", url)),
    push: vi.fn(),
    user: { id: 1 },
}));

vi.mock('next/navigation', () => ({
    useSearchParams: () => new URLSearchParams(window.location.search),
    useRouter: () => ({ replace: mocks.replace, push: mocks.push }),
}));
vi.mock('@/lib/auth', () => ({ useAuth: () => ({ user: mocks.user, loading: false }) }));
vi.mock('@/hooks/useOrganizationTimezone', () => ({ useOrganizationTimezone: () => 'UTC' }));
vi.mock('@/client/sdk.gen', () => ({ getCampaignsApiV1CampaignGet: mocks.list }));

beforeEach(() => {
    vi.clearAllMocks();
    window.history.replaceState(null, '', '/campaigns?page=2&sort_by=created_at&sort_order=asc');
    mocks.list.mockResolvedValue({
        data: {
            total_pages: 3,
            campaigns: [{ id: 51, name: 'Follow-up', state: 'created', created_at: '2026-01-01T00:00:00Z' }],
        },
    });
});

it('refetches the selected page and returns to page one when reversing the sort', async () => {
    const { rerender } = render(<CampaignsPage />);
    await screen.findByText('Page 2 of 3');
    expect(mocks.list.mock.calls[0][0].query).toEqual({
        page: 2, limit: 50, sort_by: 'created_at', sort_order: 'asc',
    });
    fireEvent.click(screen.getByRole('button', { name: 'Next' }));
    rerender(<CampaignsPage />);
    await screen.findByText('Page 3 of 3');
    expect(mocks.list.mock.lastCall?.[0].query).toEqual({
        page: 3, limit: 50, sort_by: 'created_at', sort_order: 'asc',
    });
    fireEvent.click(screen.getByRole('button', { name: 'View' }));
    const detail = new URL(mocks.push.mock.lastCall?.[0], window.location.origin);
    expect(detail.pathname).toBe('/campaigns/51');
    expect(campaignListPath(detail.searchParams.get('list'))).toBe('/campaigns?page=3&sort_by=created_at&sort_order=asc');

    fireEvent.click(screen.getByRole('button', { name: 'Created' }));
    rerender(<CampaignsPage />);
    await screen.findByText('Page 1 of 3');
    expect(mocks.list.mock.lastCall?.[0].query).toEqual({
        page: 1, limit: 50, sort_by: 'created_at', sort_order: 'desc',
    });
});

it('retries a failed page with its original sort', async () => {
    mocks.list.mockResolvedValueOnce({ error: { detail: 'Temporarily unavailable' } });
    render(<CampaignsPage />);
    fireEvent.click(await screen.findByRole('button', { name: 'Retry' }));
    await screen.findByText('Page 2 of 3');
    expect(mocks.list.mock.calls[1][0].query).toEqual(mocks.list.mock.calls[0][0].query);
});
