"use client";

import { useParams } from "next/navigation";
import { Suspense } from "react";

import { Skeleton } from "@/components/ui/skeleton";
import { Leads } from "@/ee";

export default function ContactPage() {
    const { contactId } = useParams<{ contactId: string }>();
    return (
        <Suspense fallback={<Skeleton className="h-24" aria-label="Loading contact" role="status" />}>
            <Leads contactId={contactId} />
        </Suspense>
    );
}
