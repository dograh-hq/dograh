import type { ReactNode } from "react";

import type { RoleInfo } from "@/client/types.gen";
import { PageSection } from "@/components/layout/PageLayout";
import { roleLabel } from "@/lib/access/permissions";

/** Community edition surfaces. The Enterprise build overlays this entry point. */
export function EnterpriseNotice({ children }: { children: ReactNode; showLicenseLink?: boolean }) {
    return <div className="space-y-1 text-sm">
        <p>{children}</p>
        <p className="text-muted-foreground">Install the Dograh Enterprise images to activate your licence.</p>
    </div>;
}

export function InvitationsSection(_props: { roles: RoleInfo[] }) {
    return <PageSection title="Invitations"><EnterpriseNotice>Inviting members is included in Dograh Enterprise.</EnterpriseNotice></PageSection>;
}

export function AcceptInvitation(_props: { token: string }) {
    return <PageSection title="Workspace invitation">This installation needs Dograh Enterprise to accept workspace invitations.</PageSection>;
}

export function CreateWorkspaceDialog(_props: { open: boolean; onOpenChange: (open: boolean) => void }) {
    return null;
}

export function MemberRoleSelect(props: {
    value: string; roles: RoleInfo[]; onChange: (value: string) => void; disabled?: boolean; ariaLabel?: string;
}) {
    return <span>{roleLabel(props.value)}</span>;
}

export function LicenseSection() {
    return null;
}
