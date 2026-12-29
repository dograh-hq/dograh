"use client";

import { formatDistanceToNow } from "date-fns";
import { FileDiff, FileText, LoaderCircle, X } from "lucide-react";
import { useEffect } from "react";

import type { WorkflowVersionMetadataResponse, WorkflowVersionResponse } from "@/client/types.gen";
import { Button } from "@/components/ui/button";
import { uiText } from "@/lib/uiText";

import { EditVersionMetadataPopover } from "./EditVersionMetadataPopover";

interface VersionHistoryPanelProps {
    workflowId: number;
    isOpen: boolean;
    onClose: () => void;
    versions: WorkflowVersionResponse[];
    loading: boolean;
    activeVersionId: number | null;
    onSelectVersion: (version: WorkflowVersionResponse) => void;
    onCompareVersion: (version: WorkflowVersionResponse) => void;
    comparingVersionId: number | null;
    hasMore: boolean;
    loadingMore: boolean;
    onLoadMore: () => void;
    onVersionUpdated: (metadata: WorkflowVersionMetadataResponse) => void;
}

const statusLabel: Record<string, string> = {
    draft: "Draft",
    published: "Published",
    archived: "Archived",
};

const statusColor: Record<string, string> = {
    draft: "bg-amber-500/10 text-amber-800 dark:text-amber-400 border-amber-500/30",
    published: "bg-emerald-500/10 text-emerald-800 dark:text-emerald-400 border-emerald-500/30",
    archived: "bg-muted text-muted-foreground border-border",
};

export const VersionHistoryPanel = ({
    workflowId,
    isOpen,
    onClose,
    versions,
    loading,
    activeVersionId,
    onSelectVersion,
    onCompareVersion,
    comparingVersionId,
    hasMore,
    loadingMore,
    onLoadMore,
    onVersionUpdated,
}: VersionHistoryPanelProps) => {
    useEffect(() => {
        const handleKeyDown = (event: KeyboardEvent) => {
            if (event.key === "Escape" && !event.defaultPrevented && isOpen) {
                onClose();
            }
        };
        document.addEventListener("keydown", handleKeyDown);
        return () => document.removeEventListener("keydown", handleKeyDown);
    }, [isOpen, onClose]);

    return (
        <div
            className={`fixed z-51 right-0 top-0 h-full w-80 border-l bg-card text-card-foreground shadow-lg transform transition-transform duration-300 ease-in-out ${
                isOpen ? "translate-x-0" : "translate-x-full"
            }`}
        >
            <div className="p-4 h-full overflow-y-auto">
                <div className="flex justify-between items-center mb-6">
                    <h2 className="text-lg font-semibold">
                        {uiText("Version History")}
                    </h2>
                    <Button
                        variant="ghost"
                        size="icon"
                        aria-label={uiText("Close version history")}
                        onClick={onClose}
                        className="text-muted-foreground"
                    >
                        <X className="w-5 h-5" />
                    </Button>
                </div>

                {loading ? (
                    <div className="flex items-center justify-center py-12">
                        <LoaderCircle className="w-6 h-6 text-muted-foreground animate-spin" />
                    </div>
                ) : versions.length === 0 ? (
                    <p className="text-sm text-muted-foreground text-center py-8">
                        {uiText("No versions found.")}
                    </p>
                ) : (
                    <div className="space-y-2">
                        {versions.map((version, index) => {
                            const isActive = version.id === activeVersionId;
                            const date = version.published_at || version.created_at;
                            const previousVersion = versions[index + 1];
                            const canCompare = Boolean(previousVersion) || hasMore;
                            const compareLabel = previousVersion
                                ? `Compare v${version.version_number} with v${previousVersion.version_number}`
                                : `Compare v${version.version_number} with its previous version`;
                            return (
                                <div
                                    key={version.id}
                                    className={`flex w-full overflow-hidden rounded-lg border transition-colors ${
                                        isActive
                                            ? "border-teal-500/50 bg-teal-500/10"
                                            : "border-border bg-background"
                                    }`}
                                >
                                    <button
                                        type="button"
                                        onClick={() => onSelectVersion(version)}
                                        className="min-w-0 flex-1 cursor-pointer p-3 text-left transition-colors hover:bg-accent hover:text-accent-foreground"
                                    >
                                        <div className="mb-1.5 flex items-center justify-between">
                                            <div className="flex items-center gap-2">
                                                <FileText className="h-4 w-4 text-muted-foreground" />
                                                <span className="text-sm font-medium">
                                                    v{version.version_number}
                                                </span>
                                            </div>
                                            {version.status !== "archived" && (
                                                <span
                                                    className={`rounded-full border px-2 py-0.5 text-xs ${
                                                        statusColor[version.status] ?? ""
                                                    }`}
                                                >
                                                    {statusLabel[version.status] ?? version.status}
                                                </span>
                                            )}
                                        </div>
                                        {version.version_name && (
                                            <p className="mb-1 break-words text-sm font-medium">
                                                {version.version_name}
                                            </p>
                                        )}
                                        {version.change_description && (
                                            <p className="mb-2 whitespace-pre-wrap break-words text-xs leading-relaxed text-foreground/75">
                                                {version.change_description}
                                            </p>
                                        )}
                                        <p className="text-xs text-foreground/75">
                                            {formatDistanceToNow(new Date(date), {
                                                addSuffix: true,
                                            })}
                                        </p>
                                    </button>

                                    <div className="mr-2 flex shrink-0 flex-col items-center gap-1 self-start pt-3">
                                        {isOpen && (version.status === "published" || version.status === "archived") && (
                                            <EditVersionMetadataPopover
                                                workflowId={workflowId}
                                                version={version}
                                                onUpdated={onVersionUpdated}
                                            />
                                        )}
                                        {canCompare && (
                                            <Button
                                                type="button"
                                                variant="ghost"
                                                size="icon"
                                                aria-label={compareLabel}
                                                disabled={comparingVersionId !== null}
                                                onClick={() => onCompareVersion(version)}
                                                className="h-7 w-7 rounded-md border text-muted-foreground"
                                            >
                                                {comparingVersionId === version.id ? (
                                                    <LoaderCircle className="h-4 w-4 animate-spin" />
                                                ) : (
                                                    <FileDiff className="h-4 w-4" />
                                                )}
                                            </Button>
                                        )}
                                    </div>
                                </div>
                            );
                        })}
                        {hasMore && (
                            <Button
                                variant="ghost"
                                onClick={onLoadMore}
                                disabled={loadingMore}
                                className="w-full text-sm"
                            >
                                {loadingMore ? (
                                    <LoaderCircle className="w-4 h-4 animate-spin" />
                                ) : (
                                    uiText("Load more")
                                )}
                            </Button>
                        )}
                    </div>
                )}
            </div>
        </div>
    );
};
