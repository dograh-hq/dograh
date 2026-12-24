import { encode } from 'uqr';

export const CARD_ROLE = 'AI agent';

/** The light border, in squares, that scanners expect around a QR code. */
const QR_MARGIN = 4;

/** The address a card's QR code opens. */
export function shareCardUrl(origin: string, token: string): string {
    return `${origin}/a/${encodeURIComponent(token)}`;
}

/** The QR code for `text` as rows of dark (true) and light (false) squares, without a border. */
export function qrRows(text: string): boolean[][] {
    return encode(text, { ecc: 'M', border: 0 }).data;
}

/** The same QR code as one SVG path in a `size` by `size` box, border included. */
export function qrPath(text: string): { size: number; path: string } {
    const rows = qrRows(text);
    const path = rows
        .flatMap((row, y) => row.map((dark, x) => (dark ? `M${x + QR_MARGIN} ${y + QR_MARGIN}h1v1h-1z` : '')))
        .join('');
    return { size: rows.length + 2 * QR_MARGIN, path };
}

/** An address only this computer can open. */
export function isLocalAddress(origin: string): boolean {
    const { hostname } = new URL(origin);
    return hostname === 'localhost' || hostname.endsWith('.localhost') || hostname === '[::1]' || /^(127|0)\./.test(hostname);
}

/** Browsers only allow the microphone on https pages, apart from localhost. */
export function phonesCanUse(origin: string): boolean {
    return !isLocalAddress(origin) && new URL(origin).protocol === 'https:';
}

export const talksText = (count: number) => (count === 1 ? '1 talk' : `${count} talks`);

/** Who the card is from. Empty when they left their name off. */
export const sharedBy = (sharer: string) => (sharer ? `${sharer} shared this AI agent with you` : '');

/** The small line on the card: who it is from and how many talks it has left. */
export function shareCardLine(sharer: string, talksLeft: number): string {
    return [sharedBy(sharer), `${talksText(talksLeft)} left`].filter(Boolean).join(' · ');
}
