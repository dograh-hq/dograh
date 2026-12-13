import { Blob as NodeBlob } from 'node:buffer';

import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, expect, it, vi } from 'vitest';

import ReportsPage from './page';

vi.mock('@/lib/auth', () => ({ useAuth: () => ({ isAuthenticated: true }) }));
vi.mock('@/components/layout/PageLayout', () => ({
  PageLayout: ({ children }: { children: ReactNode }) => <>{children}</>,
}));
vi.mock('./components/DispositionChart', () => ({ DispositionChart: () => null }));
vi.mock('./components/DurationChart', () => ({ DurationChart: () => null }));
vi.mock('./components/MetricsCards', () => ({ MetricsCards: () => null }));
vi.mock('@/client/sdk.gen', () => ({
  getWorkflowOptionsApiV1OrganizationsReportsWorkflowsGet: async () => ({ data: [] }),
  getPreferencesApiV1OrganizationsPreferencesGet: async () => ({ data: {} }),
  getDailyReportApiV1OrganizationsReportsDailyGet: async () => ({
    data: { metrics: { total_runs: 1 }, disposition_distribution: [], call_duration_distribution: [] },
  }),
  getDailyRunsDetailApiV1OrganizationsReportsDailyRunsGet: async () => ({
    data: [{
      phone_number: '+15550101',
      disposition: `Don't call: "busy, retry later"`,
      duration_seconds: 7,
      workflow_id: 1,
      run_id: 2,
    }],
  }),
}));

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it('doubles embedded quotes in the downloaded Daily Reports CSV', async () => {
  const createObjectURL = vi.fn<(blob: NodeBlob) => string>(() => 'blob:daily-report');
  vi.stubGlobal('Blob', NodeBlob);
  vi.stubGlobal('URL', class extends URL { static createObjectURL = createObjectURL; });
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});

  render(<ReportsPage />);
  fireEvent.click(await screen.findByRole('button', { name: 'Download CSV' }));
  await waitFor(() => expect(createObjectURL).toHaveBeenCalledOnce());

  const blob = createObjectURL.mock.calls[0][0];
  expect(await blob.text()).toContain(`"+15550101","Don't call: ""busy, retry later""","7",`);
});
