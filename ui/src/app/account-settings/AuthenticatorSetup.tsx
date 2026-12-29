"use client";

import { createTOTPKeyURI, verifyTOTP } from "@oslojs/otp";
import type { CurrentUser } from "@stackframe/stack";
import Image from "next/image";
import QRCode from "qrcode";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { uiText } from "@/lib/uiText";

// Match Stack's authenticator enrollment and sign-in challenge.
const PERIOD = 30;
const DIGITS = 6;

type Setup = { secret: Uint8Array; qrCode: string; manualKey: string | null };

export function AuthenticatorSetup({ user, issuer }: { user: CurrentUser; issuer: string }) {
    const [setup, setSetup] = useState<Setup | null>(null);
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState("");

    async function start() {
        setBusy(true);
        setError("");
        try {
            const secret = crypto.getRandomValues(new Uint8Array(20));
            const uri = createTOTPKeyURI(issuer, user.primaryEmail ?? user.id, secret, PERIOD, DIGITS);
            // Render locally. The QR code contains the account's shared secret.
            const qrCode = await QRCode.toDataURL(uri, { width: 224 });
            setSetup({ secret, qrCode, manualKey: new URL(uri).searchParams.get("secret") });
        } catch {
            setError(uiText("Could not start authenticator setup. Please try again."));
        } finally {
            setBusy(false);
        }
    }

    async function enable(event: React.FormEvent<HTMLFormElement>) {
        event.preventDefault();
        if (!setup || busy) return;
        const code = String(new FormData(event.currentTarget).get("code")).trim();
        if (!verifyTOTP(setup.secret, PERIOD, DIGITS, code)) {
            setError(uiText("Incorrect code. Enter the current six-digit code from your authenticator app."));
            return;
        }
        setBusy(true);
        setError("");
        try {
            await user.update({ totpMultiFactorSecret: setup.secret });
            setSetup(null);
        } catch {
            setError(uiText("Could not enable two-factor authentication. Please try again."));
        } finally {
            setBusy(false);
        }
    }

    if (!setup) return <>
        <Button type="button" onClick={start} disabled={busy}>
            {busy ? uiText("Preparing…") : uiText("Set up two-factor authentication")}
        </Button>
        {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
    </>;

    return (
        <form method="post" onSubmit={enable} className="ph-no-capture rr-block" data-private>
            <fieldset disabled={busy} className="space-y-4 text-sm">
                <p>{uiText("Scan this QR code with your authenticator app. Keep access to the app for future sign-ins.")}</p>
                <Image unoptimized src={setup.qrCode} alt={uiText("Authenticator setup QR code")} width={224} height={224} />
                {setup.manualKey && (
                    <details>
                        <summary className="cursor-pointer">{uiText("Can’t scan? Enter the setup key manually")}</summary>
                        <code className="mt-2 block select-all break-all">{setup.manualKey}</code>
                    </details>
                )}
                <div className="space-y-2">
                    <Label htmlFor="authenticator-code">{uiText("Six-digit code")}</Label>
                    <Input id="authenticator-code" name="code" inputMode="numeric" autoComplete="one-time-code"
                        maxLength={DIGITS} required className="max-w-44" onChange={() => setError("")} />
                </div>
                {error && <p role="alert" className="text-destructive">{error}</p>}
                <div className="flex flex-wrap gap-2">
                    <Button type="submit">{busy ? uiText("Saving…") : uiText("Verify and enable")}</Button>
                    <Button type="button" variant="outline" onClick={() => { setSetup(null); setError(""); }}>{uiText("Cancel")}</Button>
                </div>
            </fieldset>
        </form>
    );
}
