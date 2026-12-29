"use client";

import type { CurrentUser } from "@stackframe/stack";
import { Suspense } from "react";

import { useAccess } from "@/context/AccessContext";
import { useAuth } from "@/lib/auth";
import { uiText } from "@/lib/uiText";

import { WorkspaceMenu } from "./WorkspaceSwitcher";

export function SidebarTeamSwitcher() {
    const { provider, user } = useAuth();
    if (provider !== "stack" || !user || !("useTeams" in user)) return null;
    return (
        <Suspense fallback={<div className="h-9 animate-pulse rounded bg-muted" />}>
            <TeamMenu user={user} />
        </Suspense>
    );
}

function TeamMenu({ user }: { user: CurrentUser }) {
    const { access } = useAccess();
    const deleted = new Set(access?.deleted_stack_team_ids);
    const options = user.useTeams().filter(team => !deleted.has(team.id)).map(team => ({
        id: team.id,
        name: team.displayName,
        team,
        // The selected workspace's own entry is the authoritative role.
        role: team.id === user.selectedTeam?.id && access?.workspace
            ? access.workspace.role
            : access?.workspaces?.find(workspace => workspace.stack_team_id === team.id)?.role,
    }));
    return <WorkspaceMenu
        workspaces={options}
        current={options.find(option => option.id === user.selectedTeam?.id)}
        select={async option => {
            try {
                await user.setSelectedTeam(option.team);
            } catch (error) {
                // The provider's error text is not written for end users.
                console.error("Could not switch workspace", error);
                throw new Error(uiText("Could not switch workspace. Please try again."));
            }
        }}
    />;
}
