"use client";

import type { FC, ReactNode } from "react";

import type { RoleInfo } from "@/client/types.gen";
import { PageLayout, PageSection } from "@/components/layout/PageLayout";
import { ENTERPRISE_UPGRADE_DOC_URL } from "@/constants/documentation";
import { useAccess } from "@/context/AccessContext";
import { DOGRAH_CLOUD_URL, featureAvailability } from "@/lib/access/featureAvailability";
import { Feature, roleLabel } from "@/lib/access/permissions";

/** Community edition surfaces. The Enterprise build overlays this entry point. */
export function EnterpriseNotice({ children }: { children: ReactNode }) {
    const { access } = useAccess();
    // Still shown while access loads or if it fails, so a page is never blank.
    if (access && access.deployment_mode !== "oss") return null;

    return <div className="space-y-1 text-sm">
        <p>{children}</p>
        <p className="text-muted-foreground">
            This install runs the Community edition.{" "}
            <a href={DOGRAH_CLOUD_URL} target="_blank" rel="noreferrer" className="underline underline-offset-4">
                Use Dograh Cloud
            </a>{" "}
            or{" "}
            <a href={ENTERPRISE_UPGRADE_DOC_URL} target="_blank" rel="noreferrer" className="underline underline-offset-4">
                upgrade this install to Enterprise
            </a>.
        </p>
    </div>;
}

export const InvitationsSection: FC<{ roles: RoleInfo[] | null }> = () => (
    <PageSection title="Invitations">
        <EnterpriseNotice>{featureAvailability(Feature.MEMBER_INVITES)}</EnterpriseNotice>
    </PageSection>
);

export const AcceptInvitation: FC<{ token: string }> = () => (
    <div className="space-y-2 text-center">
        <h1 className="text-2xl font-semibold tracking-tight">Workspace invitation</h1>
        <p className="text-sm leading-6 text-muted-foreground">
            This installation needs Dograh Enterprise to accept workspace invitations.
        </p>
    </div>
);

export const CreateWorkspaceDialog: FC<{
    open: boolean;
    onOpenChange: (open: boolean) => void;
}> = () => null;

export function MemberRoleSelect(props: {
    value: string; roles: RoleInfo[]; onChange: (value: string) => void; disabled?: boolean; ariaLabel?: string;
}) {
    return <span>{roleLabel(props.value)}</span>;
}

/** Role changes are an Enterprise route; Community shows roles as text. */
export const changeMemberRole: (userId: number, role: string) => Promise<{ error?: unknown }> =
    async () => ({ error: { detail: featureAvailability(Feature.ROLE_ASSIGNMENT) } });

export function LicenseSection() {
    const { access } = useAccess();
    if (access?.deployment_mode !== "oss") return null;

    return (
        <div id="licence" className="scroll-mt-24">
            <PageSection title="Licence">
                <p className="text-sm">This installation runs Dograh Community. To activate Dograh Enterprise, follow the{" "}
                    <a href={ENTERPRISE_UPGRADE_DOC_URL} target="_blank" rel="noreferrer" className="underline underline-offset-4">
                        Enterprise upgrade guide
                    </a>.
                </p>
            </PageSection>
        </div>
    );
}

export const LiveCallsLayout: FC<{ children: ReactNode }> = ({ children }) => <>{children}</>;

export const LiveCalls: FC<{ runId?: number }> = () => {
    const { access } = useAccess();
    const hosted = access && access.deployment_mode !== "oss";

    return (
        <PageLayout title="Live Calls" description="Listen to calls in progress, take over from the agent, or end a call.">
            <PageSection title="Live call monitoring">
                {hosted ? (
                    <p className="text-sm text-muted-foreground">Live call monitoring is unavailable on this deployment. Contact your administrator.</p>
                ) : (
                    <EnterpriseNotice>{featureAvailability(Feature.LIVE_CALLS)}</EnterpriseNotice>
                )}
            </PageSection>
        </PageLayout>
    );
};

export function Leads({ contactId }: { contactId?: string }) {
    const notice = (
        <PageSection title="All Leads">
            <EnterpriseNotice>{featureAvailability(Feature.CONTACT_HUB)}</EnterpriseNotice>
        </PageSection>
    );
    return contactId ? <PageLayout title="Contact">{notice}</PageLayout> : notice;
}
