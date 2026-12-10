"use client";

import type { CurrentUser } from "@stackframe/stack";
import { Suspense } from "react";

import { useAccess } from "@/context/AccessContext";
import { useAuth } from "@/lib/auth";

import { WorkspaceMenu } from "./WorkspaceSwitcher";

export function SidebarTeamSwitcher() {
    const { provider, user, workspaceCreationDisabled } = useAuth();
    if (provider !== "stack" || !user || !("useTeams" in user)) return null;
    return (
        <Suspense fallback={<div className="h-9 animate-pulse rounded bg-muted" />}>
            <TeamMenu user={user} creationDisabled={workspaceCreationDisabled} />
        </Suspense>
    );
}

function TeamMenu({ user, creationDisabled }: { user: CurrentUser; creationDisabled?: boolean }) {
    const { access } = useAccess();
    const options = user.useTeams().map(team => ({
        id: team.id,
        name: team.displayName,
        team,
        role: access?.workspaces?.find(workspace => workspace.stack_team_id === team.id)?.role,
    }));
    return <WorkspaceMenu
        creationDisabled={creationDisabled}
        workspaces={options}
        current={options.find(option => option.id === user.selectedTeam?.id)}
        select={option => user.setSelectedTeam(option.team)}
    />;
}
