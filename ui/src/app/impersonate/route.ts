import { createHash, randomBytes } from "node:crypto";

import { NextRequest, NextResponse } from "next/server";

import { redeemImpersonationApiV1SuperuserImpersonateRedeemPost } from "@/client/sdk.gen";
import { getServerBackendUrl } from "@/lib/apiClient";
import { getStackConfig } from "@/lib/auth/config";
import { isSecureRequest } from "@/lib/auth/cookies";
import { publicOrigin } from "@/lib/publicOrigin";

const TOKEN = /^[A-Za-z0-9_-]{43}$/;

// Both messages fit in a few dozen bytes. Bound the actual stream even when
// a caller omits Content-Length or sends a chunked body.
async function readMessage(request: NextRequest) {
    const reader = request.body?.getReader();
    if (!reader) return null;
    const buffer = new Uint8Array(1024);
    let length = 0;
    try {
        while (true) {
            const { done, value } = await reader.read();
            if (done) break;
            if (length + value.length > buffer.length) {
                await reader.cancel();
                return null;
            }
            buffer.set(value, length);
            length += value.length;
        }
        return JSON.parse(new TextDecoder().decode(buffer.subarray(0, length)));
    } catch {
        return null;
    } finally {
        reader.releaseLock();
    }
}

// Only the exact admin origin can prepare or complete a handoff. Both POSTs
// are credentialed, same-site fetches, even when the two hosts differ.
function corsHeaders(request: NextRequest): Headers | null {
    const origin = request.headers.get("origin");
    const trusted = process.env.IMPERSONATION_ADMIN_ORIGIN || publicOrigin(request);
    if (!origin || origin === "null" || origin !== trusted) return null;
    return new Headers({
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Credentials": "true",
        "Access-Control-Allow-Methods": "POST",
        "Access-Control-Allow-Headers": "Content-Type",
        "Cache-Control": "no-store",
        Vary: "Origin",
    });
}

export function OPTIONS(request: NextRequest) {
    const headers = corsHeaders(request);
    return headers ? new Response(null, { status: 204, headers }) : new Response(null, { status: 403 });
}

// There is intentionally no GET handler. Opening a link can never switch users.
export async function POST(request: NextRequest) {
    const headers = corsHeaders(request);
    if (!headers) return new Response(null, { status: 403 });
    const fail = (status: number) => new Response(null, { status, headers });
    if (request.nextUrl.search || request.headers.get("content-type")?.split(";")[0] !== "application/json") {
        return fail(400);
    }
    const body = await readMessage(request);
    if (!body || typeof body !== "object" || Object.keys(body).length !== 1) return fail(400);

    const secret = process.env.IMPERSONATION_EXCHANGE_SECRET;
    const stack = await getStackConfig();
    if (!stack || !secret || secret.length < 32) return fail(503);

    const destination = publicOrigin(request);
    const secure = isSecureRequest(request);
    if (!secure && new URL(destination).hostname !== "localhost") return fail(403);
    const cookie = secure ? "__Host-dograh-impersonation" : "dograh-impersonation";
    const attrs = `Path=/; HttpOnly; SameSite=Strict${secure ? "; Secure" : ""}`;

    if (body.prepare === true) {
        // Only the digest leaves this origin. The admin tab cannot read the
        // random verifier, and a different browser cannot use a copied code.
        const verifier = randomBytes(32).toString("base64url");
        const challenge = createHash("sha256").update(verifier).digest("hex");
        headers.append("Set-Cookie", `${cookie}=${verifier}; Max-Age=90; ${attrs}`);
        return NextResponse.json({ challenge }, { headers });
    }

    if (typeof body.code !== "string" || !TOKEN.test(body.code)) return fail(400);
    const verifier = request.cookies.get(cookie)?.value;
    if (!verifier || !TOKEN.test(verifier)) return fail(403);

    const result = await redeemImpersonationApiV1SuperuserImpersonateRedeemPost({
        baseUrl: process.env.IMPERSONATION_API_URL || getServerBackendUrl(),
        headers: { authorization: `Bearer ${secret}` },
        body: { code: body.code, verifier, destination, project_id: stack.projectId },
        cache: "no-store",
        redirect: "error",
        signal: AbortSignal.timeout(15000),
    });
    const token = result.data?.refresh_token;
    if (result.error || typeof token !== "string" || !token) {
        return fail(result.response?.status === 403 ? 403 : 502);
    }

    // Do not touch a single session cookie until redemption has succeeded.
    headers.append("Set-Cookie", `${cookie}=; Max-Age=0; ${attrs}`);
    setSessionCookies(request, headers, stack.projectId, token, new URL(destination).hostname);
    return new Response(null, { status: 204, headers });
}

/**
 * On HTTPS Chrome the Stack SDK writes its cookies into the CHIPS-partitioned
 * jar (`Secure; SameSite=None; Partitioned`), which coexists with the regular
 * jar under the same cookie name. A Set-Cookie without the `Partitioned`
 * attribute can neither delete nor overwrite the partitioned copy, and the
 * SDK's own cookie parsing is first-occurrence-wins — so a leftover partitioned
 * cookie from a previous session silently keeps winning over anything this
 * route sets in the regular jar, resurfacing the old user. Deletions below are
 * therefore emitted for BOTH jars (and for possible parent-domain scopes),
 * which is also why headers are appended manually: `response.cookies.set`
 * dedupes Set-Cookie by name.
 *
 * The fresh cookie is deliberately written only ONCE, with the `Partitioned`
 * attribute: CHIPS browsers store it in the partitioned jar and non-CHIPS
 * browsers ignore the attribute and store it in the regular jar — in both
 * cases exactly the jar the SDK's own writes will later overwrite. Writing
 * both jars instead would plant a copy the SDK never updates, recreating the
 * stale-session bug this route exists to fix.
 */
// Stack SDK cookies that hold session identity: hexclave/stack access cookies
// and every refresh-cookie variant (bare legacy, project-scoped legacy,
// --default, --custom-<domain>, __Host- prefixed). Deliberately excludes
// non-identity SDK cookies (is-https flags, in-flight OAuth state) so an
// impersonation redirect can't abort an unrelated concurrent sign-in.
const SESSION_COOKIE_RE = /^(?:__Host-)?(?:stack|hexclave)-(?:access|refresh)(?:-|$)/;

/**
 * Domains a cookie could have been scoped to from this host, e.g.
 * "app.dograh.com" -> ["app.dograh.com", "dograh.com"]. Returns [] for
 * localhost / IP hosts. Stops before the last label, which over-generates for
 * multi-label public suffixes (app.example.co.uk also yields co.uk) — the
 * browser just rejects those deletions, so the cost is a wasted header.
 */
function parentDomains(hostname: string): string[] {
    if (!hostname.includes(".") || /^[\d.]+$/.test(hostname)) {
        return [];
    }
    const parts = hostname.split(".");
    const domains: string[] = [];
    for (let i = 0; i + 2 <= parts.length; i++) {
        domains.push(parts.slice(i).join("."));
    }
    return domains;
}

interface SetCookieAttrs {
    maxAge: number;
    secure?: boolean;
    domain?: string;
    partitioned?: boolean;
}

// No HttpOnly: the Stack SDK reads these cookies from document.cookie.
function serializeSetCookie(
    name: string,
    value: string,
    attrs: SetCookieAttrs,
): string {
    const parts = [
        `${name}=${encodeURIComponent(value)}`,
        "Path=/",
        `Max-Age=${attrs.maxAge}`,
    ];
    if (attrs.domain) {
        parts.push(`Domain=${attrs.domain}`);
    }
    if (attrs.partitioned) {
        // CHIPS requires Secure and SameSite=None.
        parts.push("Secure", "SameSite=None", "Partitioned");
    } else {
        if (attrs.secure) {
            parts.push("Secure");
        }
        parts.push("SameSite=Lax");
    }
    return parts.join("; ");
}

function setSessionCookies(
    request: NextRequest,
    headers: Headers,
    projectId: string,
    refreshToken: string,
    hostname: string,
) {
    const isSecure = isSecureRequest(request);
    // Every scope a stale SDK cookie may live in: host-only plus each parent
    // domain, each in the regular jar and (on https) its partitioned twin. The
    // request's Cookie header is the complete list of names to clear: the SDK
    // only sets Lax or None+Partitioned cookies, both of which the browser
    // sends on same-site credentialed requests.
    const domains: (string | undefined)[] = [
        undefined,
        ...parentDomains(hostname),
    ];
    const jars = isSecure ? [false, true] : [false];

    for (const cookie of request.cookies.getAll()) {
        if (!SESSION_COOKIE_RE.test(cookie.name)) {
            continue;
        }
        const isHostPrefixed = cookie.name.startsWith("__Host-");
        for (const partitioned of jars) {
            for (const domain of domains) {
                if (isHostPrefixed && domain) {
                    continue; // __Host- cookies never have a Domain attribute
                }
                headers.append(
                    "Set-Cookie",
                    serializeSetCookie(cookie.name, "", {
                        maxAge: 0,
                        secure: isHostPrefixed || isSecure,
                        domain,
                        partitioned,
                    }),
                );
            }
        }
    }

    // Fresh impersonated session, written AFTER the deletions so it survives
    // them, in the name/shape Stack's nextjs-cookie token store reads. Single
    // write with Partitioned (see the header comment for why).
    const refreshCookieName = `${isSecure ? "__Host-" : ""}hexclave-refresh-${projectId}--default`;
    const refreshCookieValue = JSON.stringify({
        refresh_token: refreshToken,
        updated_at_millis: Date.now(),
    });
    headers.append(
        "Set-Cookie",
        serializeSetCookie(refreshCookieName, refreshCookieValue, {
            maxAge: 60 * 60,
            secure: isSecure,
            partitioned: isSecure,
        }),
    );
}
