import type { ShareCardResponse } from '@/client/types.gen';
import { CARD_ROLE, qrPath, shareCardLine } from '@/lib/shareCard/card';

const WIDTH = 1080;
const HEIGHT = 1350;
const FONT = '-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif';

const MIN_TITLE_SIZE = 24;

/** Splits `text` into at most two lines, shrinking the type until it fits. At the smallest size, long words break. */
export function fitTitle(
    g: Pick<CanvasRenderingContext2D, 'font' | 'measureText'>,
    text: string,
    maxWidth: number,
): { size: number; lines: string[] } {
    const wrap = (pieces: string[], gap: string) =>
        pieces.reduce<string[]>((lines, piece) => {
            const last = lines.at(-1);
            const joined = last === undefined ? piece : last + gap + piece;
            if (last === undefined || g.measureText(joined).width > maxWidth) return [...lines, piece];
            return [...lines.slice(0, -1), joined];
        }, []);
    for (let size = 84; size >= MIN_TITLE_SIZE; size -= 6) {
        g.font = `700 ${size}px ${FONT}`;
        const lines = wrap(text.split(' '), ' ');
        if (lines.length <= 2 && lines.every((line) => g.measureText(line).width <= maxWidth)) return { size, lines };
    }
    return { size: MIN_TITLE_SIZE, lines: wrap(Array.from(text), '') };
}

/** The card as a PNG file, sized for chat apps, social posts and print. */
export async function shareCardPicture(card: ShareCardResponse, url: string): Promise<File> {
    const { title, color, sharer } = card;
    const canvas = document.createElement('canvas');
    canvas.width = WIDTH;
    canvas.height = HEIGHT;
    const g = canvas.getContext('2d');
    if (!g) throw new Error('This browser cannot draw the card');

    g.fillStyle = color;
    g.fillRect(0, 0, WIDTH, HEIGHT);
    g.textAlign = 'center';
    g.fillStyle = '#fff';

    const { size, lines } = fitTitle(g, title, WIDTH - 160);
    let y = lines.length === 1 ? 170 : 130;
    for (const line of lines) {
        g.fillText(line, WIDTH / 2, y);
        y += size * 1.12;
    }
    g.font = `500 44px ${FONT}`;
    g.fillText(CARD_ROLE, WIDTH / 2, y - size * 1.12 + 72);

    const { size: qrSize, path } = qrPath(url);
    // Whole pixels keep the edges sharp.
    const cell = Math.floor(760 / qrSize);
    const tile = cell * qrSize;
    const left = Math.round((WIDTH - tile) / 2);
    const top = 340;
    g.beginPath();
    g.roundRect(left, top, tile, tile, 48);
    g.fill();
    g.fillStyle = '#111';
    g.save();
    g.translate(left, top);
    g.scale(cell, cell);
    g.fill(new Path2D(path));
    g.restore();

    g.fillStyle = '#fff';
    g.font = `700 54px ${FONT}`;
    g.fillText('Scan to talk to me', WIDTH / 2, top + tile + 100);
    // As of now: the picture can't change after it is sent. The page it opens
    // always shows the current number.
    const from = shareCardLine(sharer, card.talks_limit - card.talks_used);
    let fromSize = 38;
    do {
        g.font = `500 ${fromSize}px ${FONT}`;
        fromSize -= 2;
    } while (fromSize > 20 && g.measureText(from).width > WIDTH - 120);
    g.fillText(from, WIDTH / 2, HEIGHT - 60);

    const blob = await new Promise<Blob | null>((resolve) => canvas.toBlob(resolve, 'image/png'));
    if (!blob) throw new Error('Could not create the image');
    const name = title.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, '-').replace(/^-|-$/g, '') || 'agent';
    return new File([blob], `${name}-card.png`, { type: 'image/png' });
}
