import { describe, expect, it } from 'vitest';

import { isLocalAddress, phonesCanUse, qrRows, shareCardUrl } from './card';
import { renderClosedCardPage, renderShareCardPage } from './page';

const card = {
    api: 'https://api.example.com',
    token: 'card_abc',
    title: 'Front desk',
    color: '#0f766e',
    sharer: 'Rob',
    talksLeft: 12,
    relayOnly: false,
    url: 'https://voice.example.com/a/card_abc',
};

describe('share card address', () => {
    it('puts the token in the link', () => {
        expect(shareCardUrl('https://voice.example.com', 'card_a-b_c')).toBe('https://voice.example.com/a/card_a-b_c');
    });

    it('knows which addresses a phone can use', () => {
        for (const origin of ['http://localhost:3010', 'http://127.0.0.1:3010', 'https://dograh.localhost']) {
            expect(isLocalAddress(origin)).toBe(true);
            expect(phonesCanUse(origin)).toBe(false);
        }
        expect(isLocalAddress('http://192.168.1.20:3010')).toBe(false);
        expect(phonesCanUse('http://192.168.1.20:3010')).toBe(false);
        expect(phonesCanUse('https://voice.example.com')).toBe(true);
    });
});

describe('share card page', () => {
    const parse = (html: string) => new DOMParser().parseFromString(html, 'text/html');

    it('gives the page the card and its own QR code', () => {
        const page = parse(renderShareCardPage(card));
        expect(page.querySelector('h1')?.textContent).toBe('Front desk');
        expect(page.querySelector('footer')?.textContent).toContain('AI');
        expect(page.getElementById('from')?.textContent).toBe('Rob shared this AI agent with you · 12 talks left');
        const unnamed = parse(renderShareCardPage({ ...card, sharer: '', talksLeft: 1 }));
        expect(unnamed.getElementById('from')?.textContent).toBe('1 talk left');
        const data = JSON.parse(page.getElementById('card')?.textContent ?? '');
        expect(data).toMatchObject({ api: card.api, token: card.token, from: 'Rob shared this AI agent with you' });
        expect(data.qr).toEqual(qrRows(card.url).map((row) => row.map(Number).join('')));
    });

    it('tells chat apps to show the link as the card', () => {
        const page = parse(renderShareCardPage(card));
        const meta = (name: string) => page.querySelector(`meta[property="${name}"]`)?.getAttribute('content');
        expect(meta('og:title')).toBe('Front desk');
        expect(meta('og:description')).toBe('Rob shared this AI agent with you. Tap to talk. No app needed.');
        expect(meta('og:image')).toBe('https://voice.example.com/a/card_abc/preview.png');
    });

    it('never lets a name or color add markup', () => {
        const title = `</script><img src=x onerror=alert(1)>"'&`;
        const page = parse(renderShareCardPage({ ...card, title, sharer: title, color: '"><img src=x>' }));
        expect(page.querySelector('img')).toBeNull();
        expect(page.querySelector('h1')?.textContent).toBe(title);
        expect(JSON.parse(page.getElementById('card')?.textContent ?? '')).toMatchObject({ title });
        expect(page.documentElement.getAttribute('style')).toBe('--c:#334155');
    });

    it('offers no call on a card that cannot be used', () => {
        const page = parse(renderClosedCardPage('This card isn’t active', 'Ask for a new one.'));
        expect(page.querySelector('button')).toBeNull();
        expect(page.querySelector('script')).toBeNull();
    });
});
