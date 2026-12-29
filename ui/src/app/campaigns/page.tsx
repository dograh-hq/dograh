"use client";

import { Plus } from 'lucide-react';
import { useRouter } from 'next/navigation';
import { Suspense, useEffect, useState } from 'react';

import { getCampaignsApiV1CampaignGet } from '@/client/sdk.gen';
import type { CampaignsResponse } from '@/client/types.gen';
import { PageLayout, PageSection } from '@/components/layout/PageLayout';
import { TABLE_PAGE_SIZE, TablePagination, useTableControls } from '@/components/TableControls';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
    Table,
    TableBody,
    TableCell,
    TableHead,
    TableHeader,
    TableRow,
} from '@/components/ui/table';
import { useOrganizationTimezone } from '@/hooks/useOrganizationTimezone';
import { detailFromError } from '@/lib/apiError';
import { useAuth } from '@/lib/auth';
import { campaignPath } from '@/lib/campaignNavigation';
import { formatDate } from '@/lib/dateTime';
import { uiText } from "@/lib/uiText";

function CampaignsLoading() {
    return (
        <div className="animate-pulse space-y-3">
            {[...Array(5)].map((_, i) => (
                <div key={i} className="h-12 bg-muted rounded"></div>
            ))}
        </div>
    );
}

export default function CampaignsPage() {
    return <Suspense fallback={<CampaignsLoading />}><CampaignList /></Suspense>;
}

function CampaignList() {
    const { user, redirectToLogin, loading } = useAuth();
    const organizationTimezone = useOrganizationTimezone();
    const router = useRouter();

    const [campaignsData, setCampaignsData] = useState<CampaignsResponse | null>(null);
    const [isLoading, setIsLoading] = useState(true);
    const [retry, setRetry] = useState(0);
    const [error, setError] = useState<string | null>(null);
    const { page, sortBy, sortOrder, changePage, sortableHeader } = useTableControls(
        '/campaigns', ['created_at', 'id', 'name', 'state'] as const,
    );

    // Redirect if not authenticated
    useEffect(() => {
        if (!loading && !user) {
            redirectToLogin();
        }
    }, [loading, user, redirectToLogin]);

    useEffect(() => {
        if (loading || !user) return;
        const controller = new AbortController();
        const { signal } = controller;

        const fetchCampaigns = async () => {
            setIsLoading(true);
            setError(null);
            try {
                const response = await getCampaignsApiV1CampaignGet({
                    query: { page, limit: TABLE_PAGE_SIZE, sort_by: sortBy, sort_order: sortOrder },
                    signal,
                });
                if (signal.aborted) return;
                if (response.error || !response.data) {
                    setError(detailFromError(response.error, uiText("Failed to fetch campaigns")));
                    return;
                }
                setCampaignsData(response.data);
            } catch {
                if (!signal.aborted) setError(uiText("Failed to fetch campaigns"));
            } finally {
                if (!signal.aborted) setIsLoading(false);
            }
        };

        void fetchCampaigns();
        return () => controller.abort();
    }, [loading, user, page, sortBy, sortOrder, retry]);

    const handleRowClick = (campaignId: number) => {
        const list = new URLSearchParams({ page: String(page), sort_by: sortBy, sort_order: sortOrder });
        router.push(campaignPath(campaignId, list.toString()));
    };

    const handleCreateCampaign = () => {
        router.push('/campaigns/new');
    };

    const getStateBadgeVariant = (state: string) => {
        switch (state) {
            case 'created':
                return 'secondary';
            case 'running':
                return 'default';
            case 'paused':
                return 'outline';
            case 'completed':
                return 'secondary';
            case 'failed':
                return 'destructive';
            default:
                return 'secondary';
        }
    };

    return (
        <PageLayout title={uiText("Campaigns")} description={uiText("Manage your bulk workflow execution campaigns")}>
            <PageSection title={uiText("All Campaigns")} description={uiText("View and manage your campaigns")}
                actions={<Button onClick={handleCreateCampaign}><Plus className="h-4 w-4" />{uiText("Create Campaign")}</Button>}>

                {isLoading ? (
                    <CampaignsLoading />
                ) : error ? (
                    <div className="space-y-3 py-8 text-center">
                        <p role="alert" className="text-destructive">{error}</p>
                        <Button variant="outline" onClick={() => setRetry(value => value + 1)}>{uiText("Retry")}</Button>
                    </div>
                ) : campaignsData && campaignsData.campaigns.length > 0 ? (
                    <>
                        <Table>
                            <TableHeader>
                                <TableRow>
                                    {sortableHeader('id', 'ID')}
                                    {sortableHeader('name', 'Name')}
                                    <TableHead>{uiText("Workflow")}</TableHead>
                                    {sortableHeader('state', 'State')}
                                    <TableHead>{uiText("Progress")}</TableHead>
                                    {sortableHeader('created_at', 'Created')}
                                    <TableHead className="text-right">{uiText("Action")}</TableHead>
                                </TableRow>
                            </TableHeader>
                            <TableBody>
                                {campaignsData.campaigns.map((campaign) => (
                                    <TableRow
                                        key={campaign.id}
                                        className="cursor-pointer hover:bg-muted/50"
                                        onClick={() => handleRowClick(campaign.id)}
                                    >
                                        <TableCell>{campaign.id}</TableCell>
                                        <TableCell className="font-medium">{campaign.name}</TableCell>
                                        <TableCell>{campaign.workflow_name}{(campaign.traffic_split?.variants.length ?? 1) > 1 && <span className="text-muted-foreground"> +{(campaign.traffic_split?.variants.length ?? 1) - 1}</span>}</TableCell>
                                        <TableCell>
                                            <Badge variant={getStateBadgeVariant(campaign.state)}>
                                                {campaign.state}
                                            </Badge>
                                        </TableCell>
                                        <TableCell>
                                            {campaign.executed_count} / {campaign.total_queued_count}
                                        </TableCell>
                                        <TableCell>
                                            {formatDate(campaign.created_at, organizationTimezone)}
                                        </TableCell>
                                        <TableCell className="text-right">
                                            <Button
                                                variant="outline"
                                                size="sm"
                                                onClick={(e) => {
                                                    e.stopPropagation();
                                                    handleRowClick(campaign.id);
                                                }}
                                            >
                                                {uiText("View")}
                                            </Button>
                                        </TableCell>
                                    </TableRow>
                                ))}
                            </TableBody>
                        </Table>
                        <TablePagination currentPage={page} totalPages={campaignsData.total_pages} onPageChange={changePage} />
                    </>
                ) : page > 1 ? (
                    <Button variant="outline" onClick={() => changePage(1)}>{uiText("Back to first page")}</Button>
                ) : (
                    <div className="text-center py-8">
                        <p className="mb-4">{uiText("No campaigns found")}</p>
                        <Button onClick={handleCreateCampaign} variant="outline">
                            <Plus className="h-4 w-4 mr-2" />
                            {uiText("Create your first campaign")}
                        </Button>
                    </div>
                )}
            </PageSection>
        </PageLayout>
    );
}
