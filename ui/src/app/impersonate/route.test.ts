// @vitest-environment node
import { createHash } from "node:crypto";

import { NextRequest } from "next/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as route from "./route";
import { OPTIONS, POST } from "./route";

const redeem = vi.hoisted(() => vi.fn());
vi.mock("@/client/sdk.gen", () => ({
    redeemImpersonationApiV1SuperuserImpersonateRedeemPost: redeem,
}));
const ADMIN = "https://admin.dograh.com";
const APP = "https://app.dograh.com";
const CODE = "c".repeat(43);
const VERIFIER = "v".repeat(43);
const COOKIE = "__Host-dograh-impersonation";

beforeEach(() => {
    vi.stubEnv("IMPERSONATION_ADMIN_ORIGIN", ADMIN);
    vi.stubEnv("IMPERSONATION_EXCHANGE_SECRET", "s".repeat(32));
    redeem.mockReset().mockResolvedValue({ data: { refresh_token: "rt-new" } });
});

afterEach(() => vi.unstubAllEnvs());

const PROJECT_ID = "proj-123";

vi.mock("@/lib/auth/config", () => ({
    getStackConfig: vi.fn(async () => ({
        projectId: "proj-123",
        publishableClientKey: "pck_test",
    })),
}));

function makeRequest(
    url = APP + "/impersonate",
    { cookie, forwardedProto, origin = ADMIN, body = { code: CODE }, verifier = VERIFIER }:
    { cookie?: string; forwardedProto?: string; origin?: string; body?: unknown; verifier?: string } = {},
) {
    const { host, protocol } = new URL(url);
    const headers = new Headers({ "Content-Type": "application/json", Host: host });
    if (origin) headers.set("Origin", origin);
    const secure = protocol === "https:" || forwardedProto?.split(",")[0]?.trim().toLowerCase() === "https";
    const name = secure ? COOKIE : "dograh-impersonation";
    headers.set("Cookie", [verifier && `${name}=${verifier}`, cookie].filter(Boolean).join("; "));
    if (forwardedProto) headers.set("x-forwarded-proto", forwardedProto);
    return new NextRequest(url, { method: "POST", headers, body: JSON.stringify(body) });
}

function parseSetCookie(header: string) {
    const [nameValue, ...attrParts] = header.split("; ");
    const eq = nameValue.indexOf("=");
    const attrs = attrParts.map((a) => a.toLowerCase());
    return {
        name: nameValue.slice(0, eq),
        value: decodeURIComponent(nameValue.slice(eq + 1)),
        partitioned: attrs.includes("partitioned"),
        secure: attrs.includes("secure"),
        maxAge: Number(
            attrParts.find((a) => a.toLowerCase().startsWith("max-age="))?.slice(8),
        ),
        domain: attrParts
            .find((a) => a.toLowerCase().startsWith("domain="))
            ?.slice(7),
    };
}

describe("POST /impersonate", () => {
    it("has no GET handler and refuses legacy token parameters or raw tokens", async () => {
        expect(route).not.toHaveProperty("GET");
        for (const req of [
            makeRequest(APP + "/impersonate?refresh_token=attacker"),
            makeRequest(undefined, { body: { refresh_token: "attacker" } }),
            makeRequest(undefined, { body: { code: CODE, refresh_token: "attacker" } }),
            makeRequest(undefined, { body: { code: "malformed" } }),
        ]) {
            const response = await POST(req);
            expect(response.status).toBe(400);
            expect(response.headers.getSetCookie()).toEqual([]);
        }
        expect(redeem).not.toHaveBeenCalled();
    });

    it("rejects oversized JSON even without a Content-Length header", async () => {
        const request = new NextRequest(APP + "/impersonate", {
            method: "POST",
            headers: { "Content-Type": "application/json", Origin: ADMIN },
            body: " ".repeat(1024) + JSON.stringify({ prepare: true }),
        });
        const response = await POST(request);
        expect(response.status).toBe(400);
        expect(response.headers.getSetCookie()).toEqual([]);
        expect(redeem).not.toHaveBeenCalled();
    });

    it.each(["", "null", "https://admin.dograh.com.evil.test", "https://other.dograh.com"])(
        "rejects untrusted origin %s before cookie changes", async (origin) => {
            const req = makeRequest(undefined, { origin });
            expect(OPTIONS(req).status).toBe(403);
            const response = await POST(req);
            expect(response.status).toBe(403);
            expect(response.headers.getSetCookie()).toEqual([]);
            expect(redeem).not.toHaveBeenCalled();
        },
    );

    it("prepares a host-only verifier, then sends it only to the issuer", async () => {
        vi.stubEnv("IMPERSONATION_API_URL", "https://issuer.example");
        const req = makeRequest(undefined, { body: { prepare: true }, verifier: "" });
        const preflight = OPTIONS(req);
        expect(preflight.status).toBe(204);
        expect(preflight.headers.get("Access-Control-Allow-Origin")).toBe(ADMIN);
        expect(preflight.headers.get("Access-Control-Allow-Credentials")).toBe("true");
        const prepared = await POST(req);
        expect(prepared.headers.get("Cache-Control")).toBe("no-store");
        const cookies = prepared.headers.getSetCookie();
        expect(cookies).toHaveLength(1);
        const { value: verifier, name, domain } = parseSetCookie(cookies[0]);
        expect(name).toBe(COOKIE);
        expect(domain).toBeUndefined();
        expect(cookies[0]).toContain("HttpOnly; SameSite=Strict; Secure");
        expect(await prepared.json()).toEqual({ challenge: createHash("sha256").update(verifier).digest("hex") });
        expect(redeem).not.toHaveBeenCalled();

        const response = await POST(makeRequest(undefined, { verifier }));
        expect(response.status).toBe(204);
        expect(await response.text()).toBe("");
        expect(response.headers.get("location")).toBeNull();
        expect(redeem).toHaveBeenCalledWith(expect.objectContaining({
            baseUrl: "https://issuer.example",
            headers: { authorization: "Bearer " + "s".repeat(32) },
            redirect: "error",
            body: { destination: APP, project_id: PROJECT_ID, code: CODE, verifier },
        }));
        expect(response.headers.getSetCookie()[0]).toContain(COOKIE + "=; Max-Age=0");
    });

    it("requires the original browser and preserves all cookies on rejected redemption", async () => {
        const missing = await POST(makeRequest(undefined, { verifier: "" }));
        expect(missing.status).toBe(403);
        expect(missing.headers.getSetCookie()).toEqual([]);
        expect(redeem).not.toHaveBeenCalled();
        redeem.mockResolvedValueOnce({ error: "private-error", response: { status: 403 } });
        const failed = await POST(makeRequest(undefined, { cookie: "hexclave-access=old-session" }));
        expect(failed.status).toBe(403);
        expect(failed.headers.getSetCookie()).toEqual([]);
        expect(await failed.text()).toBe("");
    });

    it("accepts only same-origin requests by default and fails closed if unconfigured", async () => {
        vi.stubEnv("IMPERSONATION_ADMIN_ORIGIN", "");
        expect((await POST(makeRequest())).status).toBe(403);
        expect((await POST(makeRequest(undefined, { origin: APP }))).status).toBe(204);
        vi.stubEnv("IMPERSONATION_EXCHANGE_SECRET", "");
        const result = await POST(makeRequest(undefined, { origin: APP }));
        expect(result.status).toBe(503);
        expect(result.headers.getSetCookie()).toEqual([]);
    });

    it.each(["eu", "in"])("redeems only for the %s origin", async (region) => {
        const destination = `https://${region}.dograh.com`;
        const response = await POST(makeRequest(destination + "/impersonate"));
        expect(response.status).toBe(204);
        expect(redeem.mock.calls[0][0].body.destination).toBe(destination);
        const cookies = response.headers.getSetCookie().map(parseSetCookie);
        expect(cookies).toHaveLength(2);
        expect(cookies[1].domain).toBeUndefined();
        expect(cookies[1].secure).toBe(true);
        expect(cookies[1].maxAge).toBe(3600);
        expect(cookies[1].name).toBe(`__Host-hexclave-refresh-${PROJECT_ID}--default`);
    });

    it("clears presented session cookies in both jars and all domain scopes on https", async () => {
        const hostRefresh = `__Host-hexclave-refresh-${PROJECT_ID}--default`;
        const response = await POST(
            makeRequest(
                "https://app.dograh.com/impersonate",
                {
                    cookie: [
                        `${hostRefresh}=old-session`,
                        "hexclave-access=old-access",
                        `stack-refresh-${PROJECT_ID}=old-legacy`,
                        `hexclave-refresh-${PROJECT_ID}--custom-abc=old-custom`,
                        "stack-oauth-inner-xyz=oauth-state",
                        "hexclave-is-https=true",
                        "theme=dark",
                    ].join("; "),
                },
            ),
        );
        const cookies = response.headers.getSetCookie().map(parseSetCookie);

        // Deletions exist for both jars for a regular-named cookie.
        const accessDeletions = cookies.filter(
            (c) => c.name === "hexclave-access" && c.maxAge === 0,
        );
        expect(accessDeletions.some((c) => c.partitioned)).toBe(true);
        expect(accessDeletions.some((c) => !c.partitioned)).toBe(true);
        // ...and for the host-only plus each parent-domain scope.
        const accessDomains = new Set(accessDeletions.map((c) => c.domain));
        expect(accessDomains).toEqual(
            new Set([undefined, "app.dograh.com", "dograh.com"]),
        );

        // Enumerated --custom-* cookies are cleared too.
        expect(
            cookies.some(
                (c) =>
                    c.name === `hexclave-refresh-${PROJECT_ID}--custom-abc` &&
                    c.maxAge === 0 &&
                    c.partitioned,
            ),
        ).toBe(true);

        // __Host- deletions never carry a Domain attribute but still cover both jars.
        const hostDeletions = cookies.filter(
            (c) => c.name === hostRefresh && c.maxAge === 0,
        );
        expect(hostDeletions.length).toBeGreaterThan(0);
        expect(hostDeletions.every((c) => c.domain === undefined)).toBe(true);
        expect(hostDeletions.some((c) => c.partitioned)).toBe(true);

        // The legacy raw refresh cookie is only ever deleted, never re-set.
        expect(
            cookies
                .filter((c) => c.name === `stack-refresh-${PROJECT_ID}`)
                .every((c) => c.maxAge === 0),
        ).toBe(true);

        // Non-identity cookies are left alone: app cookies, in-flight OAuth
        // state, and the SDK's is-https flag.
        expect(cookies.some((c) => c.name === "theme")).toBe(false);
        expect(cookies.some((c) => c.name === "stack-oauth-inner-xyz")).toBe(
            false,
        );
        expect(cookies.some((c) => c.name === "hexclave-is-https")).toBe(false);

        // Deletions cover only cookies the browser presented (plus the fresh
        // set) — no blanket static list bloating the header block.
        expect(cookies.some((c) => c.name === "stack-access")).toBe(false);
    });

    it("sets the fresh refresh cookie once with Partitioned, after the deletions", async () => {
        const hostRefresh = `__Host-hexclave-refresh-${PROJECT_ID}--default`;
        const response = await POST(
            makeRequest(
                "https://app.dograh.com/impersonate",
                { cookie: `${hostRefresh}=old-session` },
            ),
        );
        const cookies = response.headers.getSetCookie().map(parseSetCookie);

        // Exactly one fresh set: CHIPS browsers store it partitioned (where
        // the SDK writes), non-CHIPS browsers ignore the attribute and store
        // it in the regular jar (also where the SDK writes). A second copy in
        // the other jar would become a stale shadow the SDK never updates.
        const freshSets = cookies.filter(
            (c) => c.name === hostRefresh && c.maxAge > 0,
        );
        expect(freshSets).toHaveLength(1);
        expect(freshSets[0].partitioned).toBe(true);
        expect(freshSets[0].secure).toBe(true);
        expect(JSON.parse(freshSets[0].value).refresh_token).toBe("rt-new");

        // The fresh set must come after every deletion of the same name,
        // otherwise the browser would apply a deletion last.
        const lastDeletionIdx = cookies.reduce(
            (acc, c, i) =>
                c.name === hostRefresh && c.maxAge === 0 ? i : acc,
            -1,
        );
        const firstFreshIdx = cookies.findIndex(
            (c) => c.name === hostRefresh && c.maxAge > 0,
        );
        expect(firstFreshIdx).toBeGreaterThan(lastDeletionIdx);
    });

    it.each(["HTTPS", "https", "  Https , http"])("honors the first x-forwarded-proto value in %s", async (forwardedProto) => {
        const response = await POST(
            makeRequest("http://app.dograh.com/impersonate", { forwardedProto }),
        );
        expect(response.status).toBe(204);
        expect(redeem.mock.calls[0][0].body.destination).toBe(APP);
        const cookies = response.headers.getSetCookie().map(parseSetCookie);
        const freshSets = cookies.filter(
            (c) =>
                c.name === `__Host-hexclave-refresh-${PROJECT_ID}--default` &&
                c.maxAge > 0,
        );
        expect(freshSets).toHaveLength(1);
        expect(freshSets[0].partitioned).toBe(true);
    });

    it("rejects remote HTTP even if a later proxy reports HTTPS", async () => {
        const response = await POST(
            makeRequest("http://app.dograh.com/impersonate", { forwardedProto: "http, https" }),
        );
        expect(response.status).toBe(403);
        expect(response.headers.getSetCookie()).toEqual([]);
        expect(redeem).not.toHaveBeenCalled();
    });

    it("uses no __Host- prefix and no partitioned attribute on plain http", async () => {
        const response = await POST(
            makeRequest("http://localhost:3000/impersonate", {
                cookie: `hexclave-refresh-${PROJECT_ID}--default=old`,
            }),
        );
        const cookies = response.headers.getSetCookie().map(parseSetCookie);

        expect(cookies.some((c) => c.partitioned)).toBe(false);
        expect(cookies.some((c) => c.domain !== undefined)).toBe(false);

        const freshSets = cookies.filter(
            (c) =>
                c.name === `hexclave-refresh-${PROJECT_ID}--default` &&
                c.maxAge > 0,
        );
        expect(freshSets).toHaveLength(1);
        expect(freshSets[0].secure).toBe(false);
    });
});
