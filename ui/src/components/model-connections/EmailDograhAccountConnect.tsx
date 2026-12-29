"use client";

import { Loader2 } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";

import { confirmDograhEmailConnect, startDograhEmailConnect, verifyDograhEmailConnect } from "@/client/sdk.gen";
import type { AccountConnectPoll, EmailConnectStart } from "@/client/types.gen";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { detailFromError } from "@/lib/apiError";
import { uiText } from "@/lib/uiText";

type Props = {
    initialEmail: string;
    ready: boolean;
    onConnected: () => Promise<void> | void;
    onPendingChange?: (pending: boolean) => void;
};

export function EmailDograhAccountConnect({ initialEmail, ready, onConnected, onPendingChange }: Props) {
    const fieldId = useId();
    const codeInput = useRef<HTMLInputElement>(null);
    const [email, setEmail] = useState(initialEmail);
    const [code, setCode] = useState("");
    const [step, setStep] = useState<"email" | "code" | "connected">("email");
    const [request, setRequest] = useState<EmailConnectStart | null>(null);
    const [verifiedTeam, setVerifiedTeam] = useState<string | null>(null);
    const [result, setResult] = useState<AccountConnectPoll | null>(null);
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const [resendAt, setResendAt] = useState(0);
    const [expiresAt, setExpiresAt] = useState(0);
    const [now, setNow] = useState(Date.now());
    const generation = useRef(0);
    const abort = useRef<AbortController | null>(null);
    const pendingCallback = useRef(onPendingChange);
    pendingCallback.current = onPendingChange;
    const pending = busy || step === "code";

    useEffect(() => {
        pendingCallback.current?.(pending);
    }, [pending]);
    useEffect(() => {
        // A new code should replace the rejected one, including on paste.
        if (error && !busy && codeInput.current) {
            codeInput.current.focus();
            codeInput.current.select();
        }
    }, [error, busy]);
    useEffect(() => () => {
        generation.current++;
        abort.current?.abort();
        pendingCallback.current?.(false);
    }, []);
    useEffect(() => {
        if (!request) return;
        const timer = setInterval(() => setNow(Date.now()), 1000);
        return () => clearInterval(timer);
    }, [request]);
    useEffect(() => {
        if (!expiresAt || now < expiresAt || step === "connected") return;
        generation.current++;
        abort.current?.abort();
        setBusy(false);
        setRequest(null);
        setVerifiedTeam(null);
        setExpiresAt(0);
        setStep("email");
        setError(uiText("Your verification code has expired. Request a new code."));
    }, [expiresAt, now, step]);

    const reset = () => {
        generation.current++;
        abort.current?.abort();
        setBusy(false);
        setRequest(null);
        setVerifiedTeam(null);
        setCode("");
        setExpiresAt(0);
        setError(null);
        setStep("email");
    };

    const run = async (action: (id: number, signal: AbortSignal) => Promise<void>) => {
        if (busy || !ready) return;
        const id = ++generation.current;
        abort.current = new AbortController();
        setBusy(true);
        setError(null);
        try { await action(id, abort.current.signal); }
        catch (cause) {
            if (id === generation.current) setError(cause instanceof Error ? cause.message : uiText("Unable to connect. Please retry."));
        } finally {
            if (id === generation.current) setBusy(false);
        }
    };

    const send = () => run(async (id, signal) => {
        // A resend replaces the old challenge; its deadline must not cancel
        // the new request while email delivery is still in flight.
        setRequest(null);
        setExpiresAt(0);
        setVerifiedTeam(null);
        setCode("");
        setStep("email");
        const response = await startDograhEmailConnect({ body: { email: email.trim(), install_url: window.location.origin }, signal });
        if (id !== generation.current) return;
        if (response.error || !response.data) throw new Error(detailFromError(response.error, uiText("Unable to send a verification code. Please try again.")));
        setRequest(response.data);
        setVerifiedTeam(null);
        setCode("");
        setResendAt(Date.now() + 60000);
        setExpiresAt(Date.now() + response.data.expires_in * 1000);
        setNow(Date.now());
        setStep("code");
    });

    const verify = () => run(async (id, signal) => {
        if (!request) return;
        let teamId = verifiedTeam;
        if (!teamId) {
            const verification = await verifyDograhEmailConnect({ body: { device_code: request.device_code, code: code.trim() }, signal });
            if (id !== generation.current) return;
            if (verification.error || !verification.data) throw new Error(detailFromError(verification.error, uiText("Unable to verify the code.")));
            teamId = verification.data.selected_team?.id ?? null;
            if (!teamId) throw new Error(uiText("Unable to find your selected Dograh account. Please try again."));
            setVerifiedTeam(teamId);
        }
        const response = await confirmDograhEmailConnect({ body: { device_code: request.device_code, team_id: teamId }, signal });
        if (id !== generation.current) return;
        if (response.error || !response.data) throw new Error(detailFromError(response.error, uiText("Unable to finish connecting. Please try again.")));
        if (response.data.status !== "connected") throw new Error("This connection request has ended. Request a new code.");
        setResult(response.data);
        setRequest(null);
        setStep("connected");
        await onConnected();
    });

    if (step === "connected") return <p role="status" className="text-sm">{uiText("Connected to")} {result?.team_name || uiText("your Dograh account")}{uiText(". Dograh models will use this account's credits.")}</p>;

    const enteringCode = step === "code" && !verifiedTeam;
    return <form className="@container max-w-xl space-y-3" onSubmit={event => {
        event.preventDefault();
        if (step === "email") void send();
        else void verify();
    }}>
        {enteringCode && <p id={`${fieldId}-destination`} className="text-sm">
            {uiText("We sent a 6-digit code to")} <span className="font-medium [overflow-wrap:anywhere]">{email.trim()}</span>.
        </p>}
        {verifiedTeam && <p role="status" className="text-sm">
            {busy ? uiText("Email verified. Connecting your Dograh account…") : uiText("Your email is verified. Retry to finish connecting.")}
        </p>}
        <div className="flex flex-col gap-3 @md:flex-row @md:items-end">
            {step === "email" && <div className="min-w-0 space-y-2 @md:flex-1">
                <Label htmlFor={`${fieldId}-email`}>{uiText("Email address")}</Label>
                <Input id={`${fieldId}-email`} type="email" required maxLength={254} autoComplete="email"
                    placeholder="you@example.com" value={email} disabled={busy || !ready} className="h-10"
                    onChange={event => { setEmail(event.target.value); setError(null); }} />
            </div>}
            {enteringCode && <div className="min-w-0 space-y-2 @md:flex-1">
                <Label htmlFor={`${fieldId}-code`}>{uiText("Verification code")}</Label>
                <Input ref={codeInput} id={`${fieldId}-code`} aria-describedby={`${fieldId}-destination`}
                    aria-invalid={Boolean(error)} autoComplete="one-time-code"
                    inputMode="numeric" autoFocus pattern="[0-9]{6}" required value={code} disabled={busy}
                    className="h-10 font-mono tracking-widest"
                    onChange={event => { setCode(event.target.value.replace(/\D/g, "").slice(0, 6)); setError(null); }} />
            </div>}
            <Button type="submit" className="h-10" disabled={busy || !ready || (enteringCode && code.length !== 6)}>
                {busy && <Loader2 aria-hidden="true" className="animate-spin" />}
                {step === "email" ? (busy ? uiText("Sending…") : uiText("Send verification code"))
                    : verifiedTeam ? (busy ? uiText("Connecting…") : uiText("Retry connection"))
                    : (busy ? uiText("Verifying…") : uiText("Verify email"))}
            </Button>
        </div>
        {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
        {enteringCode ? <div className="flex flex-wrap items-center justify-between gap-x-3">
            <Button type="button" variant="link" className="px-0" onClick={reset}>{uiText("Change email")}</Button>
            <Button type="button" variant="link" className="px-0" disabled={busy || now < resendAt} onClick={() => void send()}>
                {uiText("Resend code")}{now < resendAt ? ` (${Math.ceil((resendAt - now) / 1000)}s)` : ""}
            </Button>
        </div> : (busy || verifiedTeam) && <Button type="button" variant="link" className="px-0" onClick={reset}>
            {uiText("Cancel")}
        </Button>}
    </form>;
}
