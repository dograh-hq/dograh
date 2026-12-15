"use client";

import { Plus } from 'lucide-react';
import { useRouter, useSearchParams } from 'next/navigation';
import { Suspense, useEffect, useState } from 'react';

import { getCampaignsApiV1CampaignGet } from '@/client/sdk.gen';
import type { CampaignsResponse } from '@/client/types.gen';
import { PageLayout, PageSection } from '@/components/layout/PageLayout';
import { SortableTableHead, TablePagination } from '@/components/TableControls';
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
import { formatDate } from '@/lib/dateTime';

type SortField = 'id' | 'name' | 'state' | 'created_at';

export default function CampaignsPage() {
    return <Suspense><CampaignList /></Suspense>;
}

function CampaignList() {
    const { user, redirectToLogin, loading } = useAuth();
    const organizationTimezone = useOrganizationTimezone();
    const router = useRouter();

    const [campaignsData, setCampaignsData] = useState<CampaignsResponse | null>(null);
    const [isLoading, setIsLoading] = useState(true);
    const [error, setError] = useState<string | null>(null);
    const params = useSearchParams();
    const requestedPage = Number(params.get('page'));
    const page = Number.isInteger(requestedPage) && requestedPage > 0 && requestedPage <= 2147483647 ? requestedPage : 1;
    const field = params.get('sort_by');
    const sortBy: SortField = field === 'id' || field === 'name' || field === 'state' ? field : 'created_at';
    const sortOrder = params.get('sort_order') === 'asc' ? 'asc' : 'desc';

    const changePage = (nextPage: number, sort?: SortField) => {
        const query = new URLSearchParams(params);
        query.set('page', String(nextPage));
        if (sort) {
            query.set('sort_by', sort);
            query.set('sort_order', sort === sortBy
                ? (sortOrder === 'asc' ? 'desc' : 'asc')
                : (sort === 'name' || sort === 'state' ? 'asc' : 'desc'));
        }
        router.replace(`/campaigns?${query}`, { scroll: false });
    };

    const sortableHeader = (field: SortField, label: string) => (
        <SortableTableHead order={sortBy === field ? sortOrder : undefined} onSort={() => changePage(1, field)}>
            {label}
        </SortableTableHead>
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
                    query: { page, limit: 50, sort_by: sortBy, sort_order: sortOrder },
                    signal,
                });
                if (signal.aborted) return;
                if (response.error || !response.data) {
                    setError(detailFromError(response.error, 'Failed to fetch campaigns'));
                    return;
                }
                setCampaignsData(response.data);
            } catch {
                if (!signal.aborted) setError('Failed to fetch campaigns');
            } finally {
                if (!signal.aborted) setIsLoading(false);
            }
        };

        void fetchCampaigns();
        return () => controller.abort();
    }, [loading, user, page, sortBy, sortOrder]);

    const handleRowClick = (campaignId: number) => {
        router.push(`/campaigns/${campaignId}`);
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
        <PageLayout title="Campaigns" description="Manage your bulk workflow execution campaigns">
            <PageSection title="All Campaigns" description="View and manage your campaigns"
                actions={<Button onClick={handleCreateCampaign}><Plus className="h-4 w-4" />Create Campaign</Button>}>

                {isLoading ? (
                    <div className="animate-pulse space-y-3">
                        {[...Array(5)].map((_, i) => (
                            <div key={i} className="h-12 bg-muted rounded"></div>
                        ))}
                    </div>
                ) : error ? (
                    <p role="alert" className="py-8 text-center text-destructive">{error}</p>
                ) : campaignsData && campaignsData.campaigns.length > 0 ? (
                    <>
                        <Table>
                            <TableHeader>
                                <TableRow>
                                    {sortableHeader('id', 'ID')}
                                    {sortableHeader('name', 'Name')}
                                    <TableHead>Workflow</TableHead>
                                    {sortableHeader('state', 'State')}
                                    <TableHead>Progress</TableHead>
                                    {sortableHeader('created_at', 'Created')}
                                    <TableHead className="text-right">Action</TableHead>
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
                                                View
                                            </Button>
                                        </TableCell>
                                    </TableRow>
                                ))}
                            </TableBody>
                        </Table>
                        <TablePagination currentPage={page} totalPages={campaignsData.total_pages} onPageChange={changePage} />
                    </>
                ) : page > 1 ? (
                    <Button variant="outline" onClick={() => changePage(1)}>Back to first page</Button>
                ) : (
                    <div className="text-center py-8">
                        <p className="mb-4">No campaigns found</p>
                        <Button onClick={handleCreateCampaign} variant="outline">
                            <Plus className="h-4 w-4 mr-2" />
                            Create your first campaign
                        </Button>
                    </div>
                )}
            </PageSection>
        </PageLayout>
    );
}
