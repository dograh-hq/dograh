import type { EmbedConfigResponse } from '@/client/types.gen';
import { getServerBackendUrl } from '@/lib/apiClient';

const TIMEOUT_MS = 5000;

export interface LiveShareCard {
    title: string;
    color: string;
    sharer: string;
    talksLeft: number;
    relayOnly: boolean;
}

/** A card that can be used now, or why it can't. Throws when the backend can't be asked. */
export type ShareCardLookup = { card: LiveShareCard } | { closed: 'inactive' | 'expired' | 'used-up' };

export async function backend(path: string): Promise<Response> {
    const base = getServerBackendUrl().replace(/\/$/, '');
    const response = await fetch(`${base}/api/v1${path}`, { cache: 'no-store', signal: AbortSignal.timeout(TIMEOUT_MS) });
    if (response.status >= 500) throw new Error(`Backend answered ${response.status}`);
    return response;
}

export async function loadShareCard(token: string): Promise<ShareCardLookup> {
    const response = await backend(`/public/embed/config/${encodeURIComponent(token)}`);
    if (response.status === 403 || response.status === 404) {
        const { detail } = await response.json().catch(() => ({ detail: '' }));
        return { closed: /expired/i.test(String(detail)) ? 'expired' : 'inactive' };
    }
    if (!response.ok) throw new Error(`Backend answered ${response.status}`);
    const config: EmbedConfigResponse = await response.json();

    // A website widget's token must not open as a card.
    const talksLeft = config.talks_left;
    const { title, color, sharer = '' } = config.settings as Record<string, string | undefined>;
    if (talksLeft == null || !title || !color) return { closed: 'inactive' };
    if (talksLeft === 0) return { closed: 'used-up' };
    return { card: { title, color, sharer, talksLeft, relayOnly: config.force_turn_relay } };
}
