"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import { getDefaultModelConfiguration, getModelConnectionCatalog, listNamedModelConfigurations, listProviderConnections } from "@/client/sdk.gen";
import { useOrgConfig } from "@/context/OrgConfigContext";
import { detailFromError } from "@/lib/apiError";
import { useAuth } from "@/lib/auth";
import { uiText } from "@/lib/uiText";

import type { ModelConnectionCatalog, NamedModelConfiguration, ProviderConnection } from "./types";

export function useModelConnections({ includeArchived = false, includeLegacy = false, enabled = true }: {
    includeArchived?: boolean; includeLegacy?: boolean; enabled?: boolean;
} = {}) {
    const { user, loading: authLoading } = useAuth();
    const { orgContext, loading: organizationLoading, refreshConfig } = useOrgConfig();
    const [catalog, setCatalog] = useState<ModelConnectionCatalog | null>(null);
    const [connections, setConnections] = useState<ProviderConnection[]>([]);
    const [configurations, setConfigurations] = useState<NamedModelConfiguration[]>([]);
    const [defaultUuid, setDefaultUuid] = useState<string | null>(null);
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState<string | null>(null);
    const request = useRef(0);
    const organizationId = orgContext?.organization_id;
    const userId = user?.id;
    const waitingForContext = authLoading || organizationLoading;

    const reload = useCallback(async () => {
        // Organization-context requests also finish signup provisioning. Wait
        // for them so parallel catalog reads cannot capture a half-built setup.
        if (!enabled || waitingForContext) return;
        if (!userId || organizationId == null) {
            setLoading(false);
            setError(!userId ? uiText("Sign in to manage model configurations.") : uiText("Select an organization to manage model configurations."));
            return;
        }
        const currentRequest = ++request.current;
        setLoading(true);
        setError(null);
        try {
            const [catalogResult, connectionsResult, configurationsResult, defaultResult] = await Promise.all([
                getModelConnectionCatalog(),
                listProviderConnections({ query: { include_archived: includeArchived } }),
                includeLegacy ? listNamedModelConfigurations() : null,
                includeLegacy ? getDefaultModelConfiguration() : null,
            ]);
            if (currentRequest !== request.current) return;
            for (const response of [catalogResult, connectionsResult, configurationsResult, defaultResult]) {
                if (response?.error) throw new Error(detailFromError(response.error, uiText("Failed to load model configurations")));
            }
            if (!catalogResult.data || !connectionsResult.data || (includeLegacy && (!configurationsResult?.data || !defaultResult?.data))) throw new Error(uiText("Failed to load model configurations"));
            setCatalog(catalogResult.data as unknown as ModelConnectionCatalog);
            setConnections(connectionsResult.data as ProviderConnection[]);
            setConfigurations((configurationsResult?.data ?? []) as NamedModelConfiguration[]);
            setDefaultUuid(defaultResult?.data?.model_configuration_uuid ?? null);
        } catch (cause) {
            if (currentRequest === request.current) setError(cause instanceof Error ? cause.message : uiText("Failed to load model configurations"));
        } finally {
            if (currentRequest === request.current) setLoading(false);
        }
    }, [enabled, waitingForContext, userId, organizationId, includeArchived, includeLegacy]);

    useEffect(() => {
        // Keep the current catalog visible when refreshConfig toggles loading.
        // Only discard it when the user, organization, or archive filter changes.
        setCatalog(null);
        setConnections([]);
        setConfigurations([]);
        setDefaultUuid(null);
        setLoading(true);
        setError(null);
    }, [userId, organizationId, includeArchived]);

    useEffect(() => {
        void reload();
        return () => { request.current += 1; };
    }, [reload]);

    // A connection just created on the page, usable at once. Refetching
    // everything instead could fail and take an unsaved editor down with it.
    const addConnection = useCallback((connection: ProviderConnection) => {
        setConnections(previous => [...previous.filter(item => item.uuid !== connection.uuid), connection]);
    }, []);

    return {
        catalog, connections, configurations, defaultUuid, reload, addConnection,
        loading: enabled && (waitingForContext || loading),
        error: enabled && !waitingForContext ? error : null,
        ...(orgContext?.model_services?.config_source === "empty" && { onWorkspaceInitialized: refreshConfig }),
    };
}
