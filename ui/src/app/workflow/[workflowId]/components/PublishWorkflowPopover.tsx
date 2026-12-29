"use client";

import { FileDiff, LoaderCircle, Rocket } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";

import { getWorkflowVersionsApiV1WorkflowWorkflowIdVersionsGet, publishWorkflowApiV1WorkflowWorkflowIdPublishPost } from "@/client/sdk.gen";
import type { WorkflowVersionResponse } from "@/client/types.gen";
import { useNodeSpecs } from "@/components/flow/renderer/useNodeSpecs";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { detailFromError } from "@/lib/apiError";
import { useAuth } from "@/lib/auth";
import { uiText } from "@/lib/uiText";
import type { WorkflowConfigurationDefaults } from "@/types/workflow-configurations";

import { buildPublishChanges, type PublishDraft, publishModelWarning, type ReviewModelConnections } from "../utils/publishReview";
import { PublishChanges } from "./PublishChanges";
import { VersionMetadataFields } from "./VersionMetadataFields";

interface PublishWorkflowPopoverProps {
    workflowId: number;
    draft: PublishDraft;
    configurationDefaults?: WorkflowConfigurationDefaults | null;
    defaultsLoading?: boolean;
    modelConnections?: ReviewModelConnections;
    onEditModels?: () => void;
    canPublish: boolean;
    reviewOnly?: boolean;
    onPublished: () => void;
}

// Remember only a revision that compared equal, so a reverted draft stays
// neutral on refresh. This hint affects styling only, never the review or POST.
function useUnchangedDraft(key: string, revision: PublishDraft["draft_revision"], unchanged: boolean | undefined) {
    const previouslyUnchanged = useMemo(() => {
        if (unchanged !== undefined || !revision) return false;
        try { return window.sessionStorage.getItem(key) === revision; }
        catch { return false; }
    }, [key, revision, unchanged]);

    useEffect(() => {
        if (unchanged === undefined || !revision) return;
        try {
            if (unchanged) window.sessionStorage.setItem(key, revision);
            else window.sessionStorage.removeItem(key);
        } catch { /* Storage can be disabled. The live comparison still works. */ }
    }, [key, revision, unchanged]);
    return unchanged ?? previouslyUnchanged;
}

export function PublishWorkflowPopover({ workflowId, draft, configurationDefaults, defaultsLoading, modelConnections, onEditModels, canPublish, reviewOnly, onPublished }: PublishWorkflowPopoverProps) {
    const { user, loading } = useAuth();
    const userId = user?.id;
    const { bySpecName, loading: specsLoading } = useNodeSpecs();
    const [open, setOpen] = useState(false);
    const [versionName, setVersionName] = useState("");
    const [description, setDescription] = useState("");
    const [publishing, setPublishing] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const [staleRevision, setStaleRevision] = useState<string | null>(null);
    const stale = !draft.draft_revision || draft.draft_revision === staleRevision;
    const [live, setLive] = useState<WorkflowVersionResponse | null>(null);
    const [loadError, setLoadError] = useState<string | null>(null);
    const [retry, setRetry] = useState(0);
    const submitting = useRef(false);
    const title = useRef<HTMLHeadingElement>(null);

    // One released snapshot per draft. Subsequent saves already include the
    // exact new draft, so model autosaves never re-fetch the version history.
    useEffect(() => {
        if (loading || !userId) return;
        const controller = new AbortController();
        setLoadError(null);
        setLive(null);
        const load = async () => {
            try {
                const response = await getWorkflowVersionsApiV1WorkflowWorkflowIdVersionsGet({
                    path: { workflow_id: workflowId },
                    query: { status: "published", limit: 1 },
                    signal: controller.signal,
                });
                if (controller.signal.aborted) return;
                const version = response.data?.[0];
                if (response.error || version?.status !== "published" || version.version_number >= draft.version_number) {
                    setLoadError(detailFromError(response.error, uiText("Could not find the live version for this draft.")));
                    return;
                }
                setLive(version);
            } catch {
                if (!controller.signal.aborted) setLoadError(uiText("Could not load the live version."));
            }
        };
        void load();
        return () => controller.abort();
    }, [workflowId, draft.version_number, loading, userId, retry]);

    // Don't flash a count based on raw settings while the model form loads.
    const needsModels = Boolean(draft.workflow_configurations?.model_configuration_override
        || live?.workflow_configurations?.model_configuration_override
        || configurationDefaults?.model_configuration_override);
    const modelError = needsModels && modelConnections?.error;
    const reviewError = loadError || modelError;
    const baseline = defaultsLoading || specsLoading || reviewError || (needsModels && modelConnections?.loading) ? null : live;
    const changes = useMemo(() => baseline ? buildPublishChanges(baseline, draft, configurationDefaults, bySpecName, modelConnections) : [],
        [draft, baseline, configurationDefaults, bySpecName, modelConnections]);
    const unchanged = useUnchangedDraft(`dograh.unchangedDraft:${userId}:${workflowId}`, draft.draft_revision,
        baseline ? changes.length === 0 : undefined);
    // We already have the saved draft when the toolbar mounts. Only pulse and
    // allow confirmation after the current comparison finishes.
    const eligible = canPublish && !reviewOnly && !stale && !loading && !!userId && !reviewError;
    const ready = eligible && !!baseline;
    const highlight = eligible && !publishing && !unchanged;
    const count = `${changes.length} unpublished ${changes.length === 1 ? "change" : "changes"}`;

    const handlePublish = async (event: React.FormEvent) => {
        event.preventDefault();
        if (submitting.current || !ready) return;
        submitting.current = true;
        setPublishing(true);
        setError(null);
        try {
            const response = await publishWorkflowApiV1WorkflowWorkflowIdPublishPost({
                path: { workflow_id: workflowId },
                body: {
                    version_name: versionName.trim() || null,
                    change_description: description.trim() || null,
                    expected_draft_revision: draft.draft_revision,
                },
            });
            if (response.error) {
                if (response.response?.status === 409) setStaleRevision(draft.draft_revision ?? null);
                else setError(detailFromError(response.error, uiText("Failed to publish workflow")));
                return;
            }
            toast.success(uiText("Workflow published successfully"));
            setVersionName("");
            setDescription("");
            setOpen(false);
            onPublished();
        } catch {
            setError(uiText("Could not publish the workflow. Please try again."));
        } finally {
            submitting.current = false;
            setPublishing(false);
        }
    };

    return (
        <Dialog open={open} onOpenChange={(nextOpen) => {
            if (!submitting.current) {
                setError(null);
                setOpen(nextOpen);
            }
        }}>
            <DialogTrigger asChild>
                <Button type="button" disabled={!canPublish || publishing} variant={highlight ? "cta" : "outline"}
                    title={changes.length ? count : undefined}
                    className={highlight && ready ? "cta-pulse" : undefined}>
                    {reviewOnly ? <FileDiff aria-hidden /> : <Rocket aria-hidden />}
                    {reviewOnly ? uiText("Review") : uiText("Publish")}
                </Button>
            </DialogTrigger>
            <DialogContent className="flex max-h-[90dvh] flex-col gap-0 overflow-hidden bg-card p-0 text-card-foreground sm:max-w-xl"
                onOpenAutoFocus={event => { event.preventDefault(); title.current?.focus(); }}>
                <DialogHeader className="border-b p-5 pr-10 text-left">
                    <DialogTitle ref={title} tabIndex={-1} className="outline-none">{reviewOnly ? uiText("Unpublished changes") : uiText("Publish version")}</DialogTitle>
                    <DialogDescription>
                        {baseline && <>{uiText("Live")} <strong className="text-foreground">v{baseline.version_number}</strong> {uiText("→ Draft")} <strong className="text-amber-800 dark:text-amber-400">v{draft.version_number}</strong> · {count}</>}
                    </DialogDescription>
                </DialogHeader>
                <form onSubmit={handlePublish} className="flex min-h-0 flex-col">
                    <div className="min-h-0 space-y-5 overflow-y-auto p-5">
                        {reviewError ? <div className="flex items-center justify-between gap-2">
                            <p role="alert" className="text-sm text-destructive">{reviewError}</p>
                            <Button type="button" size="sm" variant="ghost" onClick={() => {
                                if (loadError) setRetry(value => value + 1);
                                else void modelConnections?.reload?.();
                            }}>{uiText("Retry")}</Button>
                        </div> : baseline
                            ? <PublishChanges key={draft.draft_revision} changes={changes} modelWarning={publishModelWarning(draft, configurationDefaults)}
                                onEditModels={onEditModels && canPublish && !publishing ? () => {
                                    setOpen(false);
                                    onEditModels();
                                } : undefined} />
                            : <p role="status" className="text-sm text-muted-foreground">{uiText("Comparing with the live version…")}</p>}
                        {!reviewOnly && <div className="space-y-3 border-t pt-4">
                            <VersionMetadataFields
                                versionName={versionName}
                                description={description}
                                onVersionNameChange={setVersionName}
                                onDescriptionChange={setDescription}
                                disabled={publishing}
                            />
                        </div>}
                    </div>
                    <div className="space-y-3 border-t p-4">
                        {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
                        {!canPublish && <p className="text-sm text-amber-800 dark:text-amber-400">{uiText("Save your draft and resolve validation errors before publishing.")}</p>}
                        {stale && <p role="alert" className="text-sm text-amber-800 dark:text-amber-400">
                            {uiText("This draft is out of date. Reload the editor to review the latest changes.")}
                        </p>}
                        <div className="flex flex-wrap items-center justify-end gap-2">
                            <span className="mr-auto text-xs text-muted-foreground">
                                {reviewOnly ? uiText("Someone with publish access can make these changes live.") : uiText("New calls will use this version.")}
                            </span>
                            <Button type="button" size="sm" variant="ghost" disabled={publishing} onClick={() => setOpen(false)}>{reviewOnly ? uiText("Close") : uiText("Cancel")}</Button>
                            {!reviewOnly && <Button type="submit" size="sm" variant="cta" disabled={publishing || !ready}>
                                {publishing ? <LoaderCircle className="animate-spin" /> : <Rocket />}
                                {publishing ? uiText("Publishing…") : uiText("Publish")}
                            </Button>}
                        </div>
                    </div>
                </form>
            </DialogContent>
        </Dialog>
    );
}
