"use client";

import { toast } from "sonner";

import { PageSection } from "@/components/layout/PageLayout";
import { useAccess } from "@/context/AccessContext";
import { useAppConfig } from "@/context/AppConfigContext";
import { useDograhAccount } from "@/context/DograhAccountContext";
import { useOrgConfig } from "@/context/OrgConfigContext";
import { Perm } from "@/lib/access/permissions";
import { useAuth } from "@/lib/auth";
import { uiText } from "@/lib/uiText";

import { EmailDograhAccountConnect } from "./EmailDograhAccountConnect";

type ConnectProps = {
    onConnected: () => Promise<void> | void;
    // True while email verification or account confirmation is in progress.
    onPendingChange?: (pending: boolean) => void;
};

/** Offer email setup where a workspace owner would otherwise need a service key. */
export function DograhProviderSetup({ reload }: { reload: () => Promise<void> }) {
    const { config } = useAppConfig();
    const { can } = useAccess();
    if (config?.deploymentMode !== "oss" || !can(Perm.CREDENTIALS_MANAGE)) return null;
    return <SelfHostedSetup reload={reload} />;
}

function SelfHostedSetup({ reload }: { reload: () => Promise<void> }) {
    const { status, refresh } = useDograhAccount();
    const { refreshConfig } = useOrgConfig();
    if (status !== "missing" && status !== "invalid") return null;
    return <PageSection title={uiText("Dograh-managed models")}
        description={status === "invalid"
            ? uiText("Verify your email to reconnect Dograh models.")
            : uiText("Verify your email to add Dograh as a provider for this workspace. No service key to copy.")}>
        <DograhAccountConnectFlow onConnected={async () => {
            toast.success(uiText("Dograh account connected"));
            await Promise.all([reload(), refreshConfig(), refresh()]);
        }} />
    </PageSection>;
}

/**
 * Reset email verification when the local user or organization changes.
 * Service keys are collected and stored by the backend.
 */
export function DograhAccountConnectFlow({ onConnected, onPendingChange }: ConnectProps) {
    const { user, loading } = useAuth();
    const { orgContext, loading: organizationLoading } = useOrgConfig();
    const organization = orgContext?.organization_id;
    const email = user && ('primaryEmail' in user ? user.primaryEmail : 'email' in user ? user.email : '');
    return <div className="space-y-3">
        {!loading && !organizationLoading && user && organization == null && <p role="status" className="text-sm text-muted-foreground">{uiText("Select an organization to connect Dograh models.")}</p>}
        <EmailDograhAccountConnect key={`${user?.id}:${organization}`} initialEmail={email || ''} ready={!loading && !organizationLoading && Boolean(user) && organization != null} onConnected={onConnected} onPendingChange={onPendingChange} />
    </div>;
}
