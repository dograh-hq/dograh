"use client";

import { type CurrentUser, useStackApp } from "@stackframe/stack";
import Link from "next/link";
import { Suspense, useEffect } from "react";

import { VerifyEmail } from "@/components/auth/VerifyEmail";
import { PageLayout, PageSection } from "@/components/layout/PageLayout";
import SpinLoader from "@/components/SpinLoader";
import { Button } from "@/components/ui/button";
import { useAuth } from "@/lib/auth";
import { accountProfile } from "@/lib/auth/profile";

import { PasswordForm } from "./PasswordForm";

function StackPasswordSettings({ user }: { user: CurrentUser }) {
    const project = useStackApp().useProject();
    const channels = user.useContactChannels();
    const email = channels.find(channel => channel.type === "email" && channel.usedForAuth);
    if (!project.config.credentialEnabled || !email) {
        return <p className="text-sm text-muted-foreground">
            Password sign-in is unavailable for this account. Continue using your usual sign-in method.
        </p>;
    }
    return <PasswordForm email={email.value} hasPassword={user.hasPassword} />;
}

export default function AccountSettingsPage() {
    const { user, loading, redirectToLogin, logout } = useAuth();
    useEffect(() => {
        if (!loading && !user) redirectToLogin();
    }, [loading, user, redirectToLogin]);

    if (loading || !user) return <SpinLoader label="Loading account…" />;
    const { name, email } = accountProfile(user);
    const stackUser = "primaryEmail" in user ? user : null;

    return (
        <PageLayout title="Account Settings" width="narrow">
            <PageSection title="Profile" actions={
                <Button variant="outline" size="sm" onClick={() => void logout()}>Sign out</Button>
            }>
                <dl className="space-y-3 text-sm">
                    {name && name !== email && (
                        <div>
                            <dt className="text-muted-foreground">Name</dt>
                            <dd className="break-words">{name}</dd>
                        </div>
                    )}
                    <div>
                        <dt className="text-muted-foreground">Email</dt>
                        <dd className="break-all">{email || "No email address"}</dd>
                    </div>
                </dl>
                {stackUser && email && !stackUser.primaryEmailVerified && <VerifyEmail user={stackUser} />}
            </PageSection>

            <PageSection
                title="Password"
                key={user.id}
                description={!stackUser && "Changing your password signs you out on other devices."}
            >
                {stackUser ? (
                    <Suspense fallback={<SpinLoader inline label="Loading password settings…" />}>
                        <StackPasswordSettings user={stackUser} />
                    </Suspense>
                ) : (
                    <PasswordForm email={email} hasPassword />
                )}
            </PageSection>

            <Link href="/workspace" className="inline-block text-sm font-medium underline-offset-4 hover:underline">
                Manage workspaces
            </Link>
        </PageLayout>
    );
}
