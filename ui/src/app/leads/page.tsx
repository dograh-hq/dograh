"use client";

import { Suspense } from "react";

import { PageLayout } from "@/components/layout/PageLayout";
import { Skeleton } from "@/components/ui/skeleton";
import { Leads } from "@/ee";

export default function LeadsPage() {
    return (
        <PageLayout title="Leads" description="Manage leads from calls, campaigns, API requests, and imports.">
            <Suspense fallback={<Skeleton className="h-24" aria-label="Loading leads" role="status" />}>
                <Leads />
            </Suspense>
        </PageLayout>
    );
}
