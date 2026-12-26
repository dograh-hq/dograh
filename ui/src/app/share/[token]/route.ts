import {
    getEmbedConfigApiV1PublicEmbedConfigTokenGet as getConfig,
    healthApiV1HealthGet as getHealth,
} from "@/client/sdk.gen";
import { resolveBrowserBackendUrl } from "@/lib/apiClient";

const escapeHtml = (value: string) =>
    value.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;");

async function visitorBackend() {
    const explicit = resolveBrowserBackendUrl();
    if (explicit) return explicit;
    const { data, error } = await getHealth({ cache: "no-store", signal: AbortSignal.timeout(3000) });
    if (error) return "";
    return data?.tunnel_url || data?.backend_api_endpoint || "";
}

// Standalone page, without the editor's authentication shell or analytics.
function page(title: string, body: string, status: number, description = "") {
    const name = escapeHtml(title);
    const summary = escapeHtml(description);
    const preview = summary || "Talk to an AI voice agent in your browser.";
    return new Response(
        `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="robots" content="noindex,nofollow">
<title>${name} · Dograh</title>
${
    status === 200
        ? `<meta name="description" content="${preview}">
<meta property="og:type" content="website">
<meta property="og:title" content="${name}">
<meta property="og:description" content="${preview}">
<meta name="twitter:card" content="summary">
<meta name="twitter:title" content="${name}">
<meta name="twitter:description" content="${preview}">`
        : ""
}
<link rel="stylesheet" href="/embed/share.css">
</head>
<body>
<main>
  <img src="/dograh-mark.png" alt="" width="52" height="52">
  <h1 dir="auto">${name}</h1>
  ${summary ? `<p dir="auto">${summary}</p>` : ""}
  ${body}
</main>
<footer>Powered by <strong>Dograh</strong></footer>
</body>
</html>`,
        {
            status,
            headers: {
                "Content-Type": "text/html; charset=utf-8",
                "Cache-Control": "private, no-store",
                "Referrer-Policy": "no-referrer",
                "Permissions-Policy": "microphone=(self)",
                "Content-Security-Policy":
                    "default-src 'self'; connect-src 'self' https: wss: http: ws:; media-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'",
            },
        },
    );
}

const closed = () => page("This link is unavailable", "<p>Ask the person who shared it for a new link.</p>", 404);
const unavailable = () => page("Couldn’t load the agent", "<p>Please try again in a minute.</p>", 503);

export async function GET(_request: Request, { params }: { params: Promise<{ token: string }> }) {
    const { token } = await params;
    if (!/^(?:[\w-]{32}|card_[\w-]{22})$/.test(token)) return closed();
    try {
        const [{ data, error, response }, api] = await Promise.all([
            getConfig({ path: { token }, cache: "no-store", signal: AbortSignal.timeout(5000) }),
            visitorBackend().catch(() => ""),
        ]);
        if (error || !data) return [401, 403, 404].includes(response?.status ?? 0) ? closed() : unavailable();
        if (!data.share_preview) return closed();
        const { workflow_id, texts, turn_enabled, force_turn_relay } = data;
        const widget = { workflow_id, texts, turn_enabled, force_turn_relay, settings: { embedMode: "headless" } };
        return page(
            data.share_preview.display_name,
            `
  <div id="status" role="status">Getting ready…</div>
  <div class="controls">
    <button id="mute" hidden aria-pressed="false">Mute</button>
    <button id="call" disabled>Start call</button>
  </div>
  <small>You’ll speak with an AI voice agent. This call may be recorded.</small>
  <script defer src="/embed/dograh-widget.js" data-share-token="${token}" data-api="${escapeHtml(api)}" data-config="${escapeHtml(JSON.stringify(widget))}"></script>
  <script defer src="/embed/share.js"></script>
  <noscript>Enable JavaScript to call this agent.</noscript>`,
            200,
            data.share_preview.description,
        );
    } catch {
        return unavailable();
    }
}
