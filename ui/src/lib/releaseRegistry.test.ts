// @vitest-environment node
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

async function localVersions() {
    return (await import("@/app/api/config/latest-version/route")).GET();
}

const request = vi.fn();

beforeEach(() => {
    vi.resetModules();
    vi.stubGlobal("fetch", request);
    vi.stubEnv("DOGRAH_ENTERPRISE_RELEASE", "");
    vi.stubEnv("DOGRAH_UPDATES_MODE", "online");
});

afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
    vi.resetAllMocks();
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

    it("shares in-flight registry lookups and expires only successful results", async () => {
        vi.useFakeTimers({ toFake: ["Date"] });
        request.mockImplementation(registry);
        const { registryReleases } = await import("./releaseRegistry");
        const pair = await Promise.all([registryReleases(), registryReleases()]);
        expect(pair.map(response => response.community)).toEqual(["1.55.0", "1.55.0"]);
        expect(request).toHaveBeenCalledTimes(6);
        expect((await registryReleases("1.9.0")).enterprise).toBe("1.9.0");
        expect(request).toHaveBeenCalledTimes(6);
        vi.setSystemTime(Date.now() + 301_000);
        request.mockImplementation(() => new Response(null, { status: 503 }));
        await expect(registryReleases()).rejects.toThrow();
        request.mockImplementation(registry);
        expect((await registryReleases()).community).toBe("1.55.0");
        expect(request).toHaveBeenCalledTimes(14);
    });

    it("follows a valid registry history beyond thirty pages", async () => {
        request.mockImplementation((url: string | URL) => {
            const { pathname, searchParams } = new URL(url);
            if (pathname === "/token") return Response.json({ token: "anonymous" });
            const page = Number(searchParams.get("page") ?? 1);
            if (page === 32) return Response.json({ tags: ["1.66.0"] });
            return Response.json({ tags: ["1.0.0"] }, {
                headers: { Link: `<${pathname}?page=${page + 1}>; rel="next"` },
            });
        });
        const { registryReleases } = await import("./releaseRegistry");
        expect((await registryReleases()).community).toBe("1.66.0");
        expect(request).toHaveBeenCalledTimes(66);
    });

    it.each(["https://other.test/steal", "/v2/changed/repo/tags/list", "?loop=1"])(
        "fails closed for untrusted or repeated registry pagination %s", async next => {
            request.mockImplementation((url: string | URL) => String(url).includes("/token?")
                ? Response.json({ token: "anonymous" })
                : Response.json({ tags: ["1.0.0"] }, { headers: { Link: `<${next}>; rel="next"` } }));
            const { registryReleases } = await import("./releaseRegistry");
            await expect(registryReleases()).rejects.toThrow("Invalid registry pagination");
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

    it("uses locally confirmed Enterprise releases during central outages only for shared tags", async () => {
        request.mockImplementation((url: string | URL) => String(url).startsWith("https://app.dograh.com/")
            ? new Response(null, { status: 503 }) : registry(url));
        vi.stubEnv("DOGRAH_ENTERPRISE_RELEASE", "1.9.0");
        expect(await (await localVersions()).json()).toEqual({ latest: "1.55.0", enterprise: "1.9.0" });
        vi.stubEnv("DOGRAH_ENTERPRISE_RELEASE", "1.60.0");
        expect((await (await localVersions()).json()).enterprise).toBeNull();
    });

    it.each(["disabled", "bundled", "publisher"])("never makes an outbound release check in %s mode", async mode => {
        vi.stubEnv("DOGRAH_UPDATES_MODE", mode);
        expect(await (await localVersions()).json()).toEqual({ latest: null, enterprise: null });
        expect(request).not.toHaveBeenCalled();
    });
});
