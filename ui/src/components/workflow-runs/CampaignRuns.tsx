"use client";

import { useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useState } from "react";

import { getCampaignRunsApiV1CampaignCampaignIdRunsGet } from "@/client/sdk.gen";
import { WorkflowRunResponseSchema } from "@/client/types.gen";
import { WorkflowRunsTable } from "@/components/workflow-runs";
import { useDispositionCodes } from "@/hooks/useDispositionCodes";
import { useAuth } from "@/lib/auth";
import { withDispositionCodeOptions } from "@/lib/filterAttributes";
import { decodeFiltersFromURL, encodeFiltersToURL } from "@/lib/filters";
import { uiText } from "@/lib/uiText";
import { ActiveFilter, availableAttributes } from "@/types/filters";

interface CampaignRunsProps {
    campaignId: number;
    workflowId: number;
    searchParams?: URLSearchParams;
}

export function CampaignRuns({ campaignId, workflowId, searchParams }: CampaignRunsProps) {
    const router = useRouter();
    const { isAuthenticated, loading: authLoading } = useAuth();
    const { codes: dispositionCodes } = useDispositionCodes();
    const campaignFilterAttributes = useMemo(
        () => withDispositionCodeOptions(
            availableAttributes.filter(attribute => (
                ['dateRange', 'dispositionCode', 'duration', 'status', 'tokenUsage'].includes(attribute.id)
            )),
            dispositionCodes
        ),
        [dispositionCodes]
    );
    const [runs, setRuns] = useState<WorkflowRunResponseSchema[]>([]);
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState<string | null>(null);
    const [currentPage, setCurrentPage] = useState(() => {
        const pageParam = searchParams?.get('page');
        return pageParam ? parseInt(pageParam, 10) : 1;
    });
    const [totalPages, setTotalPages] = useState(1);
    const [totalCount, setTotalCount] = useState(0);
    const [isExecutingFilters, setIsExecutingFilters] = useState(false);
    const [reloadVersion, setReloadVersion] = useState(0);

    // Sort state (initialized from URL)
    const [sortBy, setSortBy] = useState<string | null>(() => {
        return searchParams?.get('sort_by') || null;
    });
    const [sortOrder, setSortOrder] = useState<'asc' | 'desc'>(() => {
        const order = searchParams?.get('sort_order');
        return order === 'asc' ? 'asc' : 'desc';
    });

    // Initialize filters from URL
    const [activeFilters, setActiveFilters] = useState<ActiveFilter[]>(() => {
        return searchParams ? decodeFiltersFromURL(searchParams, availableAttributes) : [];
    });

    // Applied filters are the ones actually used for fetching (only updated on Apply click)
    const [appliedFilters, setAppliedFilters] = useState<ActiveFilter[]>(() => {
        return searchParams ? decodeFiltersFromURL(searchParams, availableAttributes) : [];
    });

    useEffect(() => {
        if (authLoading || !isAuthenticated) return;
        const controller = new AbortController();

        async function fetchCampaignRuns() {
            setLoading(true);
            try {
                const filterParam = appliedFilters.length > 0
                    ? JSON.stringify(appliedFilters.map(filter => ({
                        attribute: filter.attribute.id,
                        type: filter.attribute.type,
                        value: filter.value,
                    })))
                    : undefined;
                const response = await getCampaignRunsApiV1CampaignCampaignIdRunsGet({
                    path: { campaign_id: campaignId },
                    query: {
                        page: currentPage,
                        limit: 50,
                        ...(filterParam && { filters: filterParam }),
                        ...(sortBy && { sort_by: sortBy }),
                        sort_order: sortOrder,
                    },
                    signal: controller.signal,
                });

                if (controller.signal.aborted) return;
                if (response.error) {
                    throw new Error(uiText("Failed to fetch campaign runs"));
                }

                if (response.data) {
                    // The API returns runs as array of dicts, convert to WorkflowRunResponseSchema
                    setRuns((response.data.runs || []) as unknown as WorkflowRunResponseSchema[]);
                    setTotalPages(response.data.total_pages || 1);
                    setTotalCount(response.data.total_count || 0);
                }
                setError(null);
            } catch (err) {
                if (controller.signal.aborted) return;
                console.error("Error fetching campaign runs:", err);
                setError(uiText("Failed to load campaign runs"));
            } finally {
                if (!controller.signal.aborted) {
                    setLoading(false);
                    setIsExecutingFilters(false);
                }
            }
        }

        void fetchCampaignRuns();
        return () => controller.abort();
    }, [appliedFilters, authLoading, campaignId, currentPage, isAuthenticated, reloadVersion, sortBy, sortOrder]);

    const listQuery = searchParams?.get('list');
    const updatePageInUrl = useCallback((page: number, filters?: ActiveFilter[], sortByParam?: string | null, sortOrderParam?: 'asc' | 'desc') => {
        const params = new URLSearchParams();
        if (listQuery) params.set('list', listQuery);
        params.set('page', page.toString());

        // Add filters to URL if present
        if (filters && filters.length > 0) {
            const filterString = encodeFiltersToURL(filters);
            if (filterString) {
                const filterParams = new URLSearchParams(filterString);
                filterParams.forEach((value, key) => params.set(key, value));
            }
        }

        // Add sort to URL if present
        if (sortByParam) {
            params.set('sort_by', sortByParam);
            params.set('sort_order', sortOrderParam || 'desc');
        }

        router.push(`/campaigns/${campaignId}?${params.toString()}`, { scroll: false });
    }, [router, campaignId, listQuery]);

    const handleApplyFilters = useCallback(() => {
        setIsExecutingFilters(true);
        setCurrentPage(1);
        setAppliedFilters([...activeFilters]);
        updatePageInUrl(1, activeFilters, sortBy, sortOrder);
    }, [activeFilters, updatePageInUrl, sortBy, sortOrder]);

    const handleFiltersChange = useCallback((filters: ActiveFilter[]) => {
        setActiveFilters(filters);
    }, []);

    const handleClearFilters = useCallback(() => {
        setIsExecutingFilters(true);
        setCurrentPage(1);
        setActiveFilters([]);
        setAppliedFilters([]);
        updatePageInUrl(1, [], sortBy, sortOrder);
    }, [updatePageInUrl, sortBy, sortOrder]);

    const handlePageChange = useCallback((page: number) => {
        setCurrentPage(page);
        updatePageInUrl(page, appliedFilters, sortBy, sortOrder);
    }, [updatePageInUrl, appliedFilters, sortBy, sortOrder]);

    const handleSort = useCallback((field: string) => {
        // Reset to first page when sort changes
        setCurrentPage(1);

        const newSortBy = field;
        let newSortOrder: 'asc' | 'desc' = 'desc';
        if (sortBy === field) {
            newSortOrder = sortOrder === 'asc' ? 'desc' : 'asc';
        }

        setSortBy(newSortBy);
        setSortOrder(newSortOrder);
        updatePageInUrl(1, appliedFilters, newSortBy, newSortOrder);
    }, [sortBy, sortOrder, updatePageInUrl, appliedFilters]);

    const handleReload = useCallback(() => {
        setReloadVersion(version => version + 1);
    }, []);

    return (
        <WorkflowRunsTable
            runs={runs}
            loading={loading}
            error={error}
            currentPage={currentPage}
            totalPages={totalPages}
            totalCount={totalCount}
            onPageChange={handlePageChange}
            availableAttributes={campaignFilterAttributes}
            activeFilters={activeFilters}
            onFiltersChange={handleFiltersChange}
            onApplyFilters={handleApplyFilters}
            onClearFilters={handleClearFilters}
            isExecutingFilters={isExecutingFilters}
            hasAppliedFilters={appliedFilters.length > 0}
            sortBy={sortBy}
            sortOrder={sortOrder}
            onSort={handleSort}
            workflowId={workflowId}
            showAgentVersion
            onReload={handleReload}
            title={uiText("Campaign Workflow Runs")}
            emptyMessage={uiText("No workflow runs found for this campaign")}
        />
    );
}
