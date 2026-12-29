"use client";

import { type CurrentUser, type ProjectConfig, useStackApp } from "@stackframe/stack";
import { useEffect, useState } from "react";

import { PageSection } from "@/components/layout/PageLayout";
import SpinLoader from "@/components/SpinLoader";
import { Button } from "@/components/ui/button";
import { uiText } from "@/lib/uiText";

import { AuthenticatorSetup } from "./AuthenticatorSetup";
import { PasswordForm } from "./PasswordForm";

export function StackSignInSettings({ user }: { user: CurrentUser }) {
    const project = useStackApp().useProject();
    const emails = user.useContactChannels().filter(channel => channel.type === "email" && channel.usedForAuth);
    const verified = emails.some(channel => channel.isVerified);
    const passwordEmail = project.config.credentialEnabled ? emails[0] : undefined;
    const canSignInWithEmail = (!!passwordEmail && user.hasPassword) ||
        (verified && user.otpAuthEnabled && project.config.magicLinkEnabled);

    return <>
        <PageSection title={uiText("Password")}>
            {passwordEmail ? (
                <PasswordForm email={passwordEmail.value} hasPassword={user.hasPassword} />
            ) : (
                <p className="text-sm text-muted-foreground">
                    {uiText("Password sign-in is unavailable for this account. Continue using your usual sign-in method.")}
                </p>
            )}
        </PageSection>

        {project.config.passkeyEnabled && (
            <PageSection title={uiText("Passkey")} description={uiText("Sign in with your fingerprint, face, device PIN or security key.")}>
                {user.passkeyAuthEnabled ? (
                    <>
                        <p role="status" className="text-sm">{uiText("A passkey is registered for your account.")}</p>
                        <RemovePasskey user={user} config={project.config} canSignInWithEmail={canSignInWithEmail} />
                    </>
                ) : verified ? (
                    <AddPasskey user={user} />
                ) : emails.length > 0 ? (
                    <p className="text-sm">{uiText("Verify a sign-in email address before adding a passkey.")}</p>
                ) : (
                    <p className="text-sm">{uiText("You need an email address enabled for sign-in to add a passkey.")}</p>
                )}
            </PageSection>
        )}

        <PageSection title={uiText("Two-factor authentication")} description={uiText("Use a six-digit code from your authenticator app when you sign in.")}>
            {user.isMultiFactorRequired ? (
                <>
                    <p role="status" className="text-sm">{uiText("Two-factor authentication is on.")}</p>
                    <ConfirmDisable
                        label={uiText("Turn off two-factor authentication")}
                        warning={uiText("You will no longer need an authenticator code to sign in.")}
                        onConfirm={() => user.update({ totpMultiFactorSecret: null })}
                    />
                </>
            ) : (
                <AuthenticatorSetup user={user} issuer={project.displayName} />
            )}
        </PageSection>
    </>;
}

function AddPasskey({ user }: { user: CurrentUser }) {
    const [pending, setPending] = useState(false);
    const [error, setError] = useState("");

    async function register() {
        if (!window.isSecureContext || !window.PublicKeyCredential || !navigator.credentials?.create) {
            setError(uiText("Open this page over HTTPS in a browser that supports passkeys."));
            return;
        }
        setPending(true);
        setError("");
        try {
            const result = await user.registerPasskey();
            if (result.status === "error") {
                setError(result.error.humanReadableMessage || uiText("Passkey setup did not finish. Please try again."));
            }
        } catch {
            setError(uiText("Could not add a passkey. Please try again."));
        } finally {
            setPending(false);
        }
    }

    return <>
        <Button type="button" disabled={pending} onClick={register}>
            {pending ? uiText("Waiting for your device…") : uiText("Add passkey")}
        </Button>
        {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
    </>;
}

function RemovePasskey({ user, config, canSignInWithEmail }: {
    user: CurrentUser;
    config: ProjectConfig;
    canSignInWithEmail: boolean;
}) {
    const checkOAuth = !canSignInWithEmail && config.oauthProviders.length > 0;
    const [oauth, setOAuth] = useState<"checking" | "available" | "unavailable" | "error">("checking");

    // A failed provider lookup should block removal without breaking the rest of the page.
    useEffect(() => {
        if (!checkOAuth) return;
        let active = true;
        setOAuth("checking");
        user.listOAuthProviders().then(providers => {
            if (!active) return;
            const available = providers.some(provider =>
                provider.allowSignIn && config.oauthProviders.some(enabled => enabled.id === provider.id)
            );
            setOAuth(available ? "available" : "unavailable");
        }, () => {
            if (active) setOAuth("error");
        });
        return () => { active = false; };
    }, [checkOAuth, config.oauthProviders, user]);

    if (checkOAuth && oauth === "checking") return <SpinLoader inline label={uiText("Checking other sign-in methods…")} />;
    if (checkOAuth && oauth === "error") {
        return <p role="alert" className="text-sm text-destructive">{uiText("Could not check other sign-in methods. Refresh to try again.")}</p>;
    }
    const canSignInWithOAuth = checkOAuth && oauth === "available";
    if (!canSignInWithEmail && !canSignInWithOAuth) {
        return <p className="text-sm text-muted-foreground">{uiText("Set up another sign-in method before removing your passkey.")}</p>;
    }
    return <ConfirmDisable
        label={uiText("Remove passkey")}
        warning={uiText("You will need another sign-in method. You can also delete the saved passkey from your device or password manager.")}
        onConfirm={() => user.update({ passkeyAuthEnabled: false })}
    />;
}

function ConfirmDisable({ label, warning, onConfirm }: { label: string; warning: string; onConfirm: () => Promise<void> }) {
    const [state, setState] = useState<"idle" | "confirm" | "saving" | "error">("idle");

    async function disable() {
        setState("saving");
        try {
            await onConfirm();
            setState("idle");
        } catch {
            setState("error");
        }
    }

    if (state === "idle") {
        return <Button variant="outline" onClick={() => setState("confirm")}>{label}</Button>;
    }
    return <fieldset disabled={state === "saving"} className="space-y-3 text-sm">
        <legend className="font-medium">{label}?</legend>
        <p>{warning}</p>
        {state === "error" && <p role="alert" className="text-destructive">{uiText("Could not save this change. Please try again.")}</p>}
        <div className="flex flex-wrap gap-2">
            <Button variant="destructive" onClick={disable}>{state === "saving" ? uiText("Saving…") : uiText("Confirm")}</Button>
            <Button variant="outline" onClick={() => setState("idle")}>{uiText("Cancel")}</Button>
        </div>
    </fieldset>;
}
