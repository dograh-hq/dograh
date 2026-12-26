import { notFound } from "next/navigation";

import { LiveCalls } from "@/ee";

export default async function LiveCallPage({ params }: { params: Promise<{ runId: string }> }) {
    const { runId } = await params;
    if (!/^[1-9]\d*$/.test(runId) || !Number.isSafeInteger(Number(runId))) notFound();

    return <LiveCalls runId={Number(runId)} />;
}
