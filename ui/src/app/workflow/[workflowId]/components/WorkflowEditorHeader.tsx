"use client";

import { ReactFlowInstance } from "@xyflow/react";
import { AlertCircle, ArrowLeft, Bot, Clipboard, Copy, Download, Eye, History, Link2, LoaderCircle, Menu, MoreVertical, Pencil, Phone } from "lucide-react";
import { useRouter } from "next/navigation";
import { useRef, useState } from "react";
import { toast } from "sonner";

import {
    duplicateWorkflowEndpointApiV1WorkflowWorkflowIdDuplicatePost,
} from "@/client/sdk.gen";
import { WorkflowError } from "@/client/types.gen";
import { FlowEdge, FlowNode } from "@/components/flow/types";
import { GitHubStarBadge } from "@/components/layout/GitHubStarBadge";
import { Button } from "@/components/ui/button";
import {
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import {
    Popover,
    PopoverContent,
    PopoverTrigger,
} from "@/components/ui/popover";
import { useSidebar } from "@/components/ui/sidebar";
import { useAccess } from "@/context/AccessContext";
import { useUnsavedChanges, useUnsavedChangesContext } from "@/context/UnsavedChangesContext";
import { Perm } from "@/lib/access/permissions";
import { copyTextToClipboard } from "@/lib/clipboard";
import { uiText } from "@/lib/uiText";
import type { WorkflowConfigurationDefaults } from "@/types/workflow-configurations";

import type { PublishDraft, ReviewModelConnections } from "../utils/publishReview";
import { PublishWorkflowPopover } from "./PublishWorkflowPopover";

interface WorkflowEditorHeaderProps {
    workflowName: string;
    isDirty: boolean;
    workflowValidationErrors: WorkflowError[];
    rfInstance: React.RefObject<ReactFlowInstance<FlowNode, FlowEdge> | null>;
    workflowId: number;
    workflowUuid?: string;
    saveWorkflow: (updateWorkflowDefinition?: boolean) => Promise<void>;
    user: { id: string; email?: string };
    onPhoneCallClick: () => void;
    onTestAgentClick: () => void;
    onHistoryClick: () => void;
    activeVersionLabel?: string;
    isViewingHistoricalVersion: boolean;
    onBackToDraft: () => void;
    draft?: PublishDraft;
    configurationDefaults?: WorkflowConfigurationDefaults | null;
    defaultsLoading?: boolean;
    modelConnections?: ReviewModelConnections;
    onEditModels?: () => void;
    /** A settings edit is still saving; publishing or calling now would use the previous settings. */
    savingSettings?: boolean;
    showSave?: boolean;
    onPublished: () => void;
    renameWorkflow: (newName: string) => Promise<void>;
}

export const WorkflowEditorHeader = ({
    workflowName,
    isDirty,
    workflowValidationErrors,
    rfInstance,
    saveWorkflow,
    onPhoneCallClick,
    onTestAgentClick,
    onHistoryClick,
    activeVersionLabel,
    isViewingHistoricalVersion,
    onBackToDraft,
    draft,
    configurationDefaults,
    defaultsLoading,
    modelConnections,
    onEditModels,
    savingSettings = false,
    showSave = true,
    onPublished,
    workflowId,
    workflowUuid,
    renameWorkflow,
}: WorkflowEditorHeaderProps) => {
    const router = useRouter();
    // Leaving the editor with unsaved settings asks first.
    const { confirmNavigate, hasDirtyChanges } = useUnsavedChangesContext();
    useUnsavedChanges("canvas", isDirty);
    const { toggleSidebar } = useSidebar();
    const [savingWorkflow, setSavingWorkflow] = useState(false);
    const [duplicating, setDuplicating] = useState(false);
    // One discriminated-union state instead of (isEditingName, nameDraft,
    // nameError, isRenaming): they're not independent — error and saving are
    // mutually exclusive, and both are meaningless in the display state. The
    // union makes the bad combinations unrepresentable and structurally
    // prevents the Enter→disable-input→blur→re-fire race.
    type RenameState =
        | { kind: "display" }
        | { kind: "editing"; draft: string; error: string | null }
        | { kind: "saving"; draft: string };
    const [rename, setRename] = useState<RenameState>({ kind: "display" });
    const nameInputRef = useRef<HTMLInputElement>(null);
    const renameButtonRef = useRef<HTMLButtonElement>(null);

    const hasValidationErrors = workflowValidationErrors.length > 0;
    const hasUnsavedEdits = isDirty || hasDirtyChanges;
    const isCallDisabled = isDirty || hasValidationErrors || savingSettings;

    // What the signed-in member's role allows. The API enforces these; here
    // they only keep controls that would be refused off the screen.
    const { can } = useAccess();
    const canEdit = can(Perm.WORKFLOWS_WRITE);
    const canPublish = can(Perm.WORKFLOWS_PUBLISH);
    const canRun = can(Perm.CALLS_CREATE);

    const handleSave = async () => {
        setSavingWorkflow(true);
        await saveWorkflow();
        setSavingWorkflow(false);
    };

    const handleBack = () => {
        confirmNavigate(() => router.push("/workflow"));
    };

    const handleDuplicate = async () => {
        if (duplicating) return;
        setDuplicating(true);
        const promise = duplicateWorkflowEndpointApiV1WorkflowWorkflowIdDuplicatePost({
            path: { workflow_id: workflowId },
        });
        toast.promise(promise, {
            loading: uiText("Duplicating workflow..."),
            success: uiText("Workflow duplicated successfully"),
            error: uiText("Failed to duplicate workflow"),
        });
        try {
            const { data } = await promise;
            if (data?.id) {
                confirmNavigate(() => router.push(`/workflow/${data.id}`));
            }
        } finally {
            setDuplicating(false);
        }
    };

    const handleCopyAgentUuid = async () => {
        if (!workflowUuid) {
            toast.error(uiText("Agent UUID not available"));
            return;
        }
        try {
            await copyTextToClipboard(workflowUuid);
            toast.success(uiText("Agent UUID copied"));
        } catch {
            toast.error(uiText("Failed to copy Agent UUID"));
        }
    };

    const handleDownloadWorkflow = () => {
        if (!rfInstance.current) return;

        const workflowDefinition = rfInstance.current.toObject();
        const exportData = {
            name: workflowName,
            workflow_definition: workflowDefinition,
        };

        const blob = new Blob([JSON.stringify(exportData, null, 2)], { type: "application/json" });
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = `${workflowName}.json`;
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
        URL.revokeObjectURL(url);
    };

    const enterEditMode = () => {
        setRename({ kind: "editing", draft: workflowName, error: null });
    };

    const exitEditMode = () => {
        setRename({ kind: "display" });
        // Return focus to the pencil button so keyboard users aren't stranded.
        // Defer to next tick so React commits the input unmount first.
        setTimeout(() => renameButtonRef.current?.focus(), 0);
    };

    const attemptSave = async () => {
        // Only "editing" can initiate a save. This also guards against the
        // blur fired when disabling the input transitions us to "saving".
        if (rename.kind !== "editing") return;
        const trimmed = rename.draft.trim();
        if (trimmed.length === 0) {
            setRename({ ...rename, error: uiText("Name cannot be empty") });
            return;
        }
        if (trimmed === workflowName) {
            // No-op: exit cleanly with no API call.
            exitEditMode();
            return;
        }
        setRename({ kind: "saving", draft: rename.draft });
        try {
            await renameWorkflow(trimmed);
            // Success: store update already propagated workflowName. Exit edit mode.
            exitEditMode();
        } catch {
            // Roll back: keep user's typed value, reopen the input, focus it,
            // surface a sonner toast (matches existing duplicate/publish failure pattern).
            toast.error(uiText("Failed to rename workflow"));
            setRename({ kind: "editing", draft: trimmed, error: null });
            setTimeout(() => nameInputRef.current?.focus(), 0);
        }
    };

    const handleRenameKeyDown = (event: React.KeyboardEvent<HTMLInputElement>) => {
        if (event.key === "Enter") {
            event.preventDefault();
            void attemptSave();
        } else if (event.key === "Escape") {
            event.preventDefault();
            exitEditMode();
        }
    };

    const handleRenameBlur = () => {
        // Ignore the blur fired when the input is disabled during save.
        if (rename.kind !== "editing") return;
        // On blur with empty/whitespace, revert silently to display mode so the user is never trapped.
        if (rename.draft.trim().length === 0) {
            exitEditMode();
            return;
        }
        void attemptSave();
    };

    return (
        <header className="flex min-h-14 w-full shrink-0 flex-wrap items-center justify-between gap-y-1 border-b bg-card px-2 py-1 text-card-foreground sm:flex-nowrap lg:px-4">
            {/* Left section: Mobile menu + Back button + Workflow name */}
            <div className="flex w-full min-w-0 items-center gap-1 mr-1 sm:w-auto lg:gap-3 lg:mr-4">
                <Button
                    variant="ghost"
                    size="icon"
                    onClick={toggleSidebar}
                    className="size-8 rounded-lg text-muted-foreground md:hidden"
                    aria-label={uiText("Open menu")}
                >
                    <Menu className="size-5" />
                </Button>
                <Button
                    variant="ghost"
                    size="icon"
                    onClick={handleBack}
                    aria-label={uiText("Back to voice agents")}
                    className="size-8 rounded-lg text-muted-foreground"
                >
                    <ArrowLeft className="size-5" />
                </Button>

                <div className="flex min-w-0 items-center gap-2">
                    {rename.kind !== "display" ? (
                        <div className="flex flex-col gap-1">
                            <Input
                                ref={nameInputRef}
                                value={rename.draft}
                                onChange={(e) => {
                                    // onChange can't fire while disabled (kind === "saving"),
                                    // but the type guard is needed for the discriminated union.
                                    if (rename.kind === "editing") {
                                        setRename({ ...rename, draft: e.target.value, error: null });
                                    }
                                }}
                                onKeyDown={handleRenameKeyDown}
                                onBlur={handleRenameBlur}
                                disabled={rename.kind === "saving"}
                                autoFocus
                                onFocus={(e) => e.currentTarget.select()}
                                aria-label={uiText("Workflow name")}
                                aria-invalid={rename.kind === "editing" && rename.error !== null}
                                className="h-8 max-w-xs text-base font-medium"
                            />
                            {rename.kind === "editing" && rename.error && (
                                <span className="text-xs text-destructive" role="alert">{rename.error}</span>
                            )}
                        </div>
                    ) : (
                        <>
                            <h1 className="max-w-[14rem] truncate text-base font-medium md:max-w-md">
                                <span className="md:hidden">
                                    {workflowName.length > 8 ? `${workflowName.slice(0, 8)}…` : workflowName}
                                </span>
                                <span className="hidden md:inline">{workflowName}</span>
                            </h1>
                            {!isViewingHistoricalVersion && canEdit && (
                                <Button
                                    ref={renameButtonRef}
                                    type="button"
                                    variant="ghost"
                                    size="icon"
                                    onClick={enterEditMode}
                                    aria-label={uiText("Rename workflow")}
                                    className="size-8 rounded-lg text-muted-foreground"
                                >
                                    <Pencil className="size-4" />
                                </Button>
                            )}
                        </>
                    )}
                </div>
            </div>

            {/* Right section: Version + status + tester/call actions + save */}
            <div className="flex w-full shrink-0 items-center justify-between gap-1 overflow-x-auto py-1 sm:w-auto lg:gap-3">
                {(!canEdit || isViewingHistoricalVersion) && (
                    <div className="flex items-center gap-2 rounded-md border border-blue-500/30 bg-blue-500/10 px-3 py-1.5 text-sm text-blue-800 dark:text-blue-300">
                        <Eye className="size-4" />
                        <span>
                            {isViewingHistoricalVersion && activeVersionLabel && `Viewing ${activeVersionLabel} - `}{uiText("Read only")}
                        </span>
                    </div>
                )}

                {/* Back to Draft button when viewing history */}
                {isViewingHistoricalVersion && (
                    <Button onClick={onBackToDraft} variant="cta">
                        {uiText("Back to Draft")}
                    </Button>
                )}

                {/* Version history button */}
                <Button
                    variant="outline"
                    onClick={onHistoryClick}
                    aria-label={activeVersionLabel ? `Version history, ${activeVersionLabel}` : uiText("Version history")}
                    className="max-lg:px-2"
                >
                    <History className="size-4" />
                    {activeVersionLabel && !isViewingHistoricalVersion && (
                        <span className="hidden md:inline">{activeVersionLabel}</span>
                    )}
                </Button>

                {/* Unsaved changes indicator (hidden when viewing history) */}
                {hasUnsavedEdits && !isViewingHistoricalVersion && (
                    <div role="status" title={uiText("Unsaved changes")} className="flex items-center gap-2 rounded-md text-amber-800 dark:text-amber-400 lg:border lg:border-amber-500/30 lg:bg-amber-500/10 lg:px-3 lg:py-1.5">
                        <div className="size-2 rounded-full bg-current" />
                        <span className="sr-only text-sm lg:not-sr-only">{uiText("Unsaved changes")}</span>
                    </div>
                )}

                {/* Validation errors indicator */}
                {hasValidationErrors && (
                    <Popover>
                        <PopoverTrigger asChild>
                            <button className="flex cursor-pointer items-center gap-2 rounded-md border border-red-500/30 bg-red-500/10 px-3 py-1.5 text-red-800 transition-colors hover:bg-red-500/20 dark:text-red-300">
                                <div className="size-2 animate-pulse rounded-full bg-current" />
                                <AlertCircle className="size-4" />
                                <span className="text-sm">
                                    {workflowValidationErrors.length} {workflowValidationErrors.length === 1 ? uiText("error") : uiText("errors")}
                                </span>
                            </button>
                        </PopoverTrigger>
                        <PopoverContent
                            align="end"
                            className="w-80 p-0"
                        >
                            <div className="border-b px-4 py-3">
                                <h3 className="text-sm font-medium">{uiText("Validation Errors")}</h3>
                            </div>
                            <div className="max-h-64 overflow-y-auto">
                                {workflowValidationErrors.map((error, index) => (
                                    <div
                                        key={index}
                                        className="border-b px-4 py-3 last:border-b-0"
                                    >
                                        <div className="flex items-start gap-2">
                                            <AlertCircle className="mt-0.5 size-4 shrink-0 text-destructive" />
                                            <div className="flex-1 min-w-0">
                                                {(error.kind === "node" || error.kind === "edge") && error.id && (
                                                    <p className="mb-1 text-xs text-muted-foreground">
                                                        {error.kind === "node" ? uiText("Node") : uiText("Edge")}: {error.id}
                                                        {error.field && ` • ${error.field}`}
                                                    </p>
                                                )}
                                                <p className="break-words text-sm">
                                                    {error.message}
                                                </p>
                                            </div>
                                        </div>
                                    </div>
                                ))}
                            </div>
                        </PopoverContent>
                    </Popover>
                )}

                {!isViewingHistoricalVersion && draft && (canPublish || canEdit) && (
                    <PublishWorkflowPopover
                        key={`${workflowId}:${draft.version_number}`}
                        workflowId={workflowId}
                        draft={draft}
                        configurationDefaults={configurationDefaults}
                        defaultsLoading={defaultsLoading}
                        modelConnections={modelConnections}
                        onEditModels={canEdit ? onEditModels : undefined}
                        reviewOnly={!canPublish}
                        canPublish={!hasUnsavedEdits && !hasValidationErrors && !savingSettings && !savingWorkflow}
                        onPublished={onPublished}
                    />
                )}

                {!isViewingHistoricalVersion && canRun && (
                    <Button
                        variant="outline"
                        className="max-lg:px-2"
                        disabled={isCallDisabled}
                        onClick={onPhoneCallClick}
                    >
                        <Phone className="w-4 h-4" />
                        <span className="sr-only lg:not-sr-only">{uiText("Phone Call")}</span>
                    </Button>
                )}

                {canRun && (
                    <Button
                        variant="outline"
                        className="max-lg:px-2"
                        onClick={onTestAgentClick}
                    >
                        <Bot className="w-4 h-4" />
                        <span className="sr-only lg:not-sr-only">{uiText("Test Agent")}</span>
                    </Button>
                )}

                {/* Save button (only shown when editing the draft) */}
                {!isViewingHistoricalVersion && showSave && canEdit && (
                    <Button
                        onClick={handleSave}
                        disabled={!isDirty || savingWorkflow}
                        variant={isDirty ? "cta" : "secondary"}
                        className="max-sm:px-2"
                    >
                        {savingWorkflow ? (
                            <>
                                <LoaderCircle className="w-4 h-4 mr-2 animate-spin" />
                                {uiText("Saving...")}
                            </>
                        ) : (
                            uiText("Save")
                        )}
                    </Button>
                )}

                {/* More options dropdown */}
                <DropdownMenu>
                    <DropdownMenuTrigger asChild>
                        <Button
                            variant="ghost"
                            size="icon"
                            aria-label={uiText("More options")}
                            className="text-muted-foreground"
                        >
                            <MoreVertical className="w-5 h-5" />
                        </Button>
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="end">
                        <DropdownMenuItem
                            onClick={() => confirmNavigate(() => router.push(`/workflow/${workflowId}/runs`))}
                            className="cursor-pointer"
                        >
                            <History className="w-4 h-4 mr-2" />
                            {uiText("View Runs")}
                        </DropdownMenuItem>
                        {!isViewingHistoricalVersion && canPublish && (
                            <DropdownMenuItem
                                onSelect={() => confirmNavigate(() => router.push(`/workflow/${workflowId}/share`))}
                                className="cursor-pointer"
                            >
                                <Link2 className="w-4 h-4 mr-2" />
                                {uiText("Share Agent")}
                            </DropdownMenuItem>
                        )}
                        <DropdownMenuItem
                            onClick={handleDuplicate}
                            disabled={duplicating || !canEdit}
                            className="cursor-pointer"
                        >
                            {duplicating ? (
                                <LoaderCircle className="w-4 h-4 mr-2 animate-spin" />
                            ) : (
                                <Copy className="w-4 h-4 mr-2" />
                            )}
                            {duplicating ? uiText("Duplicating...") : uiText("Duplicate Workflow")}
                        </DropdownMenuItem>
                        <DropdownMenuItem
                            onClick={handleDownloadWorkflow}
                            className="cursor-pointer"
                        >
                            <Download className="w-4 h-4 mr-2" />
                            {uiText("Download Workflow")}
                        </DropdownMenuItem>
                        <DropdownMenuItem
                            onClick={handleCopyAgentUuid}
                            disabled={!workflowUuid}
                            className="cursor-pointer"
                        >
                            <Clipboard className="w-4 h-4 mr-2" />
                            {uiText("Copy Agent UUID")}
                        </DropdownMenuItem>
                    </DropdownMenuContent>
                </DropdownMenu>

                {/* GitHub star badge - desktop only */}
                <div className="hidden xl:block">
                    <GitHubStarBadge source="workflow_editor_header" />
                </div>
            </div>
        </header>
    );
};
