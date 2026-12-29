'use client';

import { createContext, ReactNode, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import { toast } from 'sonner';

import { client } from '@/client/client.gen';
import { getAccessContextApiV1UserAccessGet } from '@/client/sdk.gen';
import type { AccessContextResponse } from '@/client/types.gen';
import { ERROR_CODE_HEADER, type FeatureName, type Permission } from '@/lib/access/permissions';
import { detailFromError } from '@/lib/apiError';
import { useAuth } from '@/lib/auth';
import { uiText } from "@/lib/uiText";

interface AccessContextType {
    /** Null until loaded, or if it could not be loaded. */
    access: AccessContextResponse | null;
    loading: boolean;
    /** True once the first load has finished, whether or not it succeeded. */
    ready: boolean;
    /**
     * Whether the signed-in user holds a permission in the selected workspace.
     *
     * While access is still loading, or if it failed to load, this answers
     * true: the API is what enforces permissions, so the worst case is a
     * button that then reports a 403, instead of a working control that has
     * vanished for an owner because one request failed.
     */
    can: (permission: Permission) => boolean;
    hasFeature: (feature: FeatureName) => boolean;
    refresh: () => Promise<void>;
}

const AccessContext = createContext<AccessContextType>({
    access: null,
    loading: false,
    ready: false,
    can: () => true,
    hasFeature: () => false,
    refresh: async () => { },
});

let refusalToastRegistered = false;

/**
 * Tell the user when the API refuses an action because of their role.
 *
 * Not every control is hidden for every role, and a page can be open when a
 * role changes. Without this a refused click can look like nothing happened.
 * The fixed toast id collapses repeats of this toast. A caller that shows its
 * own error for the same response still adds a second one.
 */
function registerRefusalToast() {
    if (refusalToastRegistered) return;
    refusalToastRegistered = true;
    client.interceptors.response.use(async (response) => {
        if (response.status === 403 && response.headers.get(ERROR_CODE_HEADER) === "permission_denied") {
            const body = await response.clone().json().catch(() => null);
            toast.error(
                detailFromError(body, uiText("Your role in this workspace does not allow this.")),
                { id: "permission-denied" },
            );
        }
        return response;
    });
}

export function AccessProvider({ children }: { children: ReactNode }) {
    const auth = useAuth();
    const [access, setAccess] = useState<AccessContextResponse | null>(null);
    const [loading, setLoading] = useState(false);
    const [ready, setReady] = useState(false);
    const hasFetched = useRef(false);

    const doFetch = useCallback(async () => {
        setLoading(true);
        try {
            const res = await getAccessContextApiV1UserAccessGet();
            setAccess(res.error || !res.data ? null : res.data);
        } catch {
            setAccess(null);
        } finally {
            setLoading(false);
            setReady(true);
        }
    }, []);

    useEffect(() => {
        if (auth.loading || !auth.isAuthenticated || hasFetched.current) return;
        hasFetched.current = true;
        registerRefusalToast();
        doFetch();
    }, [auth.loading, auth.isAuthenticated, doFetch]);

    const refresh = useCallback(async () => {
        if (!auth.isAuthenticated) return;
        await doFetch();
    }, [auth.isAuthenticated, doFetch]);

    const value = useMemo<AccessContextType>(() => {
        const permissions = access ? new Set(access.permissions) : null;
        const features = new Set(access?.features ?? []);
        return {
            access,
            loading,
            ready,
            can: (permission) => permissions === null || permissions.has(permission),
            hasFeature: (feature) => features.has(feature),
            refresh,
        };
    }, [access, loading, ready, refresh]);

    return <AccessContext.Provider value={value}>{children}</AccessContext.Provider>;
}

export function useAccess() {
    return useContext(AccessContext);
}
