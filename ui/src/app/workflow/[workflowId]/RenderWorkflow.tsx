import '@xyflow/react/dist/style.css';

import {
    Background,
    BackgroundVariant,
    Panel,
    ReactFlow,
} from "@xyflow/react";
import { BrushCleaning, Maximize2, Minus, Plus } from 'lucide-react';
import { useRouter, useSearchParams } from 'next/navigation';
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { toast } from 'sonner';

import { createWorkflowDraftApiV1WorkflowWorkflowIdCreateDraftPost, getWorkflowApiV1WorkflowFetchWorkflowIdGet, getWorkflowVersionsApiV1WorkflowWorkflowIdVersionsGet, listDocumentsApiV1KnowledgeBaseDocumentsGet, listRecordingsApiV1WorkflowRecordingsGet, listToolsApiV1ToolsGet } from '@/client';
import type { DocumentResponseSchema, RecordingResponseSchema, ToolResponse, WorkflowResponse, WorkflowVersionResponse } from '@/client/types.gen';
import { useNodeSpecs } from "@/components/flow/renderer";
import { FlowEdge, FlowNode, NodeType } from "@/components/flow/types";
import { HireExpertNudge } from "@/components/lead-forms/HireExpertNudge";
import { useWorkflowModelConnections } from "@/components/model-connections/useWorkflowModelOverride";
import { Button } from '@/components/ui/button';
import { Sheet, SheetContent } from '@/components/ui/sheet';
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/tooltip';
import { useAccess } from "@/context/AccessContext";
import { useOnboarding } from '@/context/OnboardingContext';
import { UnsavedChangesProvider, useUnsavedChangesContext } from '@/context/UnsavedChangesContext';
import { Perm } from "@/lib/access/permissions";
import { detailFromError } from '@/lib/apiError';
import { uiText } from "@/lib/uiText";
import { WorkflowConfigurations } from '@/types/workflow-configurations';

import AddNodePanel from "../../../components/flow/AddNodePanel";
import CustomEdge from "../../../components/flow/edges/CustomEdge";
import { GenericNode } from "../../../components/flow/nodes/GenericNode";
import { EditorSetup, type EditorView, isEditorView } from './components/EditorSetup';
import { PhoneCallDialog } from './components/PhoneCallDialog';
import { VersionHistoryPanel } from './components/VersionHistoryPanel';
import type { WorkflowRuntimeNodeTransition } from './components/workflow-tester/types';
import { WorkflowEditorHeader } from "./components/WorkflowEditorHeader";
import { WorkflowTesterPanel } from './components/WorkflowTesterPanel';
import { WorkflowVersionDiffDialog } from './components/WorkflowVersionDiffDialog';
import { WorkflowProvider } from "./contexts/WorkflowContext";
import { useWorkflowState } from "./hooks/useWorkflowState";
import { useWorkflowStore } from './stores/workflowStore';
import { applyLayoutPositions, layoutNodes } from './utils/layoutNodes';
import { draftForReview, type PublishDraft } from './utils/publishReview';

const edgeTypes = {
    custom: CustomEdge,
};

const VERSIONS_PAGE_SIZE = 10;

interface RenderWorkflowProps {
    initialWorkflowName: string;
    workflowId: number;
    workflowUuid?: string;
    initialTotalRuns?: number | null;
    openTesterOnLoad?: boolean;
    initialFlow?: {
        nodes: FlowNode[];
        edges: FlowEdge[];
        viewport: {
            x: number;
            y: number;
            zoom: number;
        };
    };
    initialTemplateContextVariables?: Record<string, string>;
    initialWorkflowConfigurations?: WorkflowConfigurations;
    initialDraft?: PublishDraft;
    initialVersionNumber?: number | null;
    initialVersionStatus?: string | null;
    initialSelectedVersion?: WorkflowVersionResponse;
    // How the agent was first created (builder | template | blank | unknown),
    // for analytics attribution on manual editor/test actions. Immutable.
    initialCreatedVia?: string | null;
    user: { id: string; email?: string };
}

// The settings views register unsaved edits with this provider, so leaving
// them, whether by switching view, picking a version from History, or
// navigating away, asks first.
function RenderWorkflow(props: RenderWorkflowProps) {
    return (
        <UnsavedChangesProvider>
            <WorkflowEditor {...props} />
        </UnsavedChangesProvider>
    );
}

function WorkflowEditor({
    initialWorkflowName,
    workflowId,
    workflowUuid,
    initialTotalRuns,
    openTesterOnLoad = false,
    initialFlow,
    initialTemplateContextVariables,
    initialWorkflowConfigurations,
    initialVersionNumber,
    initialDraft,
    initialVersionStatus,
    initialSelectedVersion,
    initialCreatedVia,
    user,
}: RenderWorkflowProps) {
    const router = useRouter();
    const searchParams = useSearchParams();
    const { confirmNavigate } = useUnsavedChangesContext();
    const { specs } = useNodeSpecs();
    const { hasCompletedAction } = useOnboarding();
    const [isPhoneCallDialogOpen, setIsPhoneCallDialogOpen] = useState(false);
    const [isVersionPanelOpen, setIsVersionPanelOpen] = useState(false);
    const [isTesterRailOpen, setIsTesterRailOpen] = useState(true);
    const [isTesterSheetOpen, setIsTesterSheetOpen] = useState(false);
    const [isDesktopViewport, setIsDesktopViewport] = useState(false);
    const [versions, setVersions] = useState<WorkflowVersionResponse[]>([]);
    const [versionsLoading, setVersionsLoading] = useState(false);
    const [versionsLoadingMore, setVersionsLoadingMore] = useState(false);
    const [versionsHasMore, setVersionsHasMore] = useState(false);
    const [activeVersionId, setActiveVersionId] = useState<number | null>(initialSelectedVersion?.id ?? null);
    const [comparingVersionId, setComparingVersionId] = useState<number | null>(null);
    const [versionDiffPair, setVersionDiffPair] = useState<{
        previousVersion: WorkflowVersionResponse;
        selectedVersion: WorkflowVersionResponse;
    } | null>(null);
    const hasAutoOpenedTester = useRef(false);
    // Version info that updates immediately from the GET/save/publish responses.
    const [savedDraft, setSavedDraft] = useState(initialDraft);
    const [currentVersionNumber, setCurrentVersionNumber] = useState<number | null>(initialVersionNumber ?? null);
    const [currentVersionStatus, setCurrentVersionStatus] = useState<string | null>(initialVersionStatus ?? null);
    // What the editor body shows. It lives in the URL (`?view=`) so a refresh
    // or a shared link lands on the same view. Every view is spelled out,
    // the canvas included: a URL without a view, or with an unknown one, is
    // rewritten to `?view=canvas`.
    const viewParam = searchParams.get('view');
    const editorView: EditorView = isEditorView(viewParam) ? viewParam : 'canvas';
    const setEditorView = useCallback((view: EditorView) => {
        const query = new URLSearchParams(searchParams.toString());
        query.set('view', view);
        router.replace(`/workflow/${workflowId}?${query.toString()}`, { scroll: false });
    }, [router, searchParams, workflowId]);
    useEffect(() => {
        if (!isEditorView(viewParam)) setEditorView('canvas');
    }, [viewParam, setEditorView]);
    const versionsFetched = useRef(false);
    const historyRequest = useRef(0);
    // The version bookkeeping for settings saves lives below, after the
    // version fetcher it needs; the state hook reaches it through this ref.
    const applySavedVersionRef = useRef<(version: WorkflowResponse) => void>(() => undefined);
    const onVersionSaved = useCallback((version: WorkflowResponse) => applySavedVersionRef.current(version), []);
    // A model edit waiting to save or still saving: publishing or testing now
    // would use the previous settings.
    const [settingsSaving, setSettingsSaving] = useState(false);
    const [builderBusy, setBuilderBusy] = useState(false);
    // A member whose role cannot edit agents gets the canvas read-only. The
    // API refuses their saves regardless; this keeps the editor from offering
    // changes that cannot be kept.
    const { can } = useAccess();
    const canEdit = can(Perm.WORKFLOWS_WRITE);
    const canRun = can(Perm.CALLS_CREATE);
    const [documents, setDocuments] = useState<DocumentResponseSchema[] | undefined>(undefined);
    const [tools, setTools] = useState<ToolResponse[] | undefined>(undefined);
    const [recordings, setRecordings] = useState<RecordingResponseSchema[]>([]);
    const [activeRuntimeNodeId, setActiveRuntimeNodeId] = useState<string | null>(null);

    const {
        rfInstance,
        nodes,
        edges,
        isAddNodePanelOpen,
        workflowName,
        isDirty,
        workflowValidationErrors,
        templateContextVariables,
        setNodes,
        setEdges,
        setIsDirty,
        setIsAddNodePanelOpen,
        handleNodeSelect,
        saveWorkflow,
        workflowConfigurations,
        workflowConfigurationDefaults,
        workflowConfigurationDefaultsLoaded,
        saveWorkflowConfigurations,
        saveTemplateContextVariables,
        defaultCallDispositions,
        defaultAnswerClassifierPrompt,
        textChatInactivityTimeoutConstraints,
        widgetTextDefaults,
        dictionary,
        saveDictionary,
        loadSaved,
        onConnect,
        onEdgesChange,
        onNodesChange,
        onDelete,
    } = useWorkflowState({
        initialWorkflowName,
        workflowId,
        initialFlow,
        initialTemplateContextVariables,
        initialWorkflowConfigurations,
        createdVia: initialCreatedVia,
        user,
        onVersionSaved,
        editingDisabled: builderBusy,
    });

    // Single generic component for every node type. Seed with core node types
    // so the initial render is stable before specs load, then merge in any
    // spec-defined or already-present node types so plugin integrations like
    // Tuner render without extra React registrations.
    const nodeTypes = useMemo(() => {
        const typeNames = new Set<string>([
            ...Object.values(NodeType),
            ...specs.map((spec) => spec.name),
            ...nodes.map((node) => node.type),
            ...(initialFlow?.nodes ?? []).map((node) => node.type),
        ]);
        return Object.fromEntries(
            Array.from(typeNames).map((typeName) => [typeName, GenericNode]),
        );
    }, [initialFlow?.nodes, nodes, specs]);

    // Derive hasDraft from the current version status
    const hasDraft = currentVersionStatus === "draft";

    // Fetch the first page of workflow versions, optionally forcing a refresh.
    // Pagination keeps the panel snappy when a workflow has accumulated a long
    // history — `workflow_json` is shipped per row, so loading hundreds at once
    // is expensive on the wire.
    const fetchVersions = useCallback(async (
        force = false,
        preserveActiveVersion = false,
    ) => {
        if (versionsFetched.current && !force) return;
        const request = ++historyRequest.current;
        setVersionsLoading(true);
        try {
            const response = await getWorkflowVersionsApiV1WorkflowWorkflowIdVersionsGet({
                path: { workflow_id: workflowId },
                // Fetch one extra row so `hasMore` is exact. This also lets the
                // history panel reliably hide Compare on v1.
                query: { limit: VERSIONS_PAGE_SIZE + 1, offset: 0 },
            });
            if (request !== historyRequest.current) return;
            if (response.error) {
                toast.error(detailFromError(response.error, uiText("Failed to load version history")));
                return;
            }
            const data = response.data;
            if (data) {
                const page = data.slice(0, VERSIONS_PAGE_SIZE);
                setVersions(page);
                setVersionsHasMore(data.length > VERSIONS_PAGE_SIZE);
                // Set active version to draft if exists, else published.
                // Both live on the newest page so the first fetch always sees them.
                const current = page.find((v) => v.status === "draft") ?? page.find((v) => v.status === "published");
                if (current) {
                    setActiveVersionId((existingActiveVersionId) => (
                        preserveActiveVersion && existingActiveVersionId !== null
                            ? existingActiveVersionId
                            : current.id
                    ));
                    setSavedDraft(current.status === "draft" ? current : undefined);
                    setCurrentVersionNumber(current.version_number);
                    setCurrentVersionStatus(current.status);
                }
                versionsFetched.current = true;
            }
        } catch {
            if (request === historyRequest.current) toast.error(uiText("Failed to load version history"));
        } finally {
            if (request === historyRequest.current) setVersionsLoading(false);
        }
    }, [workflowId]);

    const handleLoadMoreVersions = useCallback(async () => {
        if (versionsLoadingMore || !versionsHasMore) return;
        const request = historyRequest.current;
        setVersionsLoadingMore(true);
        try {
            const response = await getWorkflowVersionsApiV1WorkflowWorkflowIdVersionsGet({
                path: { workflow_id: workflowId },
                query: { limit: VERSIONS_PAGE_SIZE + 1, offset: versions.length },
            });
            if (request !== historyRequest.current) return;
            if (response.error) {
                toast.error(detailFromError(response.error, uiText("Failed to load more versions")));
                return;
            }
            const data = response.data;
            if (data) {
                setVersions((prev) => [...prev, ...data.slice(0, VERSIONS_PAGE_SIZE)]);
                setVersionsHasMore(data.length > VERSIONS_PAGE_SIZE);
            }
        } finally {
            setVersionsLoadingMore(false);
        }
    }, [workflowId, versions.length, versionsLoadingMore, versionsHasMore]);

    const handleOpenVersionPanel = useCallback(() => {
        setIsVersionPanelOpen(true);
        void fetchVersions(false, true);
    }, [fetchVersions]);

    const handleCompareVersion = useCallback(async (version: WorkflowVersionResponse) => {
        if (comparingVersionId !== null) return;

        const selectedIndex = versions.findIndex((candidate) => candidate.id === version.id);
        if (selectedIndex < 0) {
            toast.error(uiText("That workflow version is no longer in the history list"));
            return;
        }

        setComparingVersionId(version.id);
        try {
            // Fetch the selected row and the row immediately below it afresh.
            // The offset also handles comparisons that cross a pagination boundary.
            const response = await getWorkflowVersionsApiV1WorkflowWorkflowIdVersionsGet({
                path: { workflow_id: workflowId },
                query: { limit: 2, offset: selectedIndex },
            });
            if (response.error) {
                toast.error(detailFromError(response.error, uiText("Failed to compare workflow versions")));
                return;
            }

            const pair = response.data;
            const selectedVersion = pair?.[0];
            const previousVersion = pair?.[1];

            // A new draft may have been inserted since the panel opened, shifting
            // every offset. Refresh instead of showing a mismatched comparison.
            if (!selectedVersion || selectedVersion.id !== version.id) {
                await fetchVersions(true, true);
                toast.error(uiText("Version history changed. Please try the comparison again."));
                return;
            }
            if (
                !previousVersion ||
                previousVersion.version_number >= selectedVersion.version_number
            ) {
                toast.error(`v${selectedVersion.version_number} has no previous version`);
                return;
            }

            // Keep the panel's cached copies in sync with the fresh pair so they
            // remain current when the dialog closes and history reopens.
            setVersions((currentVersions) => currentVersions.map((currentVersion) => (
                pair?.find((freshVersion) => freshVersion.id === currentVersion.id)
                ?? currentVersion
            )));
            setVersionDiffPair({ previousVersion, selectedVersion });
            setIsVersionPanelOpen(false);
        } catch {
            toast.error(uiText("Failed to compare workflow versions"));
        } finally {
            setComparingVersionId(null);
        }
    }, [comparingVersionId, fetchVersions, versions, workflowId]);

    const handleVersionDiffOpenChange = useCallback((open: boolean) => {
        if (open) return;
        setVersionDiffPair(null);
        setIsVersionPanelOpen(true);
    }, []);

    const navigateToVersion = useCallback((version: number | null) => {
        const query = new URLSearchParams(searchParams.toString());
        if (version === null) query.delete('version');
        else query.set('version', String(version));
        const suffix = query.toString();
        router.push(`/workflow/${workflowId}${suffix ? `?${suffix}` : ''}`, { scroll: false });
        setIsVersionPanelOpen(false);
    }, [router, searchParams, workflowId]);

    const handleSelectVersion = useCallback((version: WorkflowVersionResponse) => {
        const isCurrentVersion = version.status === 'draft'
            || (version.status === 'published' && !hasDraft);
        // Opening a version remounts the editor, so unsaved settings would be lost.
        confirmNavigate(() => navigateToVersion(isCurrentVersion ? null : version.version_number));
    }, [confirmNavigate, hasDraft, navigateToVersion]);

    // Determine if we are viewing a historical (non-current) version.
    // The "current" version is the draft if one exists, otherwise the published version.
    // Anything else (archived, or published while a draft exists) is historical.
    const isViewingHistoricalVersion = useMemo(() => {
        // Explicit version links open a saved snapshot, including the latest release.
        if (initialSelectedVersion?.id === activeVersionId) return true;
        if (!activeVersionId || versions.length === 0) return false;
        const activeVersion = versions.find((v) => v.id === activeVersionId);
        if (!activeVersion) return false;
        if (activeVersion.status === "draft") return false;
        if (activeVersion.status === "published" && !hasDraft) return false;
        return true;
    }, [activeVersionId, versions, hasDraft, initialSelectedVersion]);

    const modelConnections = useWorkflowModelConnections(
        workflowConfigurations,
        !isViewingHistoricalVersion && (canEdit || (hasDraft && can(Perm.WORKFLOWS_PUBLISH))),
    );
    const { catalog, connections, loading: loadingModels, error: modelError, reload: reloadModels } = modelConnections;
    const reviewModels = useMemo(() => ({
        catalog, connections, loading: loadingModels, error: modelError, reload: reloadModels,
    }), [catalog, connections, loadingModels, modelError, reloadModels]);

    useEffect(() => {
        if (!isViewingHistoricalVersion) {
            return;
        }
        setActiveRuntimeNodeId(null);
    }, [isViewingHistoricalVersion]);

    // Return to the draft version, creating one from published if needed
    const handleBackToDraft = useCallback(async () => {
        if (initialSelectedVersion) {
            navigateToVersion(null);
            return;
        }
        const existingDraft = versions.find((v) => v.status === "draft");
        if (existingDraft) {
            handleSelectVersion(existingDraft);
            return;
        }

        // No draft exists — ask the backend to create one from published
        const response = await createWorkflowDraftApiV1WorkflowWorkflowIdCreateDraftPost({
            path: { workflow_id: workflowId },
        });
        const draft = response.data;
        if (draft) {
            setSavedDraft(draft);
            setCurrentVersionNumber(draft.version_number);
            setCurrentVersionStatus(draft.status);
            // Load draft nodes/edges via the Zustand store (same approach as handleSelectVersion)
            const flowNodes = (draft.workflow_json?.nodes ?? []) as FlowNode[];
            const flowEdges = (draft.workflow_json?.edges ?? []) as FlowEdge[];
            setNodes(flowNodes);
            setEdges(flowEdges);
            setActiveVersionId(draft.id);
            setIsDirty(false);
            // Refresh the version list so the new draft appears
            fetchVersions(true);
        }
    }, [versions, handleSelectVersion, workflowId, setNodes, setEdges, setIsDirty, fetchVersions, initialSelectedVersion, navigateToVersion]);

    // The save/publish response supersedes any in-flight history read. Drop
    // the old selection so the newly-created draft stays editable. Reload the
    // full list only if it's visible, never on every model autosave.
    const invalidateHistory = useCallback(() => {
        ++historyRequest.current;
        versionsFetched.current = false;
        setActiveVersionId(null);
        setVersionsLoading(false);
        if (isVersionPanelOpen) void fetchVersions(true);
    }, [fetchVersions, isVersionPanelOpen]);

    const handlePublished = useCallback(() => {
        setSavedDraft(undefined);
        setCurrentVersionStatus("published");
        invalidateHistory();
    }, [invalidateHistory]);

    const applySavedVersion = useCallback((version: WorkflowResponse) => {
        setSavedDraft(draftForReview(version));
        if (version.version_number != null) setCurrentVersionNumber(version.version_number);
        if (version.version_status) setCurrentVersionStatus(version.version_status);
        invalidateHistory();
    }, [invalidateHistory]);
    applySavedVersionRef.current = applySavedVersion;

    const refreshTools = useCallback(async () => {
        try {
            const response = await listToolsApiV1ToolsGet({});
            if (response.error) throw new Error(detailFromError(response.error, uiText("Could not refresh tools.")));
            if (!response.data) throw new Error(uiText("Could not load tools."));
            setTools(response.data);
        } catch (error) {
            // A catalog failure must not prevent loading the saved workflow
            // or discard its tool bindings.
            console.error('Failed to refresh tools:', error);
            toast.error(uiText("Could not refresh tools. Reload to try again."));
        }
    }, []);

    const handleBuilderSaved = useCallback(async () => {
        const response = await getWorkflowApiV1WorkflowFetchWorkflowIdGet({ path: { workflow_id: workflowId } });
        if (response.error) throw new Error(detailFromError(response.error, uiText("Draft saved, but the canvas could not be refreshed. Reload to try again.")));
        if (!response.data) throw new Error(uiText("Draft saved, but the workflow could not be loaded."));
        await refreshTools();
        setNodes((response.data.workflow_definition.nodes ?? []) as FlowNode[]);
        setEdges((response.data.workflow_definition.edges ?? []) as FlowEdge[]);
        loadSaved(response.data);
        setIsDirty(false);
        applySavedVersion(response.data);
        toast.success(uiText("Agent updated"));
    }, [workflowId, setNodes, setEdges, loadSaved, setIsDirty, applySavedVersion, refreshTools]);

    // Compute version label for the header.
    // Uses currentVersionNumber/Status which update immediately from save responses,
    // falling back to the versions list for history navigation.
    const activeVersionLabel = useMemo(() => {
        // When viewing a version from the history panel, use the versions list
        if (activeVersionId) {
            const v = versions.find((ver) => ver.id === activeVersionId)
                ?? (initialSelectedVersion?.id === activeVersionId ? initialSelectedVersion : undefined);
            if (v) {
                const statusSuffix = v.status === "draft" ? " (Draft)" : v.status === "published" ? " (Published)" : "";
                return `v${v.version_number}${statusSuffix}`;
            }
        }
        // Otherwise use the immediately-available version info from save responses
        if (currentVersionNumber != null) {
            const statusSuffix = currentVersionStatus === "draft" ? " (Draft)" : currentVersionStatus === "published" ? " (Published)" : "";
            return `v${currentVersionNumber}${statusSuffix}`;
        }
        return undefined;
    }, [activeVersionId, versions, currentVersionNumber, currentVersionStatus, initialSelectedVersion]);

    const testerDisabledReason = useMemo(() => {
        if (!canRun) {
            return uiText("Your role in this workspace does not allow starting test calls.");
        }
        if (builderBusy) {
            return uiText("Wait for the builder to finish updating your agent.");
        }
        if (isViewingHistoricalVersion) {
            return uiText("Return to the draft before starting a new test session.");
        }
        if (isDirty) {
            return uiText("Save the latest draft before testing so the session uses the workflow you are looking at.");
        }
        if (settingsSaving) {
            return uiText("Wait for the model settings to finish saving so the session uses them.");
        }
        if (workflowValidationErrors.length > 0) {
            return uiText("Resolve the current validation errors before starting another test.");
        }
        return null;
    }, [builderBusy, canRun, isDirty, isViewingHistoricalVersion, settingsSaving, workflowValidationErrors.length]);

    const handleOpenTester = useCallback(() => {
        if (window.innerWidth >= 1280) {
            setIsTesterRailOpen(true);
            return;
        }
        setIsTesterSheetOpen(true);
    }, []);

    const shouldShowWebCallOnboarding = useMemo(() => {
        return (initialTotalRuns ?? 0) === 0 && !hasCompletedAction('web_call_started');
    }, [hasCompletedAction, initialTotalRuns]);

    useEffect(() => {
        const syncViewport = () => {
            setIsDesktopViewport(window.innerWidth >= 1280);
        };

        syncViewport();
        window.addEventListener('resize', syncViewport);
        return () => window.removeEventListener('resize', syncViewport);
    }, []);

    useEffect(() => {
        if (hasAutoOpenedTester.current || !openTesterOnLoad || !shouldShowWebCallOnboarding || testerDisabledReason) {
            return;
        }

        handleOpenTester();
        hasAutoOpenedTester.current = true;
    }, [handleOpenTester, openTesterOnLoad, shouldShowWebCallOnboarding, testerDisabledReason]);

    // Fetch documents, tools, and recordings once for the entire workflow
    useEffect(() => {
        const fetchData = async () => {
            try {
                // Fetch documents
                const documentsResponse = await listDocumentsApiV1KnowledgeBaseDocumentsGet({
                    query: { limit: 100 },
                });
                if (documentsResponse.data) {
                    setDocuments(documentsResponse.data.documents);
                }

                // Fetch tools
                await refreshTools();

                // Fetch org-level recordings
                try {
                    const recordingsResponse = await listRecordingsApiV1WorkflowRecordingsGet({
                        query: {},
                    });
                    if (recordingsResponse.data) {
                        setRecordings(recordingsResponse.data.recordings);
                    }
                } catch {
                    // Recordings API may not be available yet; silently ignore
                }
            } catch (error) {
                console.error('Failed to fetch documents and tools:', error);
            }
        };

        fetchData();
    }, [workflowId, refreshTools]);

    // Memoize defaultEdgeOptions to prevent unnecessary re-renders
    const defaultEdgeOptions = useMemo(() => ({
        animated: true,
        type: "custom"
    }), []);

    const displayNodes = useMemo(
        () =>
            nodes.map((node) =>
                node.id === activeRuntimeNodeId
                    ? {
                          ...node,
                          data: {
                              ...node.data,
                              runtime_active: true,
                          },
                      }
                    : node,
            ),
        [activeRuntimeNodeId, nodes],
    );

    const handleRuntimeNodeTransition = useCallback(
        (transition: WorkflowRuntimeNodeTransition) => {
            const nodeId = transition.nodeId;
            const instance = rfInstance.current;
            if (!nodeId || !instance) {
                return;
            }

            setActiveRuntimeNodeId(nodeId);

            if (!instance.viewportInitialized) {
                return;
            }

            void instance.fitView({
                nodes: [{ id: nodeId }],
                duration: 350,
                padding: 0.45,
                maxZoom: 0.9,
            });
        },
        [rfInstance],
    );

    // Guard saveWorkflow so it's a no-op when viewing a historical version.
    // This is the single safety net that covers every save path: header button,
    // Cmd+S, node edit dialogs, stale doc/tool cleanup, etc.
    // Uses the save response to immediately update version label and hasDraft.
    const guardedSaveWorkflow = useCallback(async (updateWorkflowDefinition?: boolean) => {
        if (isViewingHistoricalVersion || builderBusy || !canEdit) return;
        await saveWorkflow(updateWorkflowDefinition);
    }, [saveWorkflow, isViewingHistoricalVersion, builderBusy, canEdit]);

    const renameWorkflow = useCallback(async (newName: string) => {
        // The header doesn't render the pencil until the page has mounted with
        // initial data, so workflowConfigurations is non-null by the time this
        // runs. Throw rather than silently sending fallback workflow configurations,
        // which would overwrite the saved server-side config.
        if (!workflowConfigurations) {
            throw new Error(uiText("Workflow configurations not loaded"));
        }
        await saveWorkflowConfigurations(workflowConfigurations, newName);
    }, [saveWorkflowConfigurations, workflowConfigurations]);

    const updateTool = useCallback(
        (toolUuid: string, updater: (tool: ToolResponse) => ToolResponse) => {
            setTools((prev) =>
                prev?.map((tool) =>
                    tool.tool_uuid === toolUuid ? updater(tool) : tool,
                ),
            );
        },
        [],
    );

    // Memoize the context value to prevent unnecessary re-renders
    const workflowContextValue = useMemo(() => ({
        saveWorkflow: guardedSaveWorkflow,
        documents,
        tools,
        updateTool,
        recordings,
        readOnly: isViewingHistoricalVersion || builderBusy || !canEdit,
    }), [
        guardedSaveWorkflow,
        documents,
        tools,
        updateTool,
        recordings,
        isViewingHistoricalVersion,
        builderBusy,
        canEdit,
    ]);

    return (
        <WorkflowProvider value={workflowContextValue}>
            <div className="flex h-screen min-w-0 flex-col">
                <HireExpertNudge workflowId={workflowId} />
                {/* New Workflow Editor Header */}
                <WorkflowEditorHeader
                    workflowName={workflowName}
                    isDirty={isDirty}
                    workflowValidationErrors={workflowValidationErrors}
                    rfInstance={rfInstance}
                    workflowId={workflowId}
                    workflowUuid={workflowUuid}
                    saveWorkflow={guardedSaveWorkflow}
                    user={user}
                    onPhoneCallClick={() => setIsPhoneCallDialogOpen(true)}
                    onTestAgentClick={handleOpenTester}
                    onHistoryClick={handleOpenVersionPanel}
                    activeVersionLabel={activeVersionLabel}
                    isViewingHistoricalVersion={isViewingHistoricalVersion}
                    onBackToDraft={handleBackToDraft}
                    draft={hasDraft ? savedDraft : undefined}
                    configurationDefaults={workflowConfigurationDefaults}
                    defaultsLoading={!workflowConfigurationDefaultsLoaded}
                    modelConnections={reviewModels}
                    onEditModels={() => setEditorView("model")}
                    savingSettings={settingsSaving || builderBusy}
                    showSave={editorView !== 'builder' || isDirty}
                    onPublished={handlePublished}
                    renameWorkflow={renameWorkflow}
                />

                {/* Workflow Canvas */}
                <div className="flex-1 min-h-0">
                    <div className="flex h-full min-w-0">
                        <div className="relative min-w-0 flex-1">
                            <div className="h-full" inert={builderBusy}>
                            <ReactFlow
                                key={activeVersionId ?? 'current'}
                                nodes={displayNodes}
                                edges={edges}
                                onNodesChange={onNodesChange}
                                onEdgesChange={onEdgesChange}
                                onDelete={onDelete}
                                nodeTypes={nodeTypes}
                                edgeTypes={edgeTypes}
                                onConnect={isViewingHistoricalVersion || !canEdit ? undefined : onConnect}
                                minZoom={0.2}
                                onInit={(instance) => {
                                    rfInstance.current = instance;
                                    // Center the workflow on load
                                    setTimeout(() => {
                                        instance.fitView({ padding: 0.2, duration: 200, maxZoom: 0.75 });
                                    }, 0);
                                }}
                                defaultEdgeOptions={defaultEdgeOptions}
                                defaultViewport={initialFlow?.viewport}
                                nodesDraggable={!isViewingHistoricalVersion && !builderBusy && canEdit}
                                nodesConnectable={!isViewingHistoricalVersion && !builderBusy && canEdit}
                                edgesReconnectable={!isViewingHistoricalVersion && !builderBusy && canEdit}
                                zoomOnDoubleClick={false}
                                deleteKeyCode={isViewingHistoricalVersion || builderBusy || !canEdit ? null : "Backspace"}
                            >
                                <Background
                                    variant={BackgroundVariant.Dots}
                                    gap={16}
                                    size={1}
                                    color="#94a3b8"
                                />

                                {/* Top-right controls (hidden when viewing history or read-only) */}
                                {!isViewingHistoricalVersion && canEdit && (
                                    <Panel position="top-right">
                                        <TooltipProvider>
                                            <div className="flex flex-col gap-2">
                                                <Tooltip>
                                                    <TooltipTrigger asChild>
                                                        <Button
                                                            variant="default"
                                                            size="icon"
                                                            onClick={() => setIsAddNodePanelOpen(true)}
                                                            className="shadow-md hover:shadow-lg"
                                                        >
                                                            <Plus className="h-4 w-4" />
                                                        </Button>
                                                    </TooltipTrigger>
                                                    <TooltipContent side="left">
                                                        <p>{uiText("Add node")}</p>
                                                    </TooltipContent>
                                                </Tooltip>
                                            </div>
                                        </TooltipProvider>
                                    </Panel>
                                )}
                            </ReactFlow>
                            </div>

                            {/* Bottom-left controls - horizontal layout with custom buttons */}
                            <div className="absolute bottom-12 left-8 z-10 flex gap-2">
                                <TooltipProvider>
                                    <Tooltip>
                                        <TooltipTrigger asChild>
                                            <Button
                                                variant="outline"
                                                size="icon"
                                                onClick={() => rfInstance.current?.zoomIn()}
                                                className="bg-white shadow-sm hover:shadow-md h-8 w-8"
                                            >
                                                <Plus className="h-4 w-4" />
                                            </Button>
                                        </TooltipTrigger>
                                        <TooltipContent side="top">
                                            <p>{uiText("Zoom in")}</p>
                                        </TooltipContent>
                                    </Tooltip>

                                    <Tooltip>
                                        <TooltipTrigger asChild>
                                            <Button
                                                variant="outline"
                                                size="icon"
                                                onClick={() => rfInstance.current?.zoomOut()}
                                                className="bg-white shadow-sm hover:shadow-md h-8 w-8"
                                            >
                                                <Minus className="h-4 w-4" />
                                            </Button>
                                        </TooltipTrigger>
                                        <TooltipContent side="top">
                                            <p>{uiText("Zoom out")}</p>
                                        </TooltipContent>
                                    </Tooltip>

                                    <Tooltip>
                                        <TooltipTrigger asChild>
                                            <Button
                                                variant="outline"
                                                size="icon"
                                                onClick={() => rfInstance.current?.fitView()}
                                                className="bg-white shadow-sm hover:shadow-md h-8 w-8"
                                            >
                                                <Maximize2 className="h-4 w-4" />
                                            </Button>
                                        </TooltipTrigger>
                                        <TooltipContent side="top">
                                            <p>{uiText("Fit view")}</p>
                                        </TooltipContent>
                                    </Tooltip>

                                    {!isViewingHistoricalVersion && canEdit && (
                                        <Tooltip>
                                            <TooltipTrigger asChild>
                                                <Button
                                                    variant="outline"
                                                    size="icon"
                                                    disabled={builderBusy}
                                                    onClick={() => {
                                                        void layoutNodes(nodes, edges, 'TB', rfInstance)
                                                            .then((positioned) => {
                                                                if (positioned === nodes) return;
                                                                setNodes(applyLayoutPositions(useWorkflowStore.getState().nodes, positioned));
                                                                setIsDirty(true);
                                                            })
                                                            .catch((err: unknown) => {
                                                                toast.error(err instanceof Error ? err.message : uiText("Could not tidy up the canvas."));
                                                            });
                                                    }}
                                                    className="bg-white shadow-sm hover:shadow-md h-8 w-8"
                                                >
                                                    <BrushCleaning className="h-4 w-4" />
                                                </Button>
                                            </TooltipTrigger>
                                            <TooltipContent side="top">
                                                <p>{uiText("Tidy Up")}</p>
                                            </TooltipContent>
                                        </Tooltip>
                                    )}
                                </TooltipProvider>
                            </div>

                            {/* Editor views cover the canvas while keeping it mounted. */}
                            {!isViewingHistoricalVersion && canEdit && (
                                <EditorSetup
                                    modelConnections={modelConnections}
                                    view={editorView}
                                    onViewChange={setEditorView}
                                    onSavingChange={setSettingsSaving}
                                    workflowId={workflowId}
                                    workflowName={workflowName}
                                    workflowUuid={workflowUuid}
                                    builderDisabled={isDirty || settingsSaving}
                                    builderBusy={builderBusy}
                                    onBuilderSaved={handleBuilderSaved}
                                    onBuilderBusyChange={setBuilderBusy}
                                    nodes={nodes}
                                    workflowConfigurations={workflowConfigurations}
                                    defaultCallDispositions={defaultCallDispositions}
                                    defaultAnswerClassifierPrompt={defaultAnswerClassifierPrompt}
                                    textChatInactivityTimeoutConstraints={textChatInactivityTimeoutConstraints}
                                    widgetTextDefaults={widgetTextDefaults}
                                    templateContextVariables={templateContextVariables}
                                    dictionary={dictionary}
                                    saveWorkflowConfigurations={saveWorkflowConfigurations}
                                    saveTemplateContextVariables={saveTemplateContextVariables}
                                    saveDictionary={saveDictionary}
                                />
                            )}
                        </div>

                        {isTesterRailOpen && (
                            <aside className="hidden h-full w-[400px] shrink-0 border-l border-border xl:block">
                                <WorkflowTesterPanel
                                    workflowId={workflowId}
                                    initialContextVariables={templateContextVariables}
                                    disabled={testerDisabledReason !== null}
                                    disabledReason={testerDisabledReason}
                                    showWebCallOnboarding={shouldShowWebCallOnboarding}
                                    workflowOrigin={initialCreatedVia ?? undefined}
                                    isVisible={isDesktopViewport}
                                    onClose={() => setIsTesterRailOpen(false)}
                                    onRuntimeNodeTransition={handleRuntimeNodeTransition}
                                />
                            </aside>
                        )}
                    </div>

                    <Sheet open={isTesterSheetOpen} onOpenChange={setIsTesterSheetOpen}>
                        <SheetContent side="right" className="w-full max-w-none p-0 sm:max-w-xl xl:hidden">
                            <WorkflowTesterPanel
                                workflowId={workflowId}
                                initialContextVariables={templateContextVariables}
                                disabled={testerDisabledReason !== null}
                                disabledReason={testerDisabledReason}
                                showWebCallOnboarding={shouldShowWebCallOnboarding}
                                workflowOrigin={initialCreatedVia ?? undefined}
                                isVisible={isTesterSheetOpen}
                                onRuntimeNodeTransition={handleRuntimeNodeTransition}
                            />
                        </SheetContent>
                    </Sheet>
                </div>

                <AddNodePanel
                    isOpen={isAddNodePanelOpen}
                    onNodeSelect={handleNodeSelect}
                    onClose={() => setIsAddNodePanelOpen(false)}
                    nodes={nodes}
                />

                <VersionHistoryPanel
                    workflowId={workflowId}
                    isOpen={isVersionPanelOpen}
                    onClose={() => setIsVersionPanelOpen(false)}
                    versions={versions}
                    loading={versionsLoading}
                    activeVersionId={activeVersionId}
                    onSelectVersion={handleSelectVersion}
                    onCompareVersion={handleCompareVersion}
                    comparingVersionId={comparingVersionId}
                    hasMore={versionsHasMore}
                    loadingMore={versionsLoadingMore}
                    onLoadMore={handleLoadMoreVersions}
                    onVersionUpdated={(metadata) => setVersions((previous) => previous.map((version) => (
                        version.id === metadata.id ? { ...version, ...metadata } : version
                    )))}
                />

                {versionDiffPair && (
                    <WorkflowVersionDiffDialog
                        open
                        onOpenChange={handleVersionDiffOpenChange}
                        previousVersion={versionDiffPair.previousVersion}
                        selectedVersion={versionDiffPair.selectedVersion}
                    />
                )}

                <PhoneCallDialog
                    open={isPhoneCallDialogOpen}
                    onOpenChange={setIsPhoneCallDialogOpen}
                    workflowId={workflowId}
                    user={user}
                />
            </div>
        </WorkflowProvider>
    );
}

// Memoize the component to prevent unnecessary re-renders when parent re-renders
export default React.memo(RenderWorkflow, (prevProps, nextProps) => {
    // Only re-render if these specific props change
    return (
        prevProps.workflowId === nextProps.workflowId &&
        prevProps.initialWorkflowName === nextProps.initialWorkflowName &&
        prevProps.user.id === nextProps.user.id
        // Note: We intentionally don't compare initialFlow, initialTemplateContextVariables,
        // or initialWorkflowConfigurations because they're only used for initialization
    );
});
