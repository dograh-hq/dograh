// @vitest-environment node
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { GET as localVersions } from "@/app/api/config/latest-version/route";

import { GET as feed } from "./feed/route";
import { GET as releases } from "./releases/route";

const request = vi.fn();

beforeEach(() => {
    vi.stubGlobal("fetch", request);
    vi.stubEnv("DOGRAH_UPDATES_ORIGIN", "https://primary.example.test");
    vi.stubEnv("DOGRAH_ENTERPRISE_RELEASE", "");
    vi.stubEnv("DOGRAH_UPDATES_MODE", "online");
});

afterEach(() => {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
    vi.resetAllMocks();
});

describe("Public announcement feed", () => {
    it("uses only the configured publisher and strips private fields before caching", async () => {
        const item = {
            title: "New", id: 13, revision: 2, body: "Public", published_at: "2026-12-01T00:00:00Z",
            category: "Improvement", audience: "all", notify: true, required_feature: null,
        };
        request.mockResolvedValue(Response.json({
            schema_version: 1, withdrawn_ids: [12], items: [{ ...item, is_new: true, user_id: 8 }],
            updates_seen_through: 2,
        }, { headers: { "Set-Cookie": "private=1" } }));
        const response = await feed();
        expect(String(request.mock.calls[0][0])).toBe("https://primary.example.test/api/v1/updates/catalog");
        expect(request.mock.calls[0][1].headers).toBeUndefined();
        expect(request.mock.calls[0][1].redirect).toBe("error");
        expect(response.headers.has("set-cookie")).toBe(false);
        expect(response.headers.get("vercel-cdn-cache-control")).toContain("s-maxage=300");
        expect(await response.json()).toEqual({ schema_version: 1, withdrawn_ids: [12], items: [item] });
    });

    it("stays closed on replicas and never caches an upstream error", async () => {
        request.mockResolvedValueOnce(Response.json({ error: "private" }, { status: 401 }))
            .mockResolvedValueOnce(Response.json({ schema_version: 2, items: [], withdrawn_ids: [] }));
        for (let i = 0; i < 2; i++) {
            const response = await feed();
            expect(response.status).toBe(503);
            expect(response.headers.get("cache-control")).toBe("no-store");
        }
        vi.stubEnv("DOGRAH_UPDATES_ORIGIN", "");
        expect((await feed()).status).toBe(404);
        expect((await releases()).status).toBe(404);
        expect(request).toHaveBeenCalledTimes(2);
    });
});

describe("Release catalog", () => {
    function registry(url: string | URL) {
        const { pathname, search } = new URL(url);
        if (pathname === "/token") return Response.json({ token: "anonymous" });
        if (!search) return Response.json({ tags: ["1.9.0", "latest", "1.90.0-beta.1"] }, {
            headers: { Link: `<${pathname}?last=1.9.0>; rel="next"` },
        });
        const only = pathname.includes("dograh-api") ? "1.80.0" : "1.60.0";
        return Response.json({ tags: ["1.55.0", only] });
    }

    it("reads both paginated lists and intersects the exact stable tags", async () => {
        request.mockImplementation(registry);
        const response = await releases();
        expect(await response.json()).toEqual({ schema_version: 1, community: "1.55.0", enterprise: null });
        expect(request).toHaveBeenCalledTimes(6);
        vi.stubEnv("DOGRAH_ENTERPRISE_RELEASE", "1.60.0");
        expect((await (await releases()).json()).enterprise).toBeNull();
        vi.stubEnv("DOGRAH_ENTERPRISE_RELEASE", "1.9.0");
        expect((await (await releases()).json()).enterprise).toBe("1.9.0");
    });

    it.each(["https://other.test/steal", "/v2/changed/repo/tags/list", "?loop=1"])(
        "fails closed for untrusted or repeated registry pagination %s", async next => {
            request.mockImplementation((url: string | URL) => String(url).includes("/token?")
                ? Response.json({ token: "anonymous" })
                : Response.json({ tags: ["1.0.0"] }, { headers: { Link: `<${next}>; rel="next"` } }));
            const response = await releases();
            expect(response.status).toBe(503);
            expect(response.headers.get("cache-control")).toBe("no-store");
            expect(request.mock.calls.every(([url]) => String(url).startsWith("https://ghcr.io/")
                && !String(url).includes("changed"))).toBe(true);
        },
    );

    it("reads a central release once and falls back to the public registry on failure", async () => {
        request.mockResolvedValueOnce(Response.json({ schema_version: 1, community: "2.0.0", enterprise: "1.9.0" }));
        expect(await (await localVersions()).json()).toEqual({ latest: "2.0.0", enterprise: "1.9.0" });
        expect(request.mock.calls[0][0]).toBe("https://app.dograh.com/api/updates/v1/releases");
        expect(request).toHaveBeenCalledOnce();
        request.mockResolvedValueOnce(new Response(null, { status: 503 })).mockImplementation(registry);
        expect(await (await localVersions()).json()).toEqual({ latest: "1.55.0", enterprise: null });
    });

    it.each(["disabled", "bundled", "publisher"])("never makes an outbound release check in %s mode", async mode => {
        vi.stubEnv("DOGRAH_UPDATES_MODE", mode);
        expect(await (await localVersions()).json()).toEqual({ latest: null, enterprise: null });
        expect(request).not.toHaveBeenCalled();
    });
});
