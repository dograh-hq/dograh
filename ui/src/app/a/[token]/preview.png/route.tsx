import { ImageResponse } from 'next/og';
import type { NextRequest } from 'next/server';

import { publicOrigin } from '@/lib/publicOrigin';
import { CARD_ROLE, qrPath, shareCardUrl,sharedBy } from '@/lib/shareCard/card';
import { cardColor, PREVIEW_SIZE } from '@/lib/shareCard/page';
import { loadShareCard } from '@/lib/shareCard/server';

// The built-in font covers Latin letters. Other scripts need a font download and
// can come out misshapen, so they are left to the chat app, which shows the name itself.
const canDraw = (text: string) => /^[\u0020-\u024f\u2013-\u2026]+$/.test(text);

/** Keeps any name inside the picture. The chat app shows it in full underneath. */
const clamp = (lines: number) => ({ display: 'block', lineClamp: lines, wordBreak: 'break-word' }) as const;

function qrImage(url: string): string {
    const { size, path } = qrPath(url);
    const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${size} ${size}" shape-rendering="crispEdges"><path d="${path}" fill="#111"/></svg>`;
    return `data:image/svg+xml;base64,${Buffer.from(svg).toString('base64')}`;
}

/** The card as chat apps show it when its link is pasted. */
export async function GET(request: NextRequest, { params }: { params: Promise<{ token: string }> }) {
    const { token } = await params;
    let lookup;
    try {
        lookup = await loadShareCard(token);
    } catch {
        return new Response(null, { status: 503 });
    }
    if ('closed' in lookup) return new Response(null, { status: 404 });

    const { title, color, sharer } = lookup.card;
    return new ImageResponse(
        (
            <div
                style={{
                    width: '100%', height: '100%', display: 'flex', alignItems: 'center', justifyContent: 'space-between',
                    padding: 70, background: cardColor(color), color: '#fff',
                }}
            >
                <div style={{ display: 'flex', flexDirection: 'column', width: 600 }}>
                    {canDraw(title) && (
                        <div style={{ ...clamp(3), fontSize: title.length > 24 ? 56 : 76, lineHeight: 1.1 }}>{title}</div>
                    )}
                    <div style={{ fontSize: 36, marginTop: 16 }}>{CARD_ROLE}</div>
                    <div
                        style={{
                            display: 'flex', alignSelf: 'flex-start', marginTop: 44, padding: '18px 40px', borderRadius: 60,
                            background: '#fff', color: '#111', fontSize: 38,
                        }}
                    >
                        Tap to talk to me
                    </div>
                    {canDraw(sharer) && <div style={{ ...clamp(2), fontSize: 28, marginTop: 36 }}>{sharedBy(sharer)}</div>}
                </div>
                {/* eslint-disable-next-line @next/next/no-img-element */}
                <img src={qrImage(shareCardUrl(publicOrigin(request), token))} width={400} height={400} alt="" style={{ background: '#fff', borderRadius: 32 }} />
            </div>
        ),
        // The QR code holds the address this visitor used, so a shared cache must not keep it.
        { ...PREVIEW_SIZE, headers: { 'Cache-Control': 'private, max-age=300' } },
    );
}
