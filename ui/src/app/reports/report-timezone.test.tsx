import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import ReportsPage from './page';

const mocks = vi.hoisted(() => ({ preferences: vi.fn(), report: vi.fn(), runs: vi.fn() }));
vi.mock('@/client/sdk.gen', () => ({
  getPreferencesApiV1OrganizationsPreferencesGet: mocks.preferences,
  getDailyReportApiV1OrganizationsReportsDailyGet: mocks.report,
  getDailyRunsDetailApiV1OrganizationsReportsDailyRunsGet: mocks.runs,
  getWorkflowOptionsApiV1OrganizationsReportsWorkflowsGet: vi.fn(async () => ({ data: [] })),
}));
vi.mock('@/lib/auth', () => ({ useAuth: () => ({ isAuthenticated: true, loading: false }) }));
vi.mock('@/components/layout/PageLayout', () => ({
  PageLayout: ({ actions, children }: { actions: ReactNode; children: ReactNode }) => (
    <main>{actions}{children}</main>
  ),
}));
vi.mock('./components/DispositionChart', () => ({ DispositionChart: () => null }));
vi.mock('./components/DurationChart', () => ({ DurationChart: () => null }));

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(new Date('2026-12-02T02:30:00Z'));
  mocks.preferences.mockReset();
  mocks.report.mockReset().mockResolvedValue({});
});
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it('uses the organization calendar day for the first report and the latest navigable day', async () => {
  let completePreferences!: (result: { data: { timezone: string } }) => void;
  mocks.preferences.mockReturnValue(new Promise((resolve) => {
    completePreferences = resolve;
  }));
  const { container } = render(<ReportsPage />);

  await act(async () => completePreferences({ data: { timezone: 'America/Los_Angeles' } }));
  await waitFor(() => expect(mocks.report).toHaveBeenCalledWith(expect.objectContaining({
    query: { date: '2026-12-01', timezone: 'America/Los_Angeles' },
  })));
  expect(mocks.report).toHaveBeenCalledTimes(1);

  const next = container.querySelector('.lucide-chevron-right')?.closest('button');
  const previous = container.querySelector('.lucide-chevron-left')?.closest('button');
  if (!next || !previous) throw new Error('Could not find the report day navigation');
  expect(next.disabled).toBe(true);
  expect(screen.getByText('Dec 01, 2026')).toBeTruthy();

  fireEvent.click(previous);
  await waitFor(() => expect(mocks.report).toHaveBeenLastCalledWith(expect.objectContaining({
    query: { date: '2026-11-30', timezone: 'America/Los_Angeles' },
  })));
  expect(next.disabled).toBe(false);

  fireEvent.click(next);
  await waitFor(() => expect(mocks.report).toHaveBeenLastCalledWith(expect.objectContaining({
    query: { date: '2026-12-01', timezone: 'America/Los_Angeles' },
  })));
  expect(next.disabled).toBe(true);
});

it('uses the fallback timezone calendar day when preferences are unavailable', async () => {
  const logError = vi.spyOn(console, 'error').mockImplementation(() => {});
  mocks.preferences.mockResolvedValue({ error: { detail: 'Preferences unavailable' } });
  render(<ReportsPage />);

  await waitFor(() => expect(mocks.report).toHaveBeenCalledWith(expect.objectContaining({
    query: { date: '2026-12-01', timezone: 'America/New_York' },
  })));
  expect(mocks.report).toHaveBeenCalledTimes(1);
  expect(logError).toHaveBeenCalledWith('Failed to fetch organization preferences:', 'Preferences unavailable');
});

it('allows the latest report day when the organization calendar is ahead of the browser', async () => {
  vi.setSystemTime(new Date('2026-12-01T19:00:00Z'));
  mocks.preferences.mockResolvedValue({ data: { timezone: 'Asia/Tokyo' } });
  const { container } = render(<ReportsPage />);

  await waitFor(() => expect(mocks.report).toHaveBeenCalledWith(expect.objectContaining({
    query: { date: '2026-12-02', timezone: 'Asia/Tokyo' },
  })));
  expect(screen.getByText('Dec 02, 2026')).toBeTruthy();
  expect(container.querySelector('.lucide-chevron-right')?.closest('button')?.disabled).toBe(true);
});

it.each([
  ['2026-12-02T02:30:00Z', 'America/Los_Angeles', '2026-12-01', 'Dec 01, 2026', 1],
  ['2026-12-01T19:00:00Z', 'Asia/Tokyo', '2026-12-02', 'Dec 02, 2026', 2],
] as const)('keeps the picker and CSV on the organization day at %s', async (now, timezone, date, label, day) => {
  vi.setSystemTime(new Date(now));
  mocks.preferences.mockResolvedValue({ data: { timezone } });
  mocks.report.mockResolvedValue({ data: {
    date, timezone, workflow_id: null,
    metrics: { total_runs: 1, xfer_count: 0 },
    disposition_distribution: [], call_duration_distribution: [],
  } });
  mocks.runs.mockReset().mockResolvedValue({ data: [{
    phone_number: '', disposition: 'completed', duration_seconds: 10, workflow_id: 1, run_id: 2,
  }] });
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL = vi.fn(() => 'blob:report');
  });
  const downloads: string[] = [];
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
    downloads.push(this.download);
  });
  render(<ReportsPage />);

  fireEvent.click(await screen.findByRole('button', { name: 'Download CSV' }));
  await waitFor(() => expect(mocks.runs).toHaveBeenCalledWith(expect.objectContaining({
    query: { date, timezone },
  })));
  await waitFor(() => expect(downloads).toEqual([`workflow_runs_${date}_all_workflows.csv`]));

  fireEvent.click(screen.getByRole('button', { name: label }));
  const today = await screen.findByRole<HTMLButtonElement>('button', { name: new RegExp(`December ${day}(st|nd), 2026`) });
  const tomorrow = screen.getByRole<HTMLButtonElement>('button', { name: new RegExp(`December ${Number(day) + 1}(nd|rd), 2026`) });
  expect(today.disabled).toBe(false);
  expect(today.getAttribute('aria-label')).toContain('Today');
  expect(tomorrow.disabled).toBe(true);
});
