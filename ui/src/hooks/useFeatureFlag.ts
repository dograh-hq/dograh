'use client';

import posthog from 'posthog-js';
import { useEffect, useState } from 'react';

/**
 * Reactively read a PostHog boolean feature flag.
 *
 * The app initialises posthog-js directly (no React provider), so flags may not
 * be loaded on first render. We seed `false` (SSR-safe, matches "feature off"
 * until proven on) and re-read whenever flags (re)load via `onFeatureFlags`.
 */
export function useFeatureFlagEnabled(key: string): boolean {
    const [enabled, setEnabled] = useState(false);
    useEffect(() => {
        const update = () => setEnabled(posthog.isFeatureEnabled?.(key) === true);
        update();
        const unsubscribe = posthog.onFeatureFlags?.(() => update());
        return () => { if (typeof unsubscribe === 'function') unsubscribe(); };
    }, [key]);
    return enabled;
}
