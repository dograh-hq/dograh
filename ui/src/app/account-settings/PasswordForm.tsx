"use client";

import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useAuth } from "@/lib/auth";
import { uiText } from "@/lib/uiText";

export function PasswordForm({ email, hasPassword }: { email?: string | null; hasPassword: boolean }) {
    const { changePassword, logout } = useAuth();
    const [saving, setSaving] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const [success, setSuccess] = useState(false);
    const [signInRequired, setSignInRequired] = useState(false);

    async function submit(event: React.FormEvent<HTMLFormElement>) {
        event.preventDefault();
        if (saving) return;
        const form = event.currentTarget;
        const fields = new FormData(form);
        const currentPassword = String(fields.get("currentPassword") ?? "");
        const newPassword = String(fields.get("newPassword") ?? "");
        if (Array.from(newPassword).length < 8) {
            setError(uiText("Use at least 8 characters for your new password."));
            return;
        }
        if (newPassword !== fields.get("confirmPassword")) {
            setError(uiText("The new passwords do not match."));
            return;
        }
        if (currentPassword === newPassword) {
            setError(uiText("Choose a different new password."));
            return;
        }

        setSaving(true);
        setError(null);
        try {
            const result = await changePassword(currentPassword, newPassword);
            if (result.error) {
                setError(result.error);
                return;
            }
            form.reset();
            setSuccess(true);
            setSignInRequired(!!result.signInRequired);
        } catch {
            setError(uiText("Could not update your password. Please try again."));
        } finally {
            setSaving(false);
        }
    }

    if (signInRequired) {
        return <>
            <p role="status" className="text-sm">{uiText("Password updated. Please sign in again to refresh your session.")}</p>
            <Button onClick={() => void logout()}>{uiText("Sign in again")}</Button>
        </>;
    }

    return (
        <form method="post" onSubmit={submit} onChange={() => { setError(null); setSuccess(false); }}>
            <fieldset className="space-y-4" disabled={saving}>
                {email && <input type="hidden" name="username" autoComplete="username" value={email} />}
                {hasPassword && (
                    <div className="space-y-2">
                        <Label htmlFor="currentPassword">{uiText("Current password")}</Label>
                        <Input id="currentPassword" name="currentPassword" type="password" autoComplete="current-password" required />
                    </div>
                )}
                <div className="space-y-2">
                    <Label htmlFor="newPassword">{uiText("New password")}</Label>
                    <Input id="newPassword" name="newPassword" type="password" autoComplete="new-password"
                        aria-describedby="password-hint" required />
                    <p id="password-hint" className="text-sm text-muted-foreground">{uiText("Use at least 8 characters.")}</p>
                </div>
                <div className="space-y-2">
                    <Label htmlFor="confirmPassword">{uiText("Confirm new password")}</Label>
                    <Input id="confirmPassword" name="confirmPassword" type="password" autoComplete="new-password" required />
                </div>
                {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
                <div className="flex flex-wrap items-center gap-3">
                    <Button type="submit" disabled={saving}>
                        {saving ? uiText("Saving…") : hasPassword ? uiText("Change password") : uiText("Set password")}
                    </Button>
                    {success && <p role="status" className="text-sm">{uiText("Password updated.")}</p>}
                </div>
            </fieldset>
        </form>
    );
}
