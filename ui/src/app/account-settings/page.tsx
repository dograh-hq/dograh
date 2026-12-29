"use client";

import Link from "next/link";
import { Suspense, useEffect } from "react";

import { VerifyEmail } from "@/components/auth/VerifyEmail";
import { PageLayout, PageSection } from "@/components/layout/PageLayout";
import SpinLoader from "@/components/SpinLoader";
import { Button } from "@/components/ui/button";
import { useAuth } from "@/lib/auth";
import { accountProfile } from "@/lib/auth/profile";
import { uiText } from "@/lib/uiText";

import { PasswordForm } from "./PasswordForm";
import { StackSignInSettings } from "./StackSignInSettings";

export default function AccountSettingsPage() {
    const { user, loading, redirectToLogin, logout } = useAuth();
    useEffect(() => {
        if (!loading && !user) redirectToLogin();
    }, [loading, user, redirectToLogin]);

    if (loading || !user) return <SpinLoader label={uiText("Loading account…")} />;
    const { name, email } = accountProfile(user);
    const stackUser = "primaryEmail" in user ? user : null;

    return (
        <PageLayout title={uiText("Account Settings")} width="narrow">
            <PageSection title={uiText("Profile")} actions={
                <Button variant="outline" size="sm" onClick={() => void logout()}>{uiText("Sign out")}</Button>
            }>
                <dl className="space-y-3 text-sm">
                    {name && name !== email && (
                        <div>
                            <dt className="text-muted-foreground">{uiText("Name")}</dt>
                            <dd className="break-words">{name}</dd>
                        </div>
                    )}
                    <div>
                        <dt className="text-muted-foreground">Email</dt>
                        <dd className="break-all">{email || uiText("No email address")}</dd>
                    </div>
                </dl>
                {stackUser && email && !stackUser.primaryEmailVerified && <VerifyEmail user={stackUser} />}
            </PageSection>

            {stackUser ? (
                <Suspense key={user.id} fallback={<SpinLoader inline label={uiText("Loading sign-in settings…")} />}>
                    <StackSignInSettings user={stackUser} />
                </Suspense>
            ) : (
                <PageSection title={uiText("Password")} key={user.id} description={uiText("Changing your password signs you out on other devices.")}>
                    <PasswordForm email={email} hasPassword />
                </PageSection>
            )}

            <Link href="/workspace" className="inline-block text-sm font-medium underline-offset-4 hover:underline">
                {uiText("Manage workspaces")}
            </Link>
        </PageLayout>
    );
}
