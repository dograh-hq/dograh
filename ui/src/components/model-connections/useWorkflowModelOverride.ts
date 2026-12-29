"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { uiText } from "@/lib/uiText";
import type { WorkflowConfigurations } from "@/types/workflow-configurations";

import { cleanConfiguration, emptyConfiguration } from "./configuration";
import type { ConfigurationSpec, ModeDrafts } from "./types";
import { useModelConnections } from "./useModelConnections";
import { customOverride, describeWorkflowModel, isInlineOverride, modelSetupIssue, summarizeConfiguration, withOverride } from "./workflowModelOverride";

const SAVE_DELAY_MS = 400;

/** The model form and the publish review share the same workspace catalog. */
export function useWorkflowModelConnections(configurations?: WorkflowConfigurations | null, enabled = true) {
    return useModelConnections({
        enabled,
        includeLegacy: configurations != null && !isInlineOverride(configurations.model_configuration_override),
    });
}

/** Both views edit the agent's own settings. Serialize and retry draft saves. */
export function useWorkflowModelOverride({ workflowName, workflowConfigurations, onSave, connections }: {
    workflowName: string;
    connections: ReturnType<typeof useWorkflowModelConnections>;
    workflowConfigurations: WorkflowConfigurations;
    onSave: (configurations: WorkflowConfigurations, workflowName: string) => Promise<void>;
}) {
    const { catalog, configurations, defaultUuid } = connections;
    const binding = useMemo(
        () => describeWorkflowModel(workflowConfigurations, { configurations, defaultUuid, connections: connections.connections }),
        [workflowConfigurations, configurations, defaultUuid, connections.connections],
    );
    // An edit the saved configurations do not reflect yet.
    const [pending, setPending] = useState<ConfigurationSpec | null>(null);
    // The picker unmounts on a trip to the canvas. Keep other modes in this
    // editor only, out of browser storage and the configuration sent to calls.
    const modeDrafts = useRef<ModeDrafts>({});
    const [saving, setSaving] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const latest = useRef<{ configurations: WorkflowConfigurations; workflowName: string; spec: ConfigurationSpec | null }>({
        configurations: workflowConfigurations, workflowName, spec: null,
    });
    const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
    const queue = useRef<Promise<unknown>>(Promise.resolve());
    const mounted = useRef(true);
    latest.current.configurations = workflowConfigurations;
    latest.current.workflowName = workflowName;

    const saved = binding.kind === "custom" ? binding.spec : binding.kind === "existing" ? binding.base.configuration : null;
    // A new, unconfigured agent has no saved voice. Suggestions stay local
    // until the owner explicitly chooses them or edits a service.
    const seed = useMemo(() => (catalog ? emptyConfiguration(catalog, connections.connections) : null), [catalog, connections.connections]);
    const configuration = pending ?? saved ?? seed;

    // Saves are serialized so a later edit can never be overtaken by an
    // earlier request's response. Resolves to whether the save succeeded.
    const persist = useCallback((next: WorkflowConfigurations): Promise<boolean> => {
        const run = async () => {
            if (mounted.current) { setSaving(true); setError(null); }
            try {
                await onSave(next, latest.current.workflowName);
                return true;
            } catch (cause) {
                if (mounted.current) setError(cause instanceof Error ? cause.message : uiText("Failed to save model settings"));
                return false;
            } finally {
                if (mounted.current) setSaving(false);
            }
        };
        const result = queue.current.then(run, run);
        queue.current = result;
        return result;
    }, [onSave]);

    const flush = useCallback(async () => {
        if (timer.current) { clearTimeout(timer.current); timer.current = null; }
        const spec = latest.current.spec;
        // An incomplete spec waits for the user; it is never sent.
        if (!spec || !catalog || modelSetupIssue(spec, catalog, connections.connections)) return;
        latest.current.spec = null;
        const cleaned = cleanConfiguration(spec, catalog, connections.connections);
        const ok = await persist(withOverride(latest.current.configurations, customOverride(cleaned, saved)));
        // A failed edit stays waiting: it is shown with the error, counts as
        // unsaved, and is retried on the next change or on leaving.
        if (!ok && latest.current.spec === null) latest.current.spec = spec;
    }, [catalog, connections.connections, persist, saved]);
    const flushRef = useRef(flush);
    flushRef.current = flush;

    const edit = useCallback((next: ConfigurationSpec) => {
        setPending(next);
        latest.current.spec = next;
        if (timer.current) clearTimeout(timer.current);
        timer.current = setTimeout(() => { void flushRef.current(); }, SAVE_DELAY_MS);
    }, []);

    /** Send a waiting edit now, for retrying after a failed save. */
    const retry = useCallback(() => { void flushRef.current(); }, []);

    // Leaving the editor must not lose an edit that is still waiting to save.
    useEffect(() => {
        const state = latest;
        const flushLatest = flushRef;
        mounted.current = true;
        return () => {
            mounted.current = false;
            if (state.current.spec) void flushLatest.current();
        };
    }, []);

    // The edited spec stays on screen until the saved configurations arrive,
    // unless another edit is already waiting to be saved.
    useEffect(() => { if (!latest.current.spec) setPending(null); }, [workflowConfigurations]);

    const setupIssue = configuration && catalog && modelSetupIssue(configuration, catalog, connections.connections);
    const incomplete = Boolean(setupIssue);
    const shown = incomplete || (!saved && !pending) ? null : configuration;
    return {
        binding,
        modeDrafts,
        configured: Boolean(saved),
        configuration,
        incomplete,
        setupIssue,
        /** A change has been made to the custom settings since they were last saved. */
        edited: pending !== null,
        /** An edit the autosave cannot finish by itself: a service still needs an account, or the last save failed. */
        dirty: pending !== null && (incomplete || error !== null),
        /** An edit is about to save or saving; what runs now would still use the previous settings. */
        pendingSave: saving || (pending !== null && !incomplete && error === null),
        summary: summarizeConfiguration(shown, connections.connections),
        edit,
        retry,
        saving,
        error,
        catalog,
        connections: connections.connections,
        loading: connections.loading,
        loadError: connections.error,
        reload: connections.reload,
        addConnection: connections.addConnection,
        onWorkspaceInitialized: connections.onWorkspaceInitialized,
    };
}

export type WorkflowModelOverride = ReturnType<typeof useWorkflowModelOverride>;
