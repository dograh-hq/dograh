import { CARD_ROLE, qrRows, shareCardLine,sharedBy } from '@/lib/shareCard/card';
import type { LiveShareCard } from '@/lib/shareCard/server';

/** What the visitor's page needs. All of it is public. */
export interface ShareCardPageData extends LiveShareCard {
    api: string;
    token: string;
    url: string;
}

/** The shape chat apps show at full width. */
export const PREVIEW_SIZE = { width: 1200, height: 630 };

const ENTITIES: Record<string, string> = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
const escapeHtml = (text: string) => text.replace(/[&<>"']/g, (c) => ENTITIES[c]);
// Inside <script>, "<" is the only character that can end the block early.
const scriptJson = (value: unknown) => JSON.stringify(value).replace(/</g, '\\u003c');

const FALLBACK_COLOR = '#334155';
/** A color that is safe to put in markup. */
export const cardColor = (color: string) => (/^#[0-9a-f]{6}$/i.test(color) ? color : FALLBACK_COLOR);

function page({ title, color, head = '', body }: { title: string; color: string; head?: string; body: string }): string {
    return `<!doctype html>
<html lang="en" style="--c:${color}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="robots" content="noindex">
<meta name="theme-color" content="${color}">
<title>${escapeHtml(title)}</title>
<link rel="stylesheet" href="/embed/card/card.css">
${head}</head>
${body}
</html>
`;
}

/**
 * The page a card's QR code opens. It is plain HTML rather than a page in the
 * app, so it opens quickly after a scan and loads no analytics or chat widgets.
 */
export function renderShareCardPage(card: ShareCardPageData): string {
    const color = cardColor(card.color);
    const { url, api, token, title, relayOnly } = card;
    const from = sharedBy(card.sharer);
    const qr = qrRows(url).map((row) => row.map(Number).join(''));
    const data = { api, token, title, relayOnly, from, qr };
    return page({
        title: card.title,
        color,
        // Chat apps read these to show a pasted link as the card.
        head: `<meta property="og:type" content="website">
<meta property="og:url" content="${escapeHtml(url)}">
<meta property="og:title" content="${escapeHtml(card.title)}">
<meta property="og:description" content="${escapeHtml(`${from && `${from}. `}Tap to talk. No app needed.`)}">
<meta property="og:image" content="${escapeHtml(`${url}/preview.png`)}">
<meta property="og:image:type" content="image/png">
<meta property="og:image:width" content="${PREVIEW_SIZE.width}">
<meta property="og:image:height" content="${PREVIEW_SIZE.height}">
<meta name="twitter:card" content="summary_large_image">
<link rel="modulepreload" href="/embed/card/call.js">
<link rel="modulepreload" href="/embed/card/face.js">
<link rel="modulepreload" href="/embed/card/captions.js">
`,
        body: `<body>
<main id="app">
  <header>
    <h1 dir="auto">${escapeHtml(card.title)}</h1>
    <p id="role">${CARD_ROLE}</p>
    <p id="from">${escapeHtml(shareCardLine(card.sharer, card.talksLeft))}</p>
  </header>
  <canvas id="face" aria-hidden="true"></canvas>
  <div class="words">
    <p id="line" dir="auto" role="status" aria-live="polite"></p>
    <p id="hint" aria-live="polite"></p>
  </div>
  <div class="acts">
    <button id="share" type="button" hidden>Send my link</button>
    <button id="go" type="button">Talk to me</button>
    <footer>You’ll be talking to an AI, and the call may be recorded.</footer>
  </div>
</main>
<audio id="agent" autoplay playsinline></audio>
<script id="card" type="application/json">${scriptJson(data)}</script>
<script type="module" src="/embed/card/talk.js"></script>
<noscript>Turn on JavaScript to talk to this agent.</noscript>
</body>`,
    });
}

/** Shown when a card is off, expired, unknown, or can't be checked right now. */
export function renderClosedCardPage(heading: string, message: string): string {
    return page({
        title: heading,
        color: FALLBACK_COLOR,
        body: `<body class="dead">
<main id="app">
  <h1>${escapeHtml(heading)}</h1>
  <div class="words"><p id="line">${escapeHtml(message)}</p></div>
</main>
</body>`,
    });
}
