import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { beforeEach, expect, it, vi } from 'vitest';

import ReportsPage from './page';

const mocks = vi.hoisted(() => ({
  auth: { isAuthenticated: true, loading: false },
  report: vi.fn(),
  preferences: vi.fn(),
  workflows: vi.fn(),
}));

vi.mock('@/client/sdk.gen', () => ({
  getDailyReportApiV1OrganizationsReportsDailyGet: mocks.report,
  getDailyRunsDetailApiV1OrganizationsReportsDailyRunsGet: vi.fn(),
  getPreferencesApiV1OrganizationsPreferencesGet: mocks.preferences,
  getWorkflowOptionsApiV1OrganizationsReportsWorkflowsGet: mocks.workflows,
}));
vi.mock('@/lib/auth', () => ({ useAuth: () => mocks.auth }));
vi.mock('@/components/layout/PageLayout', () => ({
  PageLayout: ({ actions, children }: { actions: ReactNode; children: ReactNode }) => (
    <main>{actions}{children}</main>
  ),
}));
vi.mock('./components/DispositionChart', () => ({ DispositionChart: () => null }));
vi.mock('./components/DurationChart', () => ({ DurationChart: () => null }));

function reportWithRuns(total: number) {
  return {
    data: {
      metrics: { total_runs: total, xfer_count: 0 },
      disposition_distribution: [],
      call_duration_distribution: [],
    },
  };
}

function goToPreviousDate(container: HTMLElement) {
  const button = container.querySelector('.lucide-chevron-left')?.closest('button');
  if (!button) throw new Error('Previous date button not found');
  fireEvent.click(button);
}

beforeEach(() => {
  mocks.auth.isAuthenticated = true;
  mocks.auth.loading = false;
  mocks.report.mockReset();
  mocks.preferences.mockReset().mockResolvedValue({ data: {} });
  mocks.workflows.mockReset().mockResolvedValue({ data: [] });
});

it('keeps the selected date report when an older request finishes later', async () => {
  let resolveOlder!: (report: ReturnType<typeof reportWithRuns>) => void;
  const older = new Promise<ReturnType<typeof reportWithRuns>>((resolve) => {
    resolveOlder = resolve;
  });
  mocks.report.mockReturnValueOnce(older).mockResolvedValueOnce(reportWithRuns(23));
  const { container } = render(<ReportsPage />);

  await waitFor(() => expect(mocks.report).toHaveBeenCalledTimes(1));
  goToPreviousDate(container);
  expect(await screen.findByText('23')).toBeTruthy();

  await act(async () => {
    resolveOlder(reportWithRuns(47));
  });

  expect(screen.getByText('23')).toBeTruthy();
  expect(screen.queryByText('47')).toBeNull();
});

it('shows a server error instead of reusing counts and download controls for the previous date', async () => {
  mocks.report
    .mockResolvedValueOnce(reportWithRuns(47))
    .mockResolvedValueOnce({ error: { detail: 'Report service temporarily unavailable' } });
  const { container } = render(<ReportsPage />);

  expect(await screen.findByText('47')).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Download CSV' })).toBeTruthy();
  goToPreviousDate(container);

  expect(await screen.findByText('Report service temporarily unavailable')).toBeTruthy();
  expect(screen.queryByText('47')).toBeNull();
  expect(screen.queryByRole('button', { name: 'Download CSV' })).toBeNull();
});

it('clears report loading when authentication is lost during a request', async () => {
  let completeReport!: (report: ReturnType<typeof reportWithRuns>) => void;
  mocks.report.mockReturnValue(new Promise<ReturnType<typeof reportWithRuns>>((resolve) => {
    completeReport = resolve;
  }));
  const { container, rerender } = render(<ReportsPage />);
  await waitFor(() => expect(mocks.report).toHaveBeenCalledTimes(1));
  const request = mocks.report.mock.calls[0][0];

  mocks.auth.isAuthenticated = false;
  rerender(<ReportsPage />);
  expect(request.signal.aborted).toBe(true);
  expect(container.querySelector('[data-slot="skeleton"]')).toBeNull();

  await act(async () => {
    completeReport(reportWithRuns(47));
  });
  expect(screen.queryByText('47')).toBeNull();
  expect(mocks.report).toHaveBeenCalledTimes(1);
});

it('shows loading only until unauthenticated startup finishes', () => {
  mocks.auth.isAuthenticated = false;
  mocks.auth.loading = true;
  const { container, rerender } = render(<ReportsPage />);
  expect(container.querySelector('[data-slot="skeleton"]')).not.toBeNull();

  mocks.auth.loading = false;
  rerender(<ReportsPage />);
  expect(container.querySelector('[data-slot="skeleton"]')).toBeNull();
  expect(mocks.report).not.toHaveBeenCalled();
});

it('waits for auth readiness before loading preferences, workflows, or reports', async () => {
  mocks.auth.loading = true;
  mocks.report.mockResolvedValue(reportWithRuns(47));
  const { container, rerender } = render(<ReportsPage />);
  await act(async () => {});

  expect(mocks.preferences).not.toHaveBeenCalled();
  expect(mocks.workflows).not.toHaveBeenCalled();
  expect(mocks.report).not.toHaveBeenCalled();
  expect(container.querySelector('[data-slot="skeleton"]')).not.toBeNull();

  mocks.auth.loading = false;
  rerender(<ReportsPage />);
  expect(await screen.findByText('47')).toBeTruthy();
  expect(mocks.preferences).toHaveBeenCalledTimes(1);
  expect(mocks.workflows).toHaveBeenCalledTimes(1);
  expect(mocks.report).toHaveBeenCalledTimes(1);
});
