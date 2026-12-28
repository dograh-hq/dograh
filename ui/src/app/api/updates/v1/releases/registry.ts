import { compareVersions, isVersion, type Releases } from "@/lib/releaseVersion";

const GHCR = "https://ghcr.io";

async function stableTags(image: string, signal: AbortSignal) {
    const init = { signal, cache: "no-store", redirect: "error" } as const;
    const auth = await fetch(`${GHCR}/token?scope=repository:${image}:pull&service=ghcr.io`, init);
    if (!auth.ok) throw new Error("Registry authentication failed");
    const { token } = await auth.json();
    if (!token || typeof token !== "string") throw new Error("Missing registry token");

    const path = `/v2/${image}/tags/list`;
    let url = new URL(path, GHCR);
    const visited = new Set<string>();
    const stable = new Set<string>();
    while (true) {
        // Only follow pagination on the same repository, never forward a bearer
        // token to a URL supplied by a redirect or an unrelated Link header.
        if (url.origin !== GHCR || url.pathname !== path || url.username || url.password
            || visited.has(url.href) || visited.size >= 30) {
            throw new Error("Invalid registry pagination");
        }
        visited.add(url.href);
        const page = await fetch(url, { ...init, headers: { Authorization: `Bearer ${token}` } });
        if (!page.ok) throw new Error("Registry tag lookup failed");
        const { tags } = await page.json();
        if (!Array.isArray(tags)) throw new Error("Invalid registry response");
        for (const tag of tags) if (isVersion(tag)) stable.add(tag);
        const link = page.headers.get("link");
        if (!link) return stable;
        const next = link.match(/<([^>]+)>\s*;\s*rel="?next"?(?:,|$)/i);
        if (!next) throw new Error("Invalid registry link");
        url = new URL(next[1], url);
    }
}

export async function registryReleases(confirmedEnterprise?: string): Promise<Releases> {
    const signal = AbortSignal.timeout(12000);
    const [ui, api] = await Promise.all([
        stableTags("dograh-hq/dograh-ui", signal),
        stableTags("dograh-hq/dograh-api", signal),
    ]);
    // The lower of two maximum versions may itself be absent in one registry.
    const common = [...ui].filter(tag => api.has(tag)).sort(compareVersions);
    const community = common.at(-1);
    if (!community) throw new Error("No complete release found");
    // The private release process finishes separately from the public build.
    const enterprise = confirmedEnterprise && common.includes(confirmedEnterprise)
        ? confirmedEnterprise : null;
    return { schema_version: 1, community, enterprise };
}
