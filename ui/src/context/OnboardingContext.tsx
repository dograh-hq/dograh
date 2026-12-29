'use client';

import { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react';

import {
    acknowledgeProductUpdatesApiV1UpdatesAcknowledgePost,
    getUserOnboardingStateApiV1UserOnboardingStateGet,
    updateUserOnboardingStateApiV1UserOnboardingStatePut,
} from '@/client/sdk.gen';
import type { OnboardingStateUpdate, ProductUpdateAcknowledgement } from '@/client/types.gen';
import { detailFromError } from '@/lib/apiError';
import { useAuth } from '@/lib/auth';
import { uiText } from "@/lib/uiText";

export type TooltipKey = 'web_call' | 'customize_workflow';
export type OnboardingActionKey = 'web_call_started' | `model_setup_dismissed:${string}`;

// Server-backed onboarding state (GET/PUT /user/onboarding-state), stored
// per-user under the ONBOARDING user-configuration key — deliberately
// independent of the AI model configuration. Replaces the old
// localStorage-only store so one-time UI (post-signup gate, tooltips,
// milestone actions) holds across devices and browsers.
interface OnboardingState {
    completed_at: string | null;
    skipped: boolean;
    seen_tooltips: string[];
    completed_actions: string[];
    updates_seen_through: number;
    updates_dismissed_through: number;
}

interface OnboardingContextType {
    // True until the server state has been fetched. While loading, the
    // has* checks report "already seen/done" so one-time UI never flashes
    // for users who have in fact seen it.
    loading: boolean;
    // Distinguish an unavailable optional state from an in-flight read.
    loadFailed: boolean;
    // Post-signup onboarding form gate (set once on submit/skip).
    onboardingCompletedAt: string | null;
    onboardingSkipped: boolean;
    markOnboardingCompleted: (opts?: { skipped?: boolean }) => void;
    hasSeenTooltip: (key: TooltipKey) => boolean;
    markTooltipSeen: (key: TooltipKey) => void;
    hasCompletedAction: (key: OnboardingActionKey) => boolean;
    markActionCompleted: (key: OnboardingActionKey) => void;
    updatesSeenThrough: number;
    updatesDismissedThrough: number;
    recordProductUpdates: (update: ProductUpdateAcknowledgement) => Promise<void>;
}

const defaultState: OnboardingState = {
    completed_at: null,
    skipped: false,
    seen_tooltips: [],
    completed_actions: [],
    updates_seen_through: 0,
    updates_dismissed_through: 0,
};

const union = (a: string[], b: string[] | null | undefined) =>
    [...a, ...(b ?? []).filter((item) => !a.includes(item))];

// Merge a server response into local state monotonically: flags only ever
// advance, so a response that raced a newer optimistic mark can't revert it.
const absorb = (prev: OnboardingState, server: Partial<OnboardingState>): OnboardingState => ({
    completed_at: prev.completed_at ?? server.completed_at ?? null,
    skipped: prev.skipped || Boolean(server.skipped),
    seen_tooltips: union(prev.seen_tooltips, server.seen_tooltips),
    completed_actions: union(prev.completed_actions, server.completed_actions),
    updates_seen_through: Math.max(prev.updates_seen_through, server.updates_seen_through ?? 0),
    updates_dismissed_through: Math.max(prev.updates_dismissed_through, server.updates_dismissed_through ?? 0),
});

const OnboardingContext = createContext<OnboardingContextType | undefined>(undefined);

export const OnboardingProvider = ({ children }: { children: React.ReactNode }) => {
    const [state, setState] = useState<OnboardingState>(defaultState);
    const [loaded, setLoaded] = useState(false);
    const [loadFailed, setLoadFailed] = useState(false);

    const auth = useAuth();
    const authRef = useRef(auth);
    authRef.current = auth;
    const hasFetched = useRef(false);
    const accountRequests = useRef<AbortController | null>(null);

    // An account change must discard both the local history and any pending
    // requests for the previous account, even without a full page reload.
    // Reset in place, never with a `key`: this provider wraps every page, and
    // the user loads after the first render. Remounting the pages then crashes
    // the Next.js router if one of them is in the middle of a redirect.
    const userId = auth.user?.id;
    const [stateUserId, setStateUserId] = useState(userId);
    if (stateUserId !== userId) {
        setStateUserId(userId);
        setState(defaultState);
        setLoaded(false);
        setLoadFailed(false);
    }

    useEffect(() => {
        const controller = new AbortController();
        accountRequests.current = controller;
        hasFetched.current = false;
        return () => controller.abort();
    }, [userId]);

    useEffect(() => {
        if (auth.loading || hasFetched.current) return;
        if (!auth.isAuthenticated) {
            // Unauthenticated pages (login/signup) have no onboarding state;
            // unblock consumers with defaults.
            setLoaded(true);
            return;
        }
        hasFetched.current = true;
        const signal = accountRequests.current?.signal;

        (async () => {
            const res = await getUserOnboardingStateApiV1UserOnboardingStateGet({ signal }).catch(() => null);
            if (signal?.aborted) return;
            if (res?.data) {
                const data = res.data as Partial<OnboardingState>;
                setState((prev) => absorb(prev, data));
                setLoaded(true);
            } else {
                // Fetch failed: stay in loading so one-time UI stays suppressed
                // (fail closed — never re-show onboarding to an onboarded user).
                console.error('[onboarding] failed to fetch onboarding state', res?.error);
                setLoadFailed(true);
            }
        })();
    }, [auth.loading, auth.isAuthenticated, userId]);

    // Best-effort server write. Only the delta is sent; the server unions list
    // fields into the stored state, so concurrent tabs don't drop each other's
    // updates. The response is the merged state — use it to reconcile.
    const persist = useCallback((update: OnboardingStateUpdate) => {
        if (!authRef.current.isAuthenticated) return;
        const signal = accountRequests.current?.signal;
        void updateUserOnboardingStateApiV1UserOnboardingStatePut({ body: update, signal })
            .then((res) => {
                if (signal?.aborted) return;
                if (res.error) {
                    console.error('[onboarding] failed to persist onboarding state', res.error);
                } else if (res.data) {
                    const data = res.data as Partial<OnboardingState>;
                    setState((prev) => absorb(prev, data));
                }
            })
            .catch(() => {
                if (signal?.aborted) return;
                console.error('[onboarding] failed to persist onboarding state');
            });
    }, []);

    // Only explicit dismissals and seen actions advance the publication IDs.
    // Loading a tab or rendering the popup must never consume a reminder.
    const recordProductUpdates = useCallback(async (body: ProductUpdateAcknowledgement) => {
        const signal = accountRequests.current?.signal;
        if (!signal || signal.aborted || !authRef.current.isAuthenticated || authRef.current.loading) return;
        try {
            const { data, error } = await acknowledgeProductUpdatesApiV1UpdatesAcknowledgePost({ body, signal });
            if (signal.aborted) return;
            if (error || !data) throw new Error(detailFromError(error, uiText("Could not save update status.")));
            setState(prev => absorb(prev, data));
        } catch (error) {
            // Account changes cancel pending token lookups and fetches. Avoid
            // showing an error toast in the newly signed-in account.
            if (!signal.aborted) throw error;
        }
    }, []);

    const markOnboardingCompleted = useCallback((opts?: { skipped?: boolean }) => {
        const skipped = opts?.skipped ?? false;
        const completedAt = new Date().toISOString();
        // Optimistic: the gate must close immediately and never re-open.
        setState((prev) => ({
            ...prev,
            skipped: prev.skipped || skipped,
            completed_at: prev.completed_at ?? (skipped ? null : completedAt),
        }));
        persist(skipped ? { skipped: true } : { completed_at: completedAt });
    }, [persist]);

    const hasSeenTooltip = useCallback(
        (key: TooltipKey) => !loaded || state.seen_tooltips.includes(key),
        [loaded, state.seen_tooltips],
    );

    const markTooltipSeen = useCallback((key: TooltipKey) => {
        setState((prev) =>
            prev.seen_tooltips.includes(key)
                ? prev
                : { ...prev, seen_tooltips: [...prev.seen_tooltips, key] }
        );
        persist({ seen_tooltips: [key] });
    }, [persist]);

    const hasCompletedAction = useCallback(
        (key: OnboardingActionKey) => !loaded || state.completed_actions.includes(key),
        [loaded, state.completed_actions],
    );

    const markActionCompleted = useCallback((key: OnboardingActionKey) => {
        setState((prev) =>
            prev.completed_actions.includes(key)
                ? prev
                : { ...prev, completed_actions: [...prev.completed_actions, key] }
        );
        persist({ completed_actions: [key] });
    }, [persist]);

    return (
        <OnboardingContext.Provider
            value={{
                loading: !loaded,
                loadFailed,
                onboardingCompletedAt: state.completed_at,
                onboardingSkipped: state.skipped,
                markOnboardingCompleted,
                hasSeenTooltip,
                markTooltipSeen,
                hasCompletedAction,
                markActionCompleted,
                updatesSeenThrough: state.updates_seen_through,
                updatesDismissedThrough: state.updates_dismissed_through,
                recordProductUpdates,
            }}
        >
            {children}
        </OnboardingContext.Provider>
    );
};

export const useOnboarding = () => {
    const context = useContext(OnboardingContext);
    if (!context) {
        throw new Error('useOnboarding must be used within an OnboardingProvider');
    }
    return context;
};
