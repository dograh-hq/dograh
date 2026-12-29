"use client";

import { Check, ChevronsUpDown, Plus, Search, UserPlus } from "lucide-react";
import Link from "next/link";
import { useMemo, useState } from "react";
import { toast } from "sonner";

import { switchWorkspaceApiV1OrganizationsSwitchPost } from "@/client/sdk.gen";
import type { WorkspaceSummary } from "@/client/types.gen";
import { Popover, PopoverContent, PopoverContentInline, PopoverTrigger } from "@/components/ui/popover";
import { useSidebar } from "@/components/ui/sidebar";
import { useAccess } from "@/context/AccessContext";
import { CreateWorkspaceDialog } from "@/ee";
import { Feature, Perm, roleLabel } from "@/lib/access/permissions";
import { detailFromError } from "@/lib/apiError";
import { restartApp } from "@/lib/browserReload";
import { uiText } from "@/lib/uiText";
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
        if (res.error) throw new Error(detailFromError(res.error, uiText("Could not switch workspace")));
    }
    return <WorkspaceMenu workspaces={access.workspaces ?? []} current={access.workspace} select={select} />;
}

type WorkspaceOption = { id: number | string; name: string; role?: string };

export function WorkspaceMenu<T extends WorkspaceOption>({ workspaces, current, select }: {
    workspaces: T[];
    current?: T | null;
    select: (workspace: T) => Promise<void>;
}) {
    const { access, can, hasFeature } = useAccess();
    const { state, isMobile, setOpenMobile } = useSidebar();
    const compact = !isMobile && state === "collapsed";
    // Keep the menu inside the mobile sidebar's modal so it can receive taps and focus.
    const MenuContent = isMobile ? PopoverContentInline : PopoverContent;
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

    const canAddWorkspace = hasFeature(Feature.MULTI_WORKSPACE);
    const canInvite = current && access?.workspace && can(Perm.MEMBERS_MANAGE) && hasFeature(Feature.MEMBER_INVITES);

    const handleOpenChange = (next: boolean) => {
        setOpen(next);
        if (!next) setQuery("");
    };

    const handleSelect = async (workspace: T) => {
        if (workspace.id === current?.id) {
            handleOpenChange(false);
            return;
        }
        setSwitchingTo(workspace.id);
        try {
            await select(workspace);
        } catch (error) {
            toast.error(error instanceof Error ? error.message : uiText("Could not switch workspace"));
            setSwitchingTo(null);
            return;
        }
        // Every page holds data for the old workspace, so start over from the
        // home route instead of trying to invalidate each one.
        restartApp();
    };

    return (
        <>
            <Popover open={open} onOpenChange={handleOpenChange}>
                <PopoverTrigger asChild>
                    <button
                        type="button"
                        aria-label={`Switch workspace, current workspace ${current?.name ?? "none"}`}
                        title={compact ? `Switch workspace · ${current?.name ?? uiText("No workspace")}` : undefined}
                        className={cn(
                            "flex w-full items-center justify-center gap-2 rounded-lg text-left transition-colors hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                            !compact && "border border-border/60 bg-muted/30 p-2",
                        )}
                    >
                        <WorkspaceAvatar name={current?.name ?? "?"} />
                        <span className={cn("min-w-0 flex-1", compact && "sr-only")}>
                            <span className="block text-[11px] leading-tight text-muted-foreground">{uiText("Workspace")}</span>
                            <span className="block truncate text-sm font-medium leading-tight">
                                {current?.name ?? uiText("No workspace")}
                            </span>
                        </span>
                        {!compact && <ChevronsUpDown className="size-4 shrink-0 text-muted-foreground" />}
                    </button>
                </PopoverTrigger>
                <MenuContent align="start" className="w-[var(--radix-popover-trigger-width)] min-w-64 p-2">
                    {workspaces.length > 5 && (
                        <div className="relative mb-2">
                            <Search className="absolute left-2.5 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
                            <input
                                value={query}
                                onChange={(e) => setQuery(e.target.value)}
                                placeholder={uiText("Search...")}
                                aria-label={uiText("Search workspaces")}
                                className="h-9 w-full rounded-md border border-input bg-transparent pl-8 pr-2 text-sm outline-none placeholder:text-muted-foreground focus-visible:ring-2 focus-visible:ring-ring"
                            />
                        </div>
                    )}
                    <ul className="max-h-72 space-y-0.5 overflow-y-auto" aria-label={uiText("Workspaces")}>
                        {filtered.map((workspace) => {
                            const isCurrent = workspace.id === current?.id;
                            return (
                                <li key={workspace.id}>
                                    <button
                                        type="button"
                                        onClick={() => handleSelect(workspace)}
                                        disabled={switchingTo !== null}
                                        aria-current={isCurrent ? "true" : undefined}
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
                            <li className="p-2 text-sm text-muted-foreground">{uiText("No workspaces found")}</li>
                        )}
                    </ul>
                    {(canInvite || canAddWorkspace) && <div className="my-2 border-t border-border/60" />}
                    {canInvite && (
                        <Link
                            href="/workspace#invitations"
                            onNavigate={() => { handleOpenChange(false); setOpenMobile(false); }}
                            className="flex w-full items-center gap-2 rounded-md p-2 text-sm hover:bg-accent"
                        >
                            <UserPlus className="size-4" />
                            {uiText("Invite members")}
                        </Link>
                    )}
                    {canAddWorkspace && (
                        <button
                            type="button"
                            onClick={() => { handleOpenChange(false); setCreateOpen(true); }}
                            className="flex w-full items-center gap-2 rounded-md p-2 text-left text-sm hover:bg-accent"
                        >
                            <Plus className="size-4" />
                            {uiText("Add another workspace")}
                        </button>
                    )}
                </MenuContent>
            </Popover>
            {switchingTo !== null && (
                <div className="fixed inset-0 z-[100] grid place-items-center bg-background/90" role="status">
                    {uiText("Switching workspace…")}
                </div>
            )}
            <CreateWorkspaceDialog open={createOpen} onOpenChange={setCreateOpen} />
        </>
    );
}
