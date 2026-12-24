import { afterEach, expect, it, vi } from 'vitest';

import { loadShareCard, visitorBackendUrl } from './server';

const answer = (body: unknown, status = 200) =>
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify(body), { status })));
const settings = { title: 'Front desk', color: '#0f766e' };

afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
});

it('returns a card that can be used', async () => {
    answer({ settings, talks_left: 3, force_turn_relay: false });
    expect(await loadShareCard('card_a')).toEqual({
        card: { ...settings, sharer: '', talksLeft: 3, relayOnly: false },
    });
});

it('says why a card cannot be used', async () => {
    answer({ settings, talks_left: 0 });
    expect(await loadShareCard('card_a')).toEqual({ closed: 'used-up' });
    answer({ detail: 'Embed token has expired' }, 403);
    expect(await loadShareCard('card_a')).toEqual({ closed: 'expired' });
    answer({ detail: 'Invalid embed token' }, 404);
    expect(await loadShareCard('card_a')).toEqual({ closed: 'inactive' });
});

it('does not open a website widget as a card', async () => {
    answer({ settings, talks_left: null });
    expect(await loadShareCard('emb_a')).toEqual({ closed: 'inactive' });
});

it('throws when the backend is down, so the card is not called inactive', async () => {
    answer({}, 502);
    await expect(loadShareCard('card_a')).rejects.toThrow();
});

it('still opens the card when the backend cannot say where browsers reach it', async () => {
    vi.stubEnv('NEXT_PUBLIC_BACKEND_URL', '');
    vi.stubGlobal('window', undefined); // as on the server
    answer({ backend_api_endpoint: 'https://api.example.com' });
    expect(await visitorBackendUrl()).toBe('https://api.example.com');
    answer({ backend_api_endpoint: 'http://localhost:8000', tunnel_url: 'https://tunnel.example.com' });
    expect(await visitorBackendUrl()).toBe('https://tunnel.example.com');
    answer({}, 502);
    expect(await visitorBackendUrl()).toBe('');

    vi.stubEnv('NEXT_PUBLIC_BACKEND_URL', 'https://set.example.com');
    expect(await visitorBackendUrl()).toBe('https://set.example.com');
});
