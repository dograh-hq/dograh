"use client";

import { useEffect, useState } from "react";

import { compareVersions, isVersion, type ReleaseEdition } from "@/lib/releaseVersion";

interface Options {
    enabled: boolean;
    apiVersion?: string;
    edition?: ReleaseEdition;
}

const CACHE_TTL_MS = 6 * 60 * 60 * 1000;
const RETRY_MS = 15 * 60 * 1000;
type CachedRelease = { tag: string; fetchedAt: number };

function readCache(key: string): CachedRelease | null {
    try {
        const cached = JSON.parse(localStorage.getItem(key) ?? "null");
        const age = Date.now() - cached?.fetchedAt;
        if (isVersion(cached?.tag) && age >= 0 && age < CACHE_TTL_MS) return cached;
    } catch {
        // Storage may be disabled or malformed.
    }
    return null;
}

export function useLatestReleaseVersion(
    currentVersion: string | undefined,
    { enabled, apiVersion, edition }: Options,
) {
    const [release, setRelease] = useState<{ edition: ReleaseEdition; tag: string }>();
    const ui = currentVersion?.replace(/^v/, "");
    const api = apiVersion?.replace(/^v/, "");
    const check = enabled && isVersion(ui) && isVersion(api);

    useEffect(() => {
        if (!check || !edition) return;
        const key = `dograh-latest-release-v2-${edition}`;
        const controller = new AbortController();
        let timer: ReturnType<typeof setTimeout>;
        let inFlight = false;
        const refresh = async () => {
            if (inFlight) return;
            clearTimeout(timer);
            let cached = readCache(key);
            if (!cached) {
                inFlight = true;
                try {
                    const response = await fetch("/api/config/latest-version", { signal: controller.signal });
                    const data = response.ok ? await response.json() : null;
                    const tag = edition === "enterprise" ? data?.enterprise : data?.latest;
                    if (isVersion(tag) && !controller.signal.aborted) {
                        cached = { tag, fetchedAt: Date.now() };
                        localStorage.setItem(key, JSON.stringify(cached));
                    }
                } catch {
                    // Offline, interrupted, or storage is unavailable.
                } finally {
                    inFlight = false;
                }
            }
            if (controller.signal.aborted) return;
            setRelease(cached ? { edition, tag: cached.tag } : undefined);
            timer = setTimeout(refresh, cached ? cached.fetchedAt + CACHE_TTL_MS - Date.now() : RETRY_MS);
        };
        void refresh();
        window.addEventListener("focus", refresh);
        return () => {
            clearTimeout(timer);
            controller.abort();
            window.removeEventListener("focus", refresh);
        };
    }, [check, edition]);

    const latest = check && release && release.edition === edition ? release.tag : null;
    if (!latest || !ui || !api) return { latest: null, isLatest: false, isBehind: false };
    const components = [compareVersions(ui, latest), compareVersions(api, latest)];
    return {
        latest,
        isLatest: components.every(diff => diff === 0),
        // Never recommend a downgrade if one component is ahead of the feed.
        isBehind: components.every(diff => diff <= 0) && components.some(diff => diff < 0),
    };
}
