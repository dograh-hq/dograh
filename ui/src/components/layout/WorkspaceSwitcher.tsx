"use client";

import { Check, ChevronsUpDown, Plus, Search } from "lucide-react";
import { useMemo, useState } from "react";
import { toast } from "sonner";

import { switchWorkspaceApiV1OrganizationsSwitchPost } from "@/client/sdk.gen";
import type { WorkspaceSummary } from "@/client/types.gen";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { useAccess } from "@/context/AccessContext";
import { CreateWorkspaceDialog } from "@/ee";
import { Feature, roleLabel } from "@/lib/access/permissions";
import { detailFromError } from "@/lib/apiError";
import { restartApp } from "@/lib/browserReload";
import { cn } from "@/lib/utils";

function WorkspaceAvatar({ name, className }: { name: string; className?: string }) {
    return (
        <span
            aria-hidden
            className={cn(
                "flex size-8 shrink-0 items-center justify-center rounded-md bg-primary/15 text-sm font-semibold uppercase text-primary",
                className,
            )}
        >
            {name.trim().charAt(0) || "?"}
        </span>
    );
}

export function WorkspaceSwitcher() {
    const { access } = useAccess();
    if (!access?.manages_membership) return null;

    async function select(workspace: WorkspaceSummary) {
        const res = await switchWorkspaceApiV1OrganizationsSwitchPost({ body: { organization_id: workspace.id } });
        if (res.error) throw new Error(detailFromError(res.error, "Could not switch workspace"));
    }
    return <WorkspaceMenu workspaces={access.workspaces ?? []} current={access.workspace} select={select} />;
}

type WorkspaceOption = { id: number | string; name: string; role?: string };

export function WorkspaceMenu<T extends WorkspaceOption>({ workspaces, current, select, creationDisabled }: {
    creationDisabled?: boolean;
    workspaces: T[];
    current?: T | null;
    select: (workspace: T) => Promise<void>;
}) {
    const { hasFeature } = useAccess();
    const [open, setOpen] = useState(false);
    const [query, setQuery] = useState("");
    const [switchingTo, setSwitchingTo] = useState<string | number | null>(null);
    const [createOpen, setCreateOpen] = useState(false);

    const filtered = useMemo(() => {
        const needle = query.trim().toLowerCase();
        return needle
            ? workspaces.filter((w) => w.name.toLowerCase().includes(needle))
            : workspaces;
    }, [workspaces, query]);

    const canAddWorkspace = !creationDisabled && hasFeature(Feature.MULTI_WORKSPACE);

    const handleSelect = async (workspace: T) => {
        if (workspace.id === current?.id) {
            setOpen(false);
            return;
        }
        setSwitchingTo(workspace.id);
        try {
            await select(workspace);
        } catch (error) {
            toast.error(error instanceof Error ? error.message : "Could not switch workspace");
            setSwitchingTo(null);
            return;
        }
        // Every page holds data for the old workspace, so start over from the
        // home route instead of trying to invalidate each one.
        restartApp();
    };

    return (
        <>
            <Popover open={open} onOpenChange={(next) => { setOpen(next); if (!next) setQuery(""); }}>
                <PopoverTrigger asChild>
                    <button
                        type="button"
                        aria-label="Switch workspace"
                        className="flex w-full items-center gap-2 rounded-lg border border-border/60 bg-muted/30 p-2 text-left transition-colors hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    >
                        <WorkspaceAvatar name={current?.name ?? "?"} />
                        <span className="min-w-0 flex-1">
                            <span className="block text-[11px] leading-tight text-muted-foreground">Workspace</span>
                            <span className="block truncate text-sm font-medium leading-tight">
                                {current?.name ?? "No workspace"}
                            </span>
                        </span>
                        <ChevronsUpDown className="size-4 shrink-0 text-muted-foreground" />
                    </button>
                </PopoverTrigger>
                <PopoverContent align="start" className="w-[var(--radix-popover-trigger-width)] min-w-64 p-2">
                    {workspaces.length > 5 && (
                        <div className="relative mb-2">
                            <Search className="absolute left-2.5 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
                            <input
                                value={query}
                                onChange={(e) => setQuery(e.target.value)}
                                placeholder="Search..."
                                aria-label="Search workspaces"
                                className="h-9 w-full rounded-md border border-input bg-transparent pl-8 pr-2 text-sm outline-none placeholder:text-muted-foreground focus-visible:ring-2 focus-visible:ring-ring"
                            />
                        </div>
                    )}
                    <ul className="max-h-72 space-y-0.5 overflow-y-auto" role="listbox" aria-label="Workspaces">
                        {filtered.map((workspace) => {
                            const isCurrent = workspace.id === current?.id;
                            return (
                                <li key={workspace.id} role="option" aria-selected={isCurrent}>
                                    <button
                                        type="button"
                                        onClick={() => handleSelect(workspace)}
                                        disabled={switchingTo !== null}
                                        className="flex w-full items-center gap-2 rounded-md p-2 text-left text-sm hover:bg-accent disabled:opacity-60"
                                    >
                                        <WorkspaceAvatar name={workspace.name} className="size-7 text-xs" />
                                        <span className="min-w-0 flex-1">
                                            <span className="block truncate font-medium">{workspace.name}</span>
                                            {workspace.role && <span className="block text-xs text-muted-foreground">{roleLabel(workspace.role)}</span>}
                                        </span>
                                        {isCurrent && <Check className="size-4 shrink-0" />}
                                    </button>
                                </li>
                            );
                        })}
                        {filtered.length === 0 && (
                            <li className="p-2 text-sm text-muted-foreground">No workspaces found</li>
                        )}
                    </ul>
                    {canAddWorkspace && (
                        <>
                            <div className="my-2 border-t border-border/60" />
                            <button
                                type="button"
                                onClick={() => { setOpen(false); setCreateOpen(true); }}
                                className="flex w-full items-center gap-2 rounded-md p-2 text-left text-sm hover:bg-accent"
                            >
                                <Plus className="size-4" />
                                Add another workspace
                            </button>
                        </>
                    )}
                </PopoverContent>
            </Popover>
            {switchingTo !== null && (
                <div className="fixed inset-0 z-[100] grid place-items-center bg-background/90" role="status">
                    Switching workspace…
                </div>
            )}
            <CreateWorkspaceDialog open={createOpen} onOpenChange={setCreateOpen} />
        </>
    );
}
