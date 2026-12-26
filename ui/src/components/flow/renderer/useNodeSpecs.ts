"use client";

import { useEffect, useMemo, useRef, useState } from "react";

import { listNodeTypesApiV1NodeTypesGet } from "@/client/sdk.gen";
import type { NodeSpec, NodeTypesResponse } from "@/client/types.gen";
import { useAuth } from "@/lib/auth";

interface State {
    specs: NodeSpec[];
    specVersion: string | null;
    /** Template variables Dograh sets in every run, test calls included. */
    platformVariables: string[];
    /** Template variables Dograh fills in the Start-node pre-call request. */
    preCallFetchVariables: string[];
    loading: boolean;
    error: string | null;
}

let _cache: NodeTypesResponse | null = null;
let _inflight: Promise<NodeTypesResponse | null> | null = null;

/** One catalog request per session, however many components mount at once. */
function loadNodeTypes(): Promise<NodeTypesResponse | null> {
    if (!_inflight) {
        _inflight = listNodeTypesApiV1NodeTypesGet({ throwOnError: true })
            .then(({ data }) => {
                _cache = data ?? null;
                return _cache;
            })
            .catch((err: unknown) => {
                // Let a later mount try again instead of caching the failure.
                _inflight = null;
                throw err;
            });
    }
    return _inflight;
}

function stateFrom(data: NodeTypesResponse | null): State {
    return {
        specs: data?.node_types ?? [],
        specVersion: data?.spec_version ?? null,
        platformVariables: data?.platform_variables ?? [],
        preCallFetchVariables: data?.pre_call_fetch_variables ?? [],
        loading: false,
        error: null,
    };
}

/**
 * Fetches the node-spec catalog once per session and caches it in module
 * scope. Subsequent calls return the cached value synchronously, and
 * components mounting while the request is in flight share it.
 *
 * Spec changes require a backend restart and a page refresh — adding a new
 * node type while a session is active won't surface until reload.
 */
export function useNodeSpecs(): State & {
    bySpecName: Map<string, NodeSpec>;
} {
    const { user, loading: authLoading } = useAuth();
    const hasFetched = useRef(false);
    const [state, setState] = useState<State>(() =>
        _cache ? stateFrom(_cache) : { ...stateFrom(null), loading: true },
    );

    useEffect(() => {
        if (authLoading || !user || hasFetched.current || _cache) return;
        hasFetched.current = true;

        loadNodeTypes()
            .then((data) => setState(stateFrom(data)))
            .catch((err: unknown) => {
                const message = err instanceof Error ? err.message : String(err);
                setState((s) => ({ ...s, loading: false, error: message }));
            });
    }, [authLoading, user]);

    const bySpecName = useMemo(() => {
        return new Map(state.specs.map((s) => [s.name, s]));
    }, [state.specs]);

    return { ...state, bySpecName };
}
