"use client";

import { Trash2, UserPlus } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import {
    leaveWorkspaceApiV1OrganizationsLeavePost,
    listMembersApiV1OrganizationsMembersGet,
    listRolesApiV1OrganizationsRolesGet,
    removeMemberApiV1OrganizationsMembersUserIdDelete,
    updateWorkspaceProfileApiV1OrganizationsCurrentPatch,
} from "@/client/sdk.gen";
import type { MemberResponse, RoleInfo } from "@/client/types.gen";
import { PageLayout, PageSection } from "@/components/layout/PageLayout";
import SpinLoader from "@/components/SpinLoader";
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
import { changeMemberRole, CreateWorkspaceDialog, EnterpriseNotice, InvitationsSection, MemberRoleSelect } from "@/ee";
import { featureAvailability } from "@/lib/access/featureAvailability";
import { Feature, Perm, roleLabel } from "@/lib/access/permissions";
import { detailFromError } from "@/lib/apiError";
import { useAuth } from "@/lib/auth";
import { reloadApp, restartApp } from "@/lib/browserReload";
import { uiText } from "@/lib/uiText";

import { DeleteWorkspaceSection } from "./DeleteWorkspaceSection";

type PendingAction =
    | { kind: "remove"; member: MemberResponse }
    | { kind: "leave" };

export default function WorkspacePage() {
    const { user, loading: authLoading, redirectToLogin } = useAuth();
    const { access, ready, loading: accessLoading, can, hasFeature, refresh } = useAccess();
    const [members, setMembers] = useState<MemberResponse[] | null>(null);
    const [roles, setRoles] = useState<RoleInfo[] | null>(null);
    const [loadError, setLoadError] = useState<string | null>(null);
    const [draftName, setDraftName] = useState<string | null>(null);
    const [createOpen, setCreateOpen] = useState(false);
    const [savingName, setSavingName] = useState(false);
    const [busyMemberId, setBusyMemberId] = useState<number | null>(null);
    const [pending, setPending] = useState<PendingAction | null>(null);
    // Kept apart from `pending` so the dialog's text holds while it animates out.
    const [confirmOpen, setConfirmOpen] = useState(false);
    const hasFetched = useRef(false);

    const workspace = access?.workspace ?? null;
    const name = draftName ?? workspace?.name ?? "";
    const canReadMembers = can(Perm.MEMBERS_READ);
    const canManageMembers = can(Perm.MEMBERS_MANAGE);
    const canAddWorkspace = hasFeature(Feature.MULTI_WORKSPACE);
    const invitationsEnabled = hasFeature(Feature.MEMBER_INVITES);
    const canRename = can(Perm.ORG_MANAGE);
    const canAssignRoles = canManageMembers && hasFeature(Feature.ROLE_ASSIGNMENT);

    useEffect(() => {
        if (!authLoading && !user) redirectToLogin();
    }, [authLoading, user, redirectToLogin]);

    const loadMembers = useCallback(async () => {
        const res = await listMembersApiV1OrganizationsMembersGet().catch(() => null);
        if (!res || res.error || !res.data) {
            setLoadError(detailFromError(res?.error, uiText("Could not load members")));
            return;
        }
        setLoadError(null);
        setMembers(res.data.members);
    }, []);

    useEffect(() => {
        if (authLoading || !user || !ready || !workspace || hasFetched.current) return;
        hasFetched.current = true;
        listRolesApiV1OrganizationsRolesGet()
            .then((res) => setRoles(res.error ? [] : res.data ?? []))
            .catch(() => setRoles([]));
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
            toast.error(detailFromError(res?.error, uiText("Could not rename the workspace")));
            return;
        }
        setDraftName(res.data.name);
        toast.success(uiText("Workspace renamed"));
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
        const res = await changeMemberRole(member.user_id, role).catch(() => null);
        setBusyMemberId(null);
        if (!res || res.error) {
            toast.error(detailFromError(res?.error, uiText("Could not change the role")));
            return;
        }
        toast.success(`${member.email ?? "Member"} is now ${roleLabel(role)}`);
        await loadMembers();
        // Changing your own role changes what you may do on this page.
        if (member.is_you) await refresh();
    };

    const confirmPending = async () => {
        const action = pending;
        setConfirmOpen(false);
        if (!action) return;
        if (action.kind === "leave") {
            const res = await leaveWorkspaceApiV1OrganizationsLeavePost().catch(() => null);
            if (!res || res.error) {
                toast.error(detailFromError(res?.error, uiText("Could not leave the workspace")));
                return;
            }
            restartApp();
            return;
        }
        const res = await removeMemberApiV1OrganizationsMembersUserIdDelete({
            path: { user_id: action.member.user_id },
        }).catch(() => null);
        if (!res || res.error) {
            toast.error(detailFromError(res?.error, uiText("Could not remove the member")));
            return;
        }
        toast.success(`${action.member.email ?? "Member"} removed`);
        await loadMembers();
    };

    if (authLoading || !user || !ready || (accessLoading && !access)) {
        return <SpinLoader label={uiText("Loading workspace…")} />;
    }

    if (!access) {
        return (
            <PageLayout title={uiText("Workspace")} width="narrow">
                <p role="alert" className="text-sm text-destructive">{uiText("Could not load this workspace.")}</p>
                <Button variant="outline" onClick={() => void refresh()}>{uiText("Try again")}</Button>
            </PageLayout>
        );
    }

    if (!workspace) {
        return (
            <PageLayout title={uiText("Workspace")} width="narrow">
                <PageSection title={uiText("No workspace")}>
                    <p className="text-sm text-muted-foreground">
                        {uiText("Select a workspace from the sidebar, or ask a workspace admin for an invitation.")}
                    </p>
                    {canAddWorkspace && (
                        <>
                            <Button onClick={() => setCreateOpen(true)}>{uiText("Add a workspace")}</Button>
                            <CreateWorkspaceDialog open={createOpen} onOpenChange={setCreateOpen} />
                        </>
                    )}
                </PageSection>
            </PageLayout>
        );
    }

    return (
        <PageLayout
            title={uiText("Workspace")}
            description={uiText("The people in this workspace and what each of them can do.")}
            actions={canManageMembers && invitationsEnabled && (
                <Button asChild>
                    <a href="#invitations"><UserPlus aria-hidden />{uiText("Invite members")}</a>
                </Button>
            )}
        >
            <PageSection
                title={workspace.name}
                description={`Your role: ${roleLabel(workspace.role)}`}
                actions={
                    <Button variant="outline" onClick={() => { setPending({ kind: "leave" }); setConfirmOpen(true); }}>
                        {uiText("Leave workspace")}
                    </Button>
                }
            >
                {canRename ? (
                    <form onSubmit={handleRename} className="flex flex-wrap items-end gap-3">
                        <div className="min-w-56 flex-1 space-y-2">
                            <Label htmlFor="workspace-name">{uiText("Workspace name")}</Label>
                            <Input
                                id="workspace-name"
                                value={name}
                                onChange={(e) => setDraftName(e.target.value)}
                                maxLength={80}
                                required
                            />
                        </div>
                        <Button
                            type="submit"
                            variant="outline"
                            disabled={savingName || !name.trim() || name.trim() === workspace.name}
                        >
                            {savingName ? uiText("Saving...") : uiText("Rename")}
                        </Button>
                    </form>
                ) : null}
            </PageSection>

            {canManageMembers && (
                <div id="invitations" tabIndex={-1} className="scroll-mt-24 rounded-xl focus-visible:ring-2 focus-visible:ring-ring">
                    {invitationsEnabled || access.deployment_mode === "oss" ? (
                        <InvitationsSection roles={roles} />
                    ) : (
                        <PageSection title={uiText("Invitations")}>
                            <p className="text-sm text-muted-foreground">{uiText("Invitations are unavailable on this deployment. Contact your administrator.")}</p>
                        </PageSection>
                    )}
                </div>
            )}

            {(canAddWorkspace || access.deployment_mode === "oss") && (
                <PageSection
                    title={uiText("Multiple workspaces")}
                    description={uiText("Keep agents, call history and members separate for each team or client. Switch between your workspaces from the sidebar.")}
                >
                    {!canAddWorkspace ? (
                        <EnterpriseNotice>
                            {featureAvailability(Feature.MULTI_WORKSPACE)}
                        </EnterpriseNotice>
                    ) : (
                        <>
                            <Button onClick={() => setCreateOpen(true)}>{uiText("Add another workspace")}</Button>
                            <CreateWorkspaceDialog open={createOpen} onOpenChange={setCreateOpen} />
                        </>
                    )}
                </PageSection>
            )}

            {canReadMembers && (
                <PageSection
                    title={uiText("Members")}
                    description={members && `${members.length} ${members.length === 1 ? "person has" : "people have"} access to this workspace.`}
                >
                    {loadError && <p role="alert" className="text-sm text-destructive">{loadError}</p>}
                    {canManageMembers && !hasFeature(Feature.ROLE_ASSIGNMENT) && members && members.length > 1 && (
                        <EnterpriseNotice>
                            {featureAvailability(Feature.ROLE_ASSIGNMENT)} {uiText("The roles below stay in effect.")}
                        </EnterpriseNotice>
                    )}
                    <Table>
                        <TableHeader>
                            <TableRow>
                                <TableHead>{uiText("Member")}</TableHead>
                                <TableHead>{uiText("Role")}</TableHead>
                                <TableHead>{uiText("Joined")}</TableHead>
                                {canManageMembers && <TableHead className="w-12" />}
                            </TableRow>
                        </TableHeader>
                        <TableBody>
                            {!members && !loadError && (
                                <TableRow>
                                    <TableCell colSpan={canManageMembers ? 4 : 3}>
                                        <SpinLoader inline label={uiText("Loading members…")} />
                                    </TableCell>
                                </TableRow>
                            )}
                            {members?.map((member) => {
                                // The same rule the API applies: you cannot act on a role you could not grant.
                                const manageable = roles?.find((r) => r.role === member.role)?.assignable ?? false;
                                return (
                                <TableRow key={member.user_id}>
                                    <TableCell className="font-medium">
                                        {member.email ?? member.display_name ?? `User ${member.user_id}`}
                                        {member.is_you && <Badge variant="outline" className="ml-2">{uiText("You")}</Badge>}
                                    </TableCell>
                                    <TableCell>
                                        {canAssignRoles && roles && roles.length > 0 && manageable ? (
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
                                    {canManageMembers && (
                                        <TableCell>
                                            {!member.is_you && manageable && (
                                                <Button
                                                    variant="ghost"
                                                    size="icon"
                                                    onClick={() => { setPending({ kind: "remove", member }); setConfirmOpen(true); }}
                                                    aria-label={`Remove ${member.email ?? member.display_name ?? "member"}`}
                                                >
                                                    <Trash2 className="size-4" />
                                                </Button>
                                            )}
                                        </TableCell>
                                    )}
                                </TableRow>
                                );
                            })}
                        </TableBody>
                    </Table>
                </PageSection>
            )}

            {can(Perm.ORG_OWNERSHIP) && (
                <DeleteWorkspaceSection key={workspace.id} workspace={workspace} />
            )}

            <AlertDialog open={confirmOpen} onOpenChange={setConfirmOpen}>
                <AlertDialogContent>
                    <AlertDialogHeader>
                        <AlertDialogTitle>
                            {pending?.kind === "leave"
                                ? `Leave ${workspace.name}?`
                                : `Remove ${pending?.kind === "remove" ? pending.member.email ?? pending.member.display_name ?? "this member" : ""}?`}
                        </AlertDialogTitle>
                        <AlertDialogDescription>
                            {pending?.kind === "leave"
                                ? uiText("You will lose access to its agents, calls and settings until someone invites you again.")
                                : uiText("They lose access to this workspace immediately, and API keys they created here stop working.")}
                        </AlertDialogDescription>
                    </AlertDialogHeader>
                    <AlertDialogFooter>
                        <AlertDialogCancel>{uiText("Cancel")}</AlertDialogCancel>
                        <AlertDialogAction onClick={confirmPending}>
                            {pending?.kind === "leave" ? uiText("Leave workspace") : uiText("Remove member")}
                        </AlertDialogAction>
                    </AlertDialogFooter>
                </AlertDialogContent>
            </AlertDialog>
        </PageLayout>
    );
}
