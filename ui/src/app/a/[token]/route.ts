import type { NextRequest } from 'next/server';

import { publicOrigin } from '@/lib/publicOrigin';
import { shareCardUrl } from '@/lib/shareCard/card';
import { renderClosedCardPage, renderShareCardPage } from '@/lib/shareCard/page';
import { loadShareCard, visitorBackendUrl } from '@/lib/shareCard/server';

function html(body: string, status = 200): Response {
    return new Response(body, {
        status,
        headers: {
            'Content-Type': 'text/html; charset=utf-8',
            'Cache-Control': 'no-store',
            'Permissions-Policy': 'microphone=(self)',
            'Referrer-Policy': 'origin',
            'X-Frame-Options': 'DENY',
        },
    });
}

const CLOSED = {
    inactive: 'This card isn’t active',
    expired: 'This card has expired',
    'used-up': 'This card has used all its talks',
};

export async function GET(request: NextRequest, { params }: { params: Promise<{ token: string }> }) {
    const { token } = await params;
    try {
        const [lookup, backendUrl] = await Promise.all([loadShareCard(token), visitorBackendUrl()]);
        if ('closed' in lookup) {
            return html(renderClosedCardPage(CLOSED[lookup.closed], 'Ask the person who shared it for a new one.'), 404);
        }
        const origin = publicOrigin(request);
        const api = backendUrl || origin;
        return html(renderShareCardPage({ ...lookup.card, api: api.replace(/\/$/, ''), token, url: shareCardUrl(origin, token) }));
    } catch {
        return html(renderClosedCardPage('I can’t pick up right now', 'Please open the card again in a minute.'), 503);
    }
}
