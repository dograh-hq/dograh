import type { ProductUpdateCatalog } from "@/client/types.gen";

import { publicSnapshot, unavailable } from "../responses";

// Match the subscriber's limit. A compressed or chunked response can be
// larger than Content-Length indicates, so count decoded bytes as they arrive.
const MAX_CATALOG_BYTES = 3_000_000;

async function readCatalog(response: Response): Promise<ProductUpdateCatalog> {
    if (!response.body) throw new Error("Missing catalog");
    if (Number(response.headers.get("content-length")) > MAX_CATALOG_BYTES) {
        await response.body.cancel();
        throw new Error("Catalog too large");
    }
    const reader = response.body.getReader();
    const decoder = new TextDecoder("utf-8", { fatal: true });
    let bytes = 0;
    let json = "";
    try {
        while (true) {
            const { done, value } = await reader.read();
            if (done) break;
            bytes += value.byteLength;
            if (bytes > MAX_CATALOG_BYTES) throw new Error("Catalog too large");
            json += decoder.decode(value, { stream: true });
        }
        return JSON.parse(json + decoder.decode());
    } finally {
        await reader.cancel();
    }
}

// This is a public cache. Only forward the publisher's explicit content fields.
// Never use a request's region, cookies, authentication or query parameters.
function projectCatalog(catalog: ProductUpdateCatalog): ProductUpdateCatalog {
    const { schema_version, items, withdrawn_ids } = catalog;
    if (schema_version !== 1 || !Array.isArray(items) || !Array.isArray(withdrawn_ids)
        || !withdrawn_ids.every(Number.isSafeInteger)) {
        throw new Error("Invalid product update catalog");
    }
    return {
        schema_version, withdrawn_ids,
        items: items.map(({
            id, revision, published_at, title, body, category, docs_url,
            youtube_id, audience, min_version, required_feature, notify,
        }) => ({
            id, revision, published_at, title, body, category, docs_url,
            youtube_id, audience, min_version, required_feature, notify,
        })),
    };
}

export async function GET() {
    const origin = process.env.DOGRAH_UPDATES_ORIGIN;
    if (!origin) return unavailable(404);
    try {
        const response = await fetch(new URL("/api/v1/updates/catalog", origin), {
            cache: "no-store", redirect: "error", signal: AbortSignal.timeout(5000),
        });
        if (!response.ok) return unavailable();
        return publicSnapshot(projectCatalog(await readCatalog(response)));
    } catch {
        return unavailable();
    }
}
