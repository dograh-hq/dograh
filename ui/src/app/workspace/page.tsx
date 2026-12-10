"use client";

import { Trash2 } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import {
    changeMemberRoleApiV1OrganizationsMembersUserIdPatch,
    leaveWorkspaceApiV1OrganizationsLeavePost,
    listMembersApiV1OrganizationsMembersGet,
    listRolesApiV1OrganizationsRolesGet,
    removeMemberApiV1OrganizationsMembersUserIdDelete,
    updateWorkspaceProfileApiV1OrganizationsCurrentPatch,
} from "@/client/sdk.gen";
import type { MemberResponse, RoleInfo } from "@/client/types.gen";
import { PageLayout, PageSection } from "@/components/layout/PageLayout";
import {
    AlertDialog,
    AlertDialogAction,
    AlertDialogCancel,
    AlertDialogContent,
    AlertDialogDescription,
    AlertDialogFooter,
    AlertDialogHeader,
    AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
    Table,
    TableBody,
    TableCell,
    TableHead,
    TableHeader,
    TableRow,
} from "@/components/ui/table";
import { useAccess } from "@/context/AccessContext";
import { CreateWorkspaceDialog, EnterpriseNotice, InvitationsSection, MemberRoleSelect } from "@/ee";
import { Feature, Perm, roleLabel } from "@/lib/access/permissions";
import { detailFromError } from "@/lib/apiError";
import { useAuth } from "@/lib/auth";
import { reloadApp, restartApp } from "@/lib/browserReload";

type PendingAction =
    | { kind: "remove"; member: MemberResponse }
    | { kind: "leave" };

export default function WorkspacePage() {
    const { user, loading: authLoading, workspaceCreationDisabled } = useAuth();
    const { access, ready, can, hasFeature, refresh } = useAccess();
    const [members, setMembers] = useState<MemberResponse[]>([]);
    const [roles, setRoles] = useState<RoleInfo[]>([]);
    const [loadError, setLoadError] = useState<string | null>(null);
    const [name, setName] = useState("");
    const [createOpen, setCreateOpen] = useState(false);
    const [savingName, setSavingName] = useState(false);
    const [busyMemberId, setBusyMemberId] = useState<number | null>(null);
    const [pending, setPending] = useState<PendingAction | null>(null);
    const hasFetched = useRef(false);

    const workspace = access?.workspace ?? null;
    const hasAccess = Boolean(access);
    const canReadMembers = can(Perm.MEMBERS_READ);
    const canManageMembers = can(Perm.MEMBERS_MANAGE);
    const canRename = can(Perm.ORG_MANAGE) && hasAccess;
    const canAssignRoles = canManageMembers && hasFeature(Feature.ROLE_ASSIGNMENT);

    const loadMembers = useCallback(async () => {
        const res = await listMembersApiV1OrganizationsMembersGet().catch(() => null);
        if (!res || res.error || !res.data) {
            setLoadError(detailFromError(res?.error, "Could not load members"));
            return;
        }
        setLoadError(null);
        setMembers(res.data.members);
    }, []);

    useEffect(() => {
        if (authLoading || !user || !ready || !workspace || hasFetched.current) return;
        hasFetched.current = true;
        setName(workspace.name);
        listRolesApiV1OrganizationsRolesGet()
            .then((res) => { if (res.data) setRoles(res.data); })
            .catch(() => { });
        if (canReadMembers) loadMembers();
    }, [authLoading, user, ready, workspace, canReadMembers, loadMembers]);

    const handleRename = async (e: React.FormEvent) => {
        e.preventDefault();
        setSavingName(true);
        const res = await updateWorkspaceProfileApiV1OrganizationsCurrentPatch({
            body: { name: name.trim() },
        }).catch(() => null);
        setSavingName(false);
        if (!res || res.error || !res.data) {
            toast.error(detailFromError(res?.error, "Could not rename the workspace"));
            return;
        }
        setName(res.data.name);
        toast.success("Workspace renamed");
        if (access?.auth_provider === "stack") {
            // Stack caches team names in its client SDK. Fetch them again after the server rename.
            reloadApp();
        } else {
            await refresh();
        }
    };

    const handleRoleChange = async (member: MemberResponse, role: string) => {
        if (role === member.role) return;
        setBusyMemberId(member.user_id);
        const res = await changeMemberRoleApiV1OrganizationsMembersUserIdPatch({
            path: { user_id: member.user_id },
            body: { role },
        }).catch(() => null);
        setBusyMemberId(null);
        if (!res || res.error) {
            toast.error(detailFromError(res?.error, "Could not change the role"));
            return;
        }
        toast.success(`${member.email ?? "Member"} is now ${roleLabel(role)}`);
        await loadMembers();
        // Changing your own role changes what you may do on this page.
        if (member.is_you) await refresh();
    };

    const confirmPending = async () => {
        const action = pending;
        setPending(null);
        if (!action) return;
        if (action.kind === "leave") {
            const res = await leaveWorkspaceApiV1OrganizationsLeavePost().catch(() => null);
            if (!res || res.error) {
                toast.error(detailFromError(res?.error, "Could not leave the workspace"));
                return;
            }
            restartApp();
            return;
        }
        const res = await removeMemberApiV1OrganizationsMembersUserIdDelete({
            path: { user_id: action.member.user_id },
        }).catch(() => null);
        if (!res || res.error) {
            toast.error(detailFromError(res?.error, "Could not remove the member"));
            return;
        }
        toast.success(`${action.member.email ?? "Member"} removed`);
        await loadMembers();
    };

    if (ready && !workspace) {
        return (
            <PageLayout title="Workspace" width="narrow">
                <PageSection title="No workspace">
                    <p className="text-sm text-muted-foreground">
                        Select a workspace from the sidebar, or ask a workspace admin for an invitation.
                    </p>
                    {hasFeature(Feature.MULTI_WORKSPACE) && !workspaceCreationDisabled && (
                        <>
                            <Button onClick={() => setCreateOpen(true)}>Add a workspace</Button>
                            <CreateWorkspaceDialog open={createOpen} onOpenChange={setCreateOpen} />
                        </>
                    )}
                </PageSection>
            </PageLayout>
        );
    }

    return (
        <PageLayout
            title="Workspace"
            description="The people in this workspace and what each of them can do."
        >
            <PageSection
                title={workspace?.name ?? "Workspace"}
                description={workspace ? `Your role: ${roleLabel(workspace.role)}` : undefined}
                actions={hasAccess && (
                    <Button variant="outline" onClick={() => setPending({ kind: "leave" })}>
                        Leave workspace
                    </Button>
                )}
            >
                {canRename ? (
                    <form onSubmit={handleRename} className="flex flex-wrap items-end gap-3">
                        <div className="min-w-56 flex-1 space-y-2">
                            <Label htmlFor="workspace-name">Workspace name</Label>
                            <Input
                                id="workspace-name"
                                value={name}
                                onChange={(e) => setName(e.target.value)}
                                maxLength={80}
                                required
                            />
                        </div>
                        <Button
                            type="submit"
                            variant="outline"
                            disabled={savingName || !name.trim() || name.trim() === workspace?.name}
                        >
                            {savingName ? "Saving..." : "Rename"}
                        </Button>
                    </form>
                ) : null}
            </PageSection>

            {hasAccess && (
                <PageSection
                    title="Multiple workspaces"
                    description="Keep agents, call history and members separate for each team or client. Switch between your workspaces from the sidebar."
                >
                    {!hasFeature(Feature.MULTI_WORKSPACE) ? (
                        <EnterpriseNotice>
                            Creating additional workspaces is included in the Dograh Enterprise plan.
                        </EnterpriseNotice>
                    ) : workspaceCreationDisabled ? (
                        <p className="text-sm text-muted-foreground">
                            Your Stack Auth project restricts workspace creation. Ask your project administrator to create a workspace or enable team creation.
                        </p>
                    ) : (
                        <>
                            <Button onClick={() => setCreateOpen(true)}>Add another workspace</Button>
                            <CreateWorkspaceDialog open={createOpen} onOpenChange={setCreateOpen} />
                        </>
                    )}
                </PageSection>
            )}

            {canReadMembers && (
                <PageSection
                    title="Members"
                    description={`${members.length} ${members.length === 1 ? "person has" : "people have"} access to this workspace.`}
                >
                    {loadError && <p className="text-sm text-destructive">{loadError}</p>}
                    {canManageMembers && !hasFeature(Feature.ROLE_ASSIGNMENT) && members.length > 1 && (
                        <EnterpriseNotice>
                            Changing a member&apos;s role is part of Dograh Enterprise. The roles below
                            stay in effect.
                        </EnterpriseNotice>
                    )}
                    <Table>
                        <TableHeader>
                            <TableRow>
                                <TableHead>Member</TableHead>
                                <TableHead>Role</TableHead>
                                <TableHead>Joined</TableHead>
                                {canManageMembers && hasAccess && <TableHead className="w-12" />}
                            </TableRow>
                        </TableHeader>
                        <TableBody>
                            {members.map((member) => (
                                <TableRow key={member.user_id}>
                                    <TableCell className="font-medium">
                                        {member.email ?? member.display_name ?? `User ${member.user_id}`}
                                        {member.is_you && <Badge variant="outline" className="ml-2">You</Badge>}
                                    </TableCell>
                                    <TableCell>
                                        {canAssignRoles && roles.length > 0 ? (
                                            <MemberRoleSelect
                                                value={member.role}
                                                roles={roles}
                                                onChange={(role) => handleRoleChange(member, role)}
                                                disabled={busyMemberId === member.user_id}
                                                ariaLabel={`Role for ${member.email ?? member.display_name ?? "member"}`}
                                            />
                                        ) : (
                                            roleLabel(member.role)
                                        )}
                                    </TableCell>
                                    <TableCell className="text-muted-foreground">
                                        {member.joined_at ? new Date(member.joined_at).toLocaleDateString() : "—"}
                                    </TableCell>
                                    {canManageMembers && hasAccess && (
                                        <TableCell>
                                            {!member.is_you && (
                                                <Button
                                                    variant="ghost"
                                                    size="icon"
                                                    onClick={() => setPending({ kind: "remove", member })}
                                                    aria-label={`Remove ${member.email ?? member.display_name ?? "member"}`}
                                                >
                                                    <Trash2 className="size-4" />
                                                </Button>
                                            )}
                                        </TableCell>
                                    )}
                                </TableRow>
                            ))}
                        </TableBody>
                    </Table>
                </PageSection>
            )}

            <InvitationsSection roles={roles} />

            <AlertDialog open={pending !== null} onOpenChange={(open) => { if (!open) setPending(null); }}>
                <AlertDialogContent>
                    <AlertDialogHeader>
                        <AlertDialogTitle>
                            {pending?.kind === "leave"
                                ? `Leave ${workspace?.name ?? "this workspace"}?`
                                : `Remove ${pending?.kind === "remove" ? pending.member.email ?? pending.member.display_name ?? "this member" : ""}?`}
                        </AlertDialogTitle>
                        <AlertDialogDescription>
                            {pending?.kind === "leave"
                                ? "You will lose access to its agents, calls and settings until someone invites you again."
                                : "They lose access to this workspace immediately, and API keys they created here stop working."}
                        </AlertDialogDescription>
                    </AlertDialogHeader>
                    <AlertDialogFooter>
                        <AlertDialogCancel>Cancel</AlertDialogCancel>
                        <AlertDialogAction onClick={confirmPending}>
                            {pending?.kind === "leave" ? "Leave workspace" : "Remove member"}
                        </AlertDialogAction>
                    </AlertDialogFooter>
                </AlertDialogContent>
            </AlertDialog>
        </PageLayout>
    );
}
