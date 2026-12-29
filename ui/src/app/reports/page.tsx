'use client';

import { addDays, format, subDays } from 'date-fns';
import { Calendar, ChevronLeft, ChevronRight, Download } from 'lucide-react';
import { useEffect, useState } from 'react';

import {
  getDailyReportApiV1OrganizationsReportsDailyGet,
  getDailyRunsDetailApiV1OrganizationsReportsDailyRunsGet,
  getPreferencesApiV1OrganizationsPreferencesGet,
  getWorkflowOptionsApiV1OrganizationsReportsWorkflowsGet
} from '@/client/sdk.gen';
import type { WorkflowRunDetail } from '@/client/types.gen';
import { PageLayout } from '@/components/layout/PageLayout';
import { Button } from '@/components/ui/button';
import { Calendar as CalendarPicker } from '@/components/ui/calendar';
import { Card } from '@/components/ui/card';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { Skeleton } from '@/components/ui/skeleton';
import { detailFromError } from '@/lib/apiError';
import { useAuth } from '@/lib/auth';
import { uiText } from "@/lib/uiText";

import { DispositionChart } from './components/DispositionChart';
import { DurationChart } from './components/DurationChart';
import { MetricsCards } from './components/MetricsCards';

interface WorkflowOption {
  id: number;
  name: string;
}

interface DailyReport {
  date: string;
  timezone: string;
  workflow_id: number | null;
  metrics: {
    total_runs: number;
    xfer_count: number;
  };
  disposition_distribution: Array<{
    disposition: string;
    count: number;
    percentage: number;
  }>;
  call_duration_distribution: Array<{
    bucket: string;
    range_start: number;
    range_end: number | null;
    count: number;
    percentage: number;
  }>;
}

function reportCalendar(timezone: string) {
  const formatter = new Intl.DateTimeFormat('en-US', {
    timeZone: timezone,
    year: 'numeric',
    month: 'numeric',
    day: 'numeric',
  });
  return { timezone, formatter };
}

const defaultReportCalendar = reportCalendar('America/New_York');

export default function ReportsPage() {
  const [chosenDate, setSelectedDate] = useState<Date | null>(null);
  const [selectedWorkflow, setSelectedWorkflow] = useState<string>('all');
  const [workflows, setWorkflows] = useState<WorkflowOption[]>([]);
  const [report, setReport] = useState<DailyReport | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [calendar, setCalendar] = useState<ReturnType<typeof reportCalendar> | null>(null);
  const auth = useAuth();
  const timezone = calendar?.timezone;
  const calendarParts = Object.fromEntries(
    (calendar ?? defaultReportCalendar).formatter.formatToParts(new Date()).map(({ type, value }) => [type, value]),
  );
  // DayPicker expects a browser-local Date. Carry the report's year, month and day as its local fields.
  const today = new Date(Number(calendarParts.year), Number(calendarParts.month) - 1, Number(calendarParts.day));
  const selectedDate = chosenDate ?? today;
  const dateStr = format(selectedDate, 'yyyy-MM-dd');

  // Fetch workflows on mount
  useEffect(() => {
    const fetchWorkflows = async () => {
      if (auth.loading || !auth.isAuthenticated) return;

      try {
        const response = await getWorkflowOptionsApiV1OrganizationsReportsWorkflowsGet({
        });
        if (response.data) {
          setWorkflows(response.data);
        }
      } catch (err) {
        console.error('Failed to fetch workflows:', err);
      }
    };
    fetchWorkflows();
  }, [auth.isAuthenticated, auth.loading]);

  useEffect(() => {
    if (auth.loading || !auth.isAuthenticated) {
      setCalendar(null);
      return;
    }
    const controller = new AbortController();
    const fetchPreferences = async () => {
      try {
        const response = await getPreferencesApiV1OrganizationsPreferencesGet({ signal: controller.signal });
        if (controller.signal.aborted) return;
        if (response.error) {
          console.error('Failed to fetch organization preferences:', detailFromError(response.error, 'Preferences unavailable'));
          setCalendar(defaultReportCalendar);
          return;
        }
        setCalendar(response.data?.timezone ? reportCalendar(response.data.timezone) : defaultReportCalendar);
      } catch (err) {
        if (!controller.signal.aborted) {
          console.error('Failed to fetch organization preferences:', err);
          setCalendar(defaultReportCalendar);
        }
      }
    };
    fetchPreferences();
    return () => controller.abort();
  }, [auth.isAuthenticated, auth.loading]);

  // Fetch report data when date or workflow changes
  useEffect(() => {
    setError(null);
    setReport(null);
    if (auth.loading || !auth.isAuthenticated) {
      setLoading(auth.loading);
      return;
    }
    setLoading(true);
    if (!timezone) return;

    const controller = new AbortController();
    const { signal } = controller;
    const fetchReport = async () => {
      try {
        const workflowId = selectedWorkflow === 'all' ? undefined : parseInt(selectedWorkflow);

        const response = await getDailyReportApiV1OrganizationsReportsDailyGet({
          signal,
          query: {
            date: dateStr,
            timezone,
            ...(workflowId && { workflow_id: workflowId })
          },
        });

        if (signal.aborted) return;
        if (response.error || !response.data) {
          setError(detailFromError(response.error, uiText("Failed to load report data")));
          return;
        }
        setReport(response.data as DailyReport);
      } catch (err) {
        if (signal.aborted) return;
        console.error('Failed to fetch report:', err);
        setError(uiText("Failed to load report data"));
      } finally {
        if (!signal.aborted) setLoading(false);
      }
    };

    fetchReport();
    return () => controller.abort();
  }, [dateStr, selectedWorkflow, timezone, auth.isAuthenticated, auth.loading]);

  const handlePreviousDay = () => {
    setSelectedDate(subDays(selectedDate, 1));
  };

  const handleNextDay = () => {
    setSelectedDate(addDays(selectedDate, 1));
  };

  const handleDownloadCSV = async () => {
    if (!auth.isAuthenticated || !timezone) return;

    try {
      const workflowId = selectedWorkflow === 'all' ? undefined : parseInt(selectedWorkflow);

      // Fetch detailed runs data
      const response = await getDailyRunsDetailApiV1OrganizationsReportsDailyRunsGet({
        query: {
          date: dateStr,
          timezone,
          ...(workflowId && { workflow_id: workflowId })
        },
      });

      if (response.data && response.data.length > 0) {
        // Prepare CSV content
        const headers = [uiText("Phone Number"), 'Disposition', uiText("Duration (seconds)"), uiText("Workflow Run URL")];
        const rows = response.data.map((run: WorkflowRunDetail) => {
          const url = `${window.location.origin}/workflow/${run.workflow_id}/run/${run.run_id}`;
          return [
            run.phone_number || '',
            run.disposition || '',
            run.duration_seconds.toString(),
            url
          ];
        });

        // Create CSV content
        const csvContent = [
          headers.join(','),
          ...rows.map((row) => row.map((cell) => `"${cell.replaceAll('"', '""')}"`).join(','))
        ].join('\n');

        // Create blob and download
        const blob = new Blob([csvContent], { type: 'text/csv;charset=utf-8;' });
        const link = document.createElement('a');
        const url = URL.createObjectURL(blob);

        const workflowName = selectedWorkflow === 'all'
          ? 'all_workflows'
          : workflows.find(w => w.id.toString() === selectedWorkflow)?.name?.replace(/\s+/g, '_') || 'workflow';

        link.setAttribute('href', url);
        link.setAttribute('download', `workflow_runs_${dateStr}_${workflowName}.csv`);
        link.style.visibility = 'hidden';
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
      } else {
        alert(uiText("No data available for download"));
      }
    } catch (err) {
      console.error('Failed to download CSV:', err);
      alert(uiText("Failed to download CSV data"));
    }
  };

  const latestDaySelected = dateStr >= format(today, 'yyyy-MM-dd');

  return (
    <PageLayout title={uiText("Daily Reports")} description={uiText("Review daily call outcomes and activity across your voice agents.")}
      actions={<div className="flex flex-wrap items-center gap-4">
        {/* Workflow Selector */}
        <Select value={selectedWorkflow} onValueChange={setSelectedWorkflow}>
          <SelectTrigger className="w-[200px]">
            <SelectValue placeholder={uiText("Select workflow")} />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="all">{uiText("All Workflows")}</SelectItem>
            {workflows.map((workflow) => (
              <SelectItem key={workflow.id} value={workflow.id.toString()}>
                {workflow.name}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>

        {/* Date Navigation */}
        <div className="flex items-center gap-2">
          <Button
            variant="outline"
            size="icon"
            onClick={handlePreviousDay}
            disabled={!timezone}
          >
            <ChevronLeft className="h-4 w-4" />
          </Button>

          <Popover>
            <PopoverTrigger asChild>
              <Button variant="outline" className="w-[200px]" disabled={!timezone}>
                <Calendar className="mr-2 h-4 w-4" />
                {format(selectedDate, uiText("MMM dd, yyyy"))}
              </Button>
            </PopoverTrigger>
            <PopoverContent className="w-auto p-0">
              <CalendarPicker
                mode="single"
                selected={selectedDate}
                today={today}
                onSelect={(date) => date && setSelectedDate(date)}
                disabled={{ after: today }}
              />
            </PopoverContent>
          </Popover>

          <Button
            variant="outline"
            size="icon"
            onClick={handleNextDay}
            disabled={!timezone || latestDaySelected}
          >
            <ChevronRight className="h-4 w-4" />
          </Button>
        </div>
      </div>}>
      {/* Timezone Display and Download Button */}
      <div className="flex flex-col sm:flex-row justify-between items-start sm:items-center gap-2">
        <div className="text-sm text-muted-foreground">
          {timezone && <>{uiText("Showing data for")} {timezone} {uiText("timezone")}</>}
          {selectedWorkflow !== 'all' && (
            <span> {uiText("• Filtered by:")} {workflows.find(w => w.id.toString() === selectedWorkflow)?.name}</span>
          )}
        </div>

        {/* Download CSV Button */}
        {!loading && report && report.metrics.total_runs > 0 && (
          <Button
            variant="outline"
            size="sm"
            onClick={handleDownloadCSV}
            className="flex items-center gap-2"
          >
            <Download className="h-4 w-4" />
            {uiText("Download CSV")}
          </Button>
        )}
      </div>

      {/* Loading State */}
      {loading && (
        <div className="space-y-6">
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <Skeleton className="h-[120px]" />
            <Skeleton className="h-[120px]" />
          </div>
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <Skeleton className="h-[300px]" />
            <Skeleton className="h-[300px]" />
          </div>
        </div>
      )}

      {/* Error State */}
      {error && !loading && (
        <Card className="p-6">
          <p className="text-center text-red-500">{error}</p>
        </Card>
      )}

      {/* Report Content */}
      {report && !loading && !error && (
        <>
          {/* Metrics Cards */}
          <MetricsCards metrics={report.metrics} />

          {/* Charts */}
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <DispositionChart data={report.disposition_distribution} />
            <DurationChart data={report.call_duration_distribution} />
          </div>

          {/* No Data Message */}
          {report.metrics.total_runs === 0 && (
            <Card className="p-6">
              <p className="text-center text-muted-foreground">
                {uiText("No workflow runs found for")} {format(selectedDate, uiText("MMMM dd, yyyy"))}
                {selectedWorkflow !== 'all' && ' for the selected workflow'}
              </p>
            </Card>
          )}
        </>
      )}
    </PageLayout>
  );
}
