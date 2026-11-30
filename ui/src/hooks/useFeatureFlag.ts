'use client';

import posthog from 'posthog-js';
import { useEffect, useState } from 'react';

/**
 * Reactively read whether a PostHog feature is ON for this user.
 *
 * Works for both a plain boolean flag (rollout %) and an A/B experiment flag
 * (multivariate `control`/`test`): "on" means the flag is enabled AND the
 * resolved variant is not the `control` baseline. For a boolean flag the variant
 * is `true`, so it simply tracks the boolean; for an experiment only the `test`
 * variant is ON.
 *
 * The app initialises posthog-js directly (no React provider), so flags may not
 * be loaded on first render. We seed `false` (SSR-safe, "off until proven on")
 * and re-read whenever flags (re)load via `onFeatureFlags`.
 */
export function useFeatureFlagEnabled(key: string): boolean {
    const [enabled, setEnabled] = useState(false);
    useEffect(() => {
        const update = () => {
            const on = posthog.isFeatureEnabled?.(key) === true;
            const variant = posthog.getFeatureFlag?.(key);
            setEnabled(on && variant !== 'control');
        };
        update();
        const unsubscribe = posthog.onFeatureFlags?.(() => update());
        return () => { if (typeof unsubscribe === 'function') unsubscribe(); };
    }, [key]);
    return enabled;
}
