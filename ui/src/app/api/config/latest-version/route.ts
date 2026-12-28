import { NextResponse } from "next/server";

import { registryReleases } from "@/app/api/updates/v1/releases/registry";
import { compareVersions, isVersion, type Releases } from "@/lib/releaseVersion";

async function getReleases(): Promise<Releases> {
    try {
        const response = await fetch("https://app.dograh.com/api/updates/v1/releases", {
            signal: AbortSignal.timeout(6000), redirect: "error",
            next: { revalidate: 300 },
        });
        if (response.ok) {
            const data = await response.json();
            if (data.schema_version === 1 && isVersion(data.community)
                && (data.enterprise === null || (isVersion(data.enterprise)
                    && compareVersions(data.enterprise, data.community) <= 0))) return data;
        }
    } catch {
        // A self-hosted deployment may only allow connections to the registry.
    }
    return registryReleases(process.env.DOGRAH_ENTERPRISE_RELEASE);
}

export async function GET() {
    const mode = process.env.DOGRAH_UPDATES_MODE ?? "online";
    if (mode === "online") {
        try {
            const { community, enterprise } = await getReleases();
            // Preserve the legacy "latest" field for existing Community clients.
            return NextResponse.json({ latest: community, enterprise }, {
                headers: { "Cache-Control": "public, max-age=300" },
            });
        } catch {
            // A registry outage must not appear as "Latest" in the sidebar.
        }
    }
    return NextResponse.json({ latest: null, enterprise: null }, {
        headers: { "Cache-Control": "no-store" },
    });
}
