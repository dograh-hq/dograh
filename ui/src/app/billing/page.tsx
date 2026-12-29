"use client";

import {
    ArrowRight,
    ChevronLeft,
    ChevronRight,
    CircleDollarSign,
    CreditCard,
    FileText,
    Info,
    RefreshCw,
    Tag,
} from "lucide-react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useMemo, useState } from "react";
import { toast } from "sonner";

import { createMpsCreditPurchaseUrlApiV1OrganizationsUsageMpsCreditsPurchaseUrlPost, getBillingCreditsApiV1OrganizationsBillingCreditsGet } from "@/client/sdk.gen";
import type { MpsBillingCreditsResponse, MpsCreditLedgerEntryResponse } from "@/client/types.gen";
import { PageLayout } from "@/components/layout/PageLayout";
import { DograhAccountConnectFlow } from "@/components/model-connections/DograhAccountConnect";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardFooter, CardHeader, CardTitle } from "@/components/ui/card";
import { Progress } from "@/components/ui/progress";
import { Skeleton } from "@/components/ui/skeleton";
import {
    Table,
    TableBody,
    TableCell,
    TableHead,
    TableHeader,
    TableRow,
} from "@/components/ui/table";
import { useAccess } from "@/context/AccessContext";
import { useAppConfig } from "@/context/AppConfigContext";
import { useDograhAccount } from "@/context/DograhAccountContext";
import { useOrgConfig } from "@/context/OrgConfigContext";
import { useOrganizationTimezone } from "@/hooks/useOrganizationTimezone";
import { Perm } from "@/lib/access/permissions";
import { detailFromError } from "@/lib/apiError";
import { useAuth } from "@/lib/auth";
import { getBillingActivity, getBillingDateRange, getBillingPeriod } from "@/lib/billingFilters";
import { formatDateTime } from "@/lib/dateTime";
import { trackMetaInitiateCheckout } from "@/lib/metaPixel";
import { uiText } from "@/lib/uiText";

import { BillingLedgerFilters } from "./BillingLedgerFilters";

const LEDGER_PAGE_SIZE = 50;
const PAGE_DESCRIPTION = uiText("Credits, balance, and usage for this workspace.");

const formatCredits = (value: number | null | undefined) => (
    (value ?? 0).toLocaleString(undefined, {
        maximumFractionDigits: 4,
        minimumFractionDigits: 0,
    })
);

const metricLabels: Record<string, string> = {
    agent_builder: uiText("Agent Builder"),
    ai_message: uiText("AI messages"),
    llm_tokens: uiText("LLM usage"),
    llm_provider_cost: uiText("LLM usage"),
    voice_minutes: uiText("Voice usage"),
    platform_usage: uiText("Platform usage"),
};

const formatTitleCase = (value: string | null | undefined) => (
    value ? value.replaceAll("_", " ").replace(/\b\w/g, (letter) => letter.toUpperCase()) : "-"
);

const getLedgerEntryLabel = (entry: MpsCreditLedgerEntryResponse) => {
    if (entry.metric_code) {
        return metricLabels[entry.metric_code] ?? formatTitleCase(entry.metric_code);
    }

    if (entry.entry_type === "grant") {
        return uiText("Credit grant");
    }

    if (entry.entry_type === "purchase") {
        return uiText("Credit purchase");
    }

    return formatTitleCase(entry.entry_type);
};

const formatBillableQuantity = (entry: MpsCreditLedgerEntryResponse) => {
    if (entry.billable_quantity == null || !entry.quantity_unit) {
        return null;
    }

    let unit = entry.quantity_unit;
    if (unit === "minute") unit = "min";
    if (unit === "message" && entry.billable_quantity !== 1) unit = "messages";
    return `${formatCredits(entry.billable_quantity)} ${unit}`;
};

const getRunHref = (entry: MpsCreditLedgerEntryResponse) => {
    if (!entry.workflow_id || !entry.workflow_run_id) {
        return null;
    }

    return `/workflow/${entry.workflow_id}/run/${entry.workflow_run_id}`;
};

/**
 * Hosted credits belong to the selected workspace. People in several
 * workspaces otherwise read a new workspace's empty balance as lost credits.
 */
function WorkspaceCreditsNote({ workspaceName, empty }: { workspaceName: string | null; empty: boolean }) {
    const name = workspaceName ?? "this workspace";
    if (empty) {
        return (
            <div className="flex gap-3 rounded-lg border border-amber-200 bg-amber-50 p-4 dark:border-amber-900/50 dark:bg-amber-950/30">
                <Info className="mt-0.5 h-4 w-4 flex-shrink-0 text-amber-600 dark:text-amber-400" />
                <div className="text-sm text-amber-900 dark:text-amber-200">
                    <p className="font-medium">{workspaceName ? `${workspaceName} has no credits` : uiText("This workspace has no credits")}</p>
                    <p className="mt-1">{uiText("Credits aren't shared between workspaces, so credits in your other workspaces can't be used here. Add credits to this workspace to run calls or agent builder in it.")}</p>
                </div>
            </div>
        );
    }
    return (
        <div className="flex gap-3 rounded-lg border p-4">
            <Info className="mt-0.5 h-4 w-4 flex-shrink-0 text-muted-foreground" />
            <div className="text-sm text-muted-foreground">
                <p className="font-medium text-foreground">{uiText("Credits are per workspace")}</p>
                <p className="mt-1">{uiText("This balance can only be used in")} {name}{uiText(". Credits aren't shared between workspaces, so add credits to each workspace you run calls in.")}</p>
            </div>
        </div>
    );
}

const getPageFromSearchParams = (
    searchParams: { get: (name: string) => string | null },
) => {
    const pageParam = searchParams.get("page");
    const page = pageParam ? Number.parseInt(pageParam, 10) : 1;
    return Number.isFinite(page) && page > 0 ? page : 1;
};

export default function BillingPage() {
    const router = useRouter();
    const searchParams = useSearchParams();
    const auth = useAuth();
    const { config, loading: configLoading } = useAppConfig();
    const { orgContext, loading: orgLoading, refreshConfig } = useOrgConfig();
    const { access, can } = useAccess();
    const workspaceName = access?.workspace?.name ?? null;
    const inSeveralWorkspaces = (access?.workspaces?.length ?? 0) > 1;
    const organizationTimezone = useOrganizationTimezone();
    const [credits, setCredits] = useState<MpsBillingCreditsResponse | null>(null);
    const [loading, setLoading] = useState(true);
    const [refreshKey, setRefreshKey] = useState(0);
    const [fetchError, setFetchError] = useState<string | null>(null);
    const [purchasing, setPurchasing] = useState(false);
    const [refreshing, setRefreshing] = useState(false);
    const [connectionPending, setConnectionPending] = useState(false);
    const currentPage = getPageFromSearchParams(searchParams);
    const activity = getBillingActivity(searchParams.get("activity"));
    const period = getBillingPeriod(searchParams.get("period"));
    const customStartDate = searchParams.get("start_date");
    const customEndDate = searchParams.get("end_date");
    const { start_date: startDate, end_date: endDate } = getBillingDateRange(
        period, organizationTimezone, customStartDate, customEndDate,
    );

    const hasAppConfig = !configLoading && config !== null;
    const isOssMode = hasAppConfig && config.deploymentMode === "oss";
    const dograh = useDograhAccount(isOssMode);
    const checkingDograh = isOssMode && (dograh.isChecking || dograh.status === "loading");
    // The status describes the Dograh key the models run on. Billing belongs to
    // the account this workspace connected, which stays valid when that key is
    // replaced or removed, so the balance is still requested and decides.
    const keyNeedsConnection = isOssMode && (dograh.status === "missing" || dograh.status === "invalid");
    const totalQuota = credits?.total_quota ?? 0;
    const remainingCredits = credits?.remaining_credits ?? 0;
    const usedCredits = credits?.total_credits_used ?? 0;
    const connectedAccount = credits?.connected_account ?? false;
    const connectedAccountName = credits?.connected_account_name ?? null;
    // Only an answer that says so means no account is connected. A request
    // that failed says nothing, and shows its error instead.
    const needsDograhConnection = keyNeedsConnection && credits !== null && !connectedAccount;
    const billingConnected = dograh.status === "connected" || (keyNeedsConnection && connectedAccount);
    // Self-hosted workspaces have prices only through the account they connected.
    const showPlans = hasAppConfig && orgContext?.organization_id != null
        && (!isOssMode || connectedAccount);
    const canPurchaseCredits = hasAppConfig && config.backendStatus === "reachable"
        && (!isOssMode || (!checkingDograh && billingConnected));
    const usagePercent = totalQuota > 0 ? Math.min(100, Math.round((usedCredits / totalQuota) * 100)) : 0;

    const ledgerEntries = useMemo(() => credits?.ledger_entries ?? [], [credits?.ledger_entries]);
    const ledgerPage = credits?.page ?? currentPage;
    const ledgerTotalCount = credits?.total_count ?? ledgerEntries.length;
    const ledgerTotalPages = credits?.total_pages ?? 0;

    useEffect(() => {
        if (auth.loading || configLoading || orgLoading || checkingDograh) {
            return;
        }

        if (!auth.isAuthenticated) {
            setCredits(null);
            setFetchError(null);
            setLoading(false);
            return;
        }

        const controller = new AbortController();
        const fetchCredits = async () => {
            setLoading(true);
            setFetchError(null);
            try {
                const response = await getBillingCreditsApiV1OrganizationsBillingCreditsGet({
                    query: {
                        page: currentPage, limit: LEDGER_PAGE_SIZE,
                        ...(!isOssMode && {
                            entry_type: activity === "all" ? undefined : activity,
                            start_date: startDate,
                            end_date: endDate,
                            timezone: organizationTimezone,
                        }),
                    },
                    signal: controller.signal,
                });

                if (response.error) {
                    throw new Error(detailFromError(response.error, uiText("Failed to fetch billing credits")));
                }

                if (!controller.signal.aborted) setCredits(response.data ?? null);
            } catch (error) {
                if (controller.signal.aborted) return;
                console.error("Failed to fetch billing credits:", error);
                const message = error instanceof Error ? error.message : uiText("Failed to fetch billing credits");
                setFetchError(message);
                toast.error(message);
            } finally {
                if (!controller.signal.aborted) setLoading(false);
            }
        };
        void fetchCredits();
        return () => controller.abort();
    }, [auth.isAuthenticated, auth.loading, configLoading, orgLoading, checkingDograh, keyNeedsConnection,
        orgContext?.organization_id, isOssMode, currentPage, activity,
        startDate, endDate, organizationTimezone, refreshKey]);

    const handleRefresh = async () => {
        setRefreshing(true);
        try {
            if (isOssMode) await dograh.refresh();
            setRefreshKey(value => value + 1);
        } finally {
            setRefreshing(false);
        }
    };

    const updateUrlParams = useCallback((updates: Record<string, string | null>, resetPage = true) => {
        const newParams = new URLSearchParams(searchParams.toString());
        if (resetPage) newParams.delete("page");
        for (const [key, value] of Object.entries(updates)) {
            if (value === null) newParams.delete(key);
            else newParams.set(key, value);
        }

        const queryString = newParams.toString();
        router.push(queryString ? `/billing?${queryString}` : "/billing", { scroll: false });
    }, [router, searchParams]);

    const handlePageChange = (page: number) => {
        const nextPage = Math.max(1, page);
        updateUrlParams({ page: nextPage > 1 ? String(nextPage) : null }, false);
    };

    const handlePurchaseCredits = async () => {
        if (!canPurchaseCredits) {
            return;
        }

        // Fire on checkout intent (the click). The purchase-URL round-trip below
        // gives the pixel beacon time to flush before the full-page redirect.
        trackMetaInitiateCheckout();
        setPurchasing(true);
        try {
            const response = await createMpsCreditPurchaseUrlApiV1OrganizationsUsageMpsCreditsPurchaseUrlPost();
            if (response.error) throw new Error(detailFromError(response.error, uiText("Unable to open checkout")));
            const checkoutUrl = response.data?.checkout_url;
            if (!checkoutUrl) {
                throw new Error(uiText("Missing checkout URL"));
            }
            window.location.href = checkoutUrl;
        } catch (error) {
            console.error("Failed to create credit purchase URL:", error);
            toast.error(error instanceof Error ? error.message : uiText("Failed to open checkout"));
            setPurchasing(false);
        }
    };

    if ((loading && !credits && !fetchError) || auth.loading || configLoading || orgLoading || checkingDograh) {
        if (isOssMode && !connectedAccount && (checkingDograh || keyNeedsConnection)) {
            return <PageLayout title={uiText("Billing")} width="narrow">
                <Skeleton className="h-64 rounded-xl" />
            </PageLayout>;
        }
        return (
            <PageLayout title={uiText("Billing")} description={PAGE_DESCRIPTION}>
                <div className="grid gap-4 md:grid-cols-2">
                    <Skeleton className="h-36 rounded-lg" />
                    <Skeleton className="h-36 rounded-lg" />
                </div>
                <Skeleton className="h-80 rounded-lg" />
            </PageLayout>
        );
    }

    // Refresh rechecks the provider and unmounts the form. Keep the code entry
    // alive until the user finishes verification or changes their email.
    const refreshDisabled = loading || refreshing || connectionPending;
    const refreshIcon = <RefreshCw className={refreshing ? "animate-spin" : ""} />;
    const refreshButton = <Button variant="outline" onClick={handleRefresh} disabled={refreshDisabled}>
        {refreshIcon}
        {uiText("Refresh")}
    </Button>;

    if (isOssMode && fetchError) {
        return <PageLayout title={uiText("Billing")} description={PAGE_DESCRIPTION} actions={refreshButton}>
            <p role="alert" className="rounded-lg border border-destructive/40 p-4 text-sm text-destructive">{fetchError}</p>
        </PageLayout>;
    }

    const connectionSetup = keyNeedsConnection && can(Perm.CREDENTIALS_MANAGE)
        ? <DograhAccountConnectFlow onPendingChange={setConnectionPending} onConnected={async () => {
            toast.success(uiText("Dograh account connected"));
            // The previous response may be empty or belong to a different account.
            setCredits(null);
            setLoading(true);
            await Promise.all([refreshConfig(), handleRefresh()]);
        }} />
        : null;
    if (needsDograhConnection) {
        const reconnect = dograh.status === "invalid";
        return <PageLayout title={uiText("Billing")} width="narrow">
            <Card role="region" aria-labelledby="billing-connection-title">
                <CardHeader className="flex-row items-start justify-between gap-3 space-y-0">
                    <div className="space-y-2">
                        <h2 id="billing-connection-title" className="text-xl font-semibold tracking-tight">
                            {reconnect ? uiText("Reconnect your Dograh account") : uiText("Connect your Dograh account")}
                        </h2>
                        <CardDescription>
                            {reconnect && uiText("Your Dograh service key is no longer valid. ")}
                            {connectionSetup
                                ? uiText("Verify your email to use Dograh models, track usage, and add credits for this workspace.")
                                : uiText("Ask a workspace admin to connect Dograh so you can view usage and credits here.")}
                        </CardDescription>
                    </div>
                    <Button variant="ghost" size="icon" aria-label={uiText("Refresh")} title={uiText("Refresh connection status")}
                        className="-mr-2 -mt-1 text-muted-foreground" onClick={handleRefresh} disabled={refreshDisabled}>
                        {refreshIcon}
                    </Button>
                </CardHeader>
                {connectionSetup && <CardContent>{connectionSetup}</CardContent>}
                {!connectionPending && <CardFooter className="flex-wrap gap-x-4 gap-y-1 border-t py-4 text-sm">
                    <p className="text-muted-foreground">{uiText("If you use your own API keys, your providers bill you directly.")}</p>
                    {connectionSetup && <Link href="/provider-connections" className="inline-flex items-center gap-1 font-medium underline-offset-4 hover:underline">
                        {uiText("Manage provider keys")} <ArrowRight aria-hidden="true" className="size-4" />
                    </Link>}
                </CardFooter>}
            </Card>
        </PageLayout>;
    }

    return (
        <PageLayout title={uiText("Billing")} description={PAGE_DESCRIPTION}
            actions={<>{refreshButton}
                {showPlans && (
                    <Button variant="outline" asChild>
                        <Link href="/billing/plans">
                            <Tag className="h-4 w-4 mr-2" />
                            {uiText("Plans & pricing")}
                        </Link>
                    </Button>
                )}
                {hasAppConfig && !isOssMode && (
                    <Button variant="outline" asChild>
                        <Link href="/billing/invoices">
                            <FileText className="h-4 w-4 mr-2" />
                            {uiText("Invoices")}
                        </Link>
                    </Button>
                )}
                {canPurchaseCredits && (
                    <Button onClick={handlePurchaseCredits} disabled={purchasing}>
                        <CreditCard className="h-4 w-4 mr-2" />
                        {purchasing ? uiText("Opening...") : uiText("Add Credits")}
                    </Button>
                )}</>}>
            {isOssMode && dograh.status === "unknown" && (
                <p role="status" className="rounded-lg border p-4 text-sm text-muted-foreground">{uiText("We couldn't verify your Dograh connection. Refresh to check again before adding credits.")}</p>
            )}
            {isOssMode && billingConnected && (
                <div className="flex gap-3 rounded-lg border border-amber-200 bg-amber-50 p-4 dark:border-amber-900/50 dark:bg-amber-950/30">
                    <Info className="mt-0.5 h-4 w-4 flex-shrink-0 text-amber-600 dark:text-amber-400" />
                    <div className="min-w-0 text-sm text-amber-900 dark:text-amber-200">
                        <p className="font-medium">{connectedAccount
                            ? `Balance of your connected Dograh account${connectedAccountName ? ` (${connectedAccountName})` : ""}`
                            : uiText("Credits for Dograh-managed models")}</p>
                        {connectedAccount && (
                            <p className="mt-1">{uiText("Calls are charged to the Dograh key in their model configuration. Usage on a key from a different account does not appear in this balance.")}</p>
                        )}
                        <p className="mt-1">{uiText("Add Credits opens Dograh checkout for the account connected to this workspace. After payment, return here and refresh your balance.")}</p>
                        {connectionSetup && <details className="mt-3">
                            <summary className="cursor-pointer font-medium">
                                {dograh.status === "invalid" ? uiText("Reconnect Dograh models") : uiText("Set up Dograh models")}
                            </summary>
                            <p className="my-3">{uiText("Billing is connected. Verify your email to use Dograh models in this workspace.")}</p>
                            {connectionSetup}
                        </details>}
                    </div>
                </div>
            )}
            {!isOssMode && inSeveralWorkspaces && (
                <WorkspaceCreditsNote
                    workspaceName={workspaceName}
                    empty={credits !== null && !fetchError && remainingCredits <= 0}
                />
            )}

            <div className="grid gap-4 md:grid-cols-2">
                <Card>
                    <CardHeader className="pb-2">
                        <CardDescription>{isOssMode ? uiText("Credits remaining") : uiText("Credit balance")}</CardDescription>
                        <CardTitle className="flex items-center gap-2 text-3xl">
                            <CircleDollarSign className="h-6 w-6 text-muted-foreground" />
                            {formatCredits(remainingCredits)}
                        </CardTitle>
                    </CardHeader>
                    <CardContent>
                        <p className="text-sm text-muted-foreground">
                            {!isOssMode && workspaceName ? `For ${workspaceName} · 1 credit = USD $0.01` : uiText("1 credit = USD $0.01")}
                        </p>
                    </CardContent>
                </Card>

                <Card>
                    <CardHeader className="pb-2">
                        <CardDescription>{isOssMode ? uiText("Credits used") : uiText("All-time credits used")}</CardDescription>
                        <CardTitle className="text-3xl">{formatCredits(usedCredits)}</CardTitle>
                    </CardHeader>
                    <CardContent>
                        <p className="text-sm text-muted-foreground">
                            {!isOssMode ? uiText("Total ledger debits") : connectedAccount
                                ? uiText("Usage on your connected Dograh account") : uiText("Usage for your configured Dograh Service Key")}
                        </p>
                    </CardContent>
                </Card>
            </div>

            {!isOssMode ? (
                <Card>
                    <CardHeader>
                        <CardTitle>{uiText("Credit Ledger")}</CardTitle>
                        {!loading && !fetchError && credits?.filtered_debits_credits != null && (
                            <p className="text-sm text-muted-foreground">
                                {formatCredits(credits.filtered_debits_credits)} {uiText("credits used across matching entries")}
                            </p>
                        )}
                        <CardDescription>{uiText("Filter credits and usage by date, or view all activity.")}</CardDescription>
                    </CardHeader>
                    <CardContent>
                        <BillingLedgerFilters
                            key={`${period}:${customStartDate}:${customEndDate}`}
                            activity={activity} period={period}
                            startDate={customStartDate} endDate={customEndDate}
                            timezone={organizationTimezone} onChange={updateUrlParams}
                        />
                        {loading ? (
                            <Skeleton className="h-64 w-full" />
                        ) : fetchError ? (
                            <p role="alert" className="py-8 text-center text-destructive">{fetchError}</p>
                        ) : ledgerEntries.length > 0 ? (
                            <div className="bg-card border rounded-lg overflow-x-auto shadow-sm">
                                <Table>
                                    <TableHeader>
                                        <TableRow className="bg-muted/50">
                                            <TableHead>{uiText("Date")}</TableHead>
                                            <TableHead>{uiText("Activity")}</TableHead>
                                            <TableHead>{uiText("Origin")}</TableHead>
                                            <TableHead>{uiText("Run")}</TableHead>
                                            <TableHead className="text-right">{uiText("Credits added / used")}</TableHead>
                                            <TableHead className="text-right">{uiText("Balance")}</TableHead>
                                        </TableRow>
                                    </TableHeader>
                                    <TableBody>
                                        {ledgerEntries.map((entry) => {
                                            const delta = entry.credits_delta ?? 0;
                                            const runHref = getRunHref(entry);
                                            const billableQuantity = formatBillableQuantity(entry);
                                            return (
                                                <TableRow key={entry.id}>
                                                    <TableCell>
                                                        {formatDateTime(entry.created_at, organizationTimezone)}
                                                    </TableCell>
                                                    <TableCell>
                                                        <div className="flex flex-col gap-1">
                                                            <span className="font-medium">{getLedgerEntryLabel(entry)}</span>
                                                            {billableQuantity && (
                                                                <span className="text-xs text-muted-foreground">{billableQuantity}</span>
                                                            )}
                                                        </div>
                                                    </TableCell>
                                                    <TableCell>
                                                        {entry.origin ? (
                                                            <Badge variant="secondary">{formatTitleCase(entry.origin)}</Badge>
                                                        ) : (
                                                            "-"
                                                        )}
                                                    </TableCell>
                                                    <TableCell>
                                                        {entry.workflow_run_id ? (
                                                            runHref ? (
                                                                <Link className="font-medium text-primary hover:underline" href={runHref}>
                                                                    #{entry.workflow_run_id}
                                                                </Link>
                                                            ) : (
                                                                <span>#{entry.workflow_run_id}</span>
                                                            )
                                                        ) : (
                                                            "-"
                                                        )}
                                                    </TableCell>
                                                    <TableCell className={`text-right font-medium ${delta >= 0 ? "text-green-600" : "text-destructive"}`}>
                                                        {delta >= 0 ? "+" : ""}
                                                        {formatCredits(delta)}
                                                    </TableCell>
                                                    <TableCell className="text-right">{formatCredits(entry.balance_after)}</TableCell>
                                                </TableRow>
                                            );
                                        })}
                                    </TableBody>
                                </Table>
                            </div>
                        ) : (
                            <div className="rounded-lg border border-dashed p-8 text-center text-muted-foreground">
                                {uiText("No entries match these filters.")}
                            </div>
                        )}
                        {!loading && !fetchError && ledgerTotalPages > 1 && (
                            <div className="flex items-center justify-between mt-6">
                                <p className="text-sm text-muted-foreground">
                                    {uiText("Page")} {ledgerPage} {uiText("of")} {ledgerTotalPages} ({ledgerTotalCount} {uiText("matching entries)")}
                                </p>
                                <div className="flex gap-2">
                                    <Button
                                        variant="outline"
                                        size="sm"
                                        onClick={() => handlePageChange(ledgerPage - 1)}
                                        disabled={ledgerPage <= 1 || loading}
                                    >
                                        <ChevronLeft className="h-4 w-4" />
                                        {uiText("Previous")}
                                    </Button>
                                    <Button
                                        variant="outline"
                                        size="sm"
                                        onClick={() => handlePageChange(ledgerPage + 1)}
                                        disabled={ledgerPage >= ledgerTotalPages || loading}
                                    >
                                        {uiText("Next")}
                                        <ChevronRight className="h-4 w-4" />
                                    </Button>
                                </div>
                            </div>
                        )}
                    </CardContent>
                </Card>
            ) : (
                <Card>
                    <CardHeader>
                        <CardTitle>{uiText("Credit Usage")}</CardTitle>
                    </CardHeader>
                    <CardContent className="space-y-4">
                        <Progress value={usagePercent} />
                        <div className="flex justify-between text-sm text-muted-foreground">
                            <span>{usagePercent}{uiText("% used")}</span>
                            <span>{formatCredits(remainingCredits)} {uiText("of")} {formatCredits(totalQuota)} {uiText("remaining")}</span>
                        </div>
                    </CardContent>
                </Card>
            )}
        </PageLayout>
    );
}
