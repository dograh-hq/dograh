'use client';

import { useStackApp } from '@stackframe/stack';
import { Loader2, Mail } from 'lucide-react';
import { useRef, useState } from 'react';

import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { uiText } from "@/lib/uiText";

const EMAIL_CODE_LENGTH = 6;

/**
 * Signing in with the code from the email instead of its link, for when the
 * link would open in another browser or on another device. Once signed in, the
 * caller moves on using the updated authentication state.
 */
export function EmailSignInCode({ email, nonce, onBack }: { email: string; nonce: string; onBack: () => void }) {
    const app = useStackApp();
    const [value, setValue] = useState('');
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const pending = useRef(false);
    const complete = value.length === EMAIL_CODE_LENGTH;

    async function signIn(otp: string) {
        if (pending.current) return;
        pending.current = true;
        setBusy(true);
        setError(null);
        let result: Awaited<ReturnType<typeof app.signInWithMagicLink>> | null = null;
        try {
            result = await app.signInWithMagicLink(otp + nonce, { noRedirect: true });
        } catch {
            result = null;
        }
        // Keep the successful attempt pending until the caller sees the signed-in user.
        if (result?.status !== 'ok') {
            pending.current = false;
            setBusy(false);
            setError(uiText("That code didn't work. Check it against the email, or open the link instead."));
            setValue('');
        }
    }

    return <div className="space-y-6">
        <div className="space-y-4">
            <span className="flex size-11 items-center justify-center rounded-full bg-muted text-muted-foreground">
                <Mail className="size-5" aria-hidden />
            </span>
            <div className="space-y-2">
                <h1 className="text-2xl font-semibold tracking-tight">{uiText("Check your email")}</h1>
                <p role="status" className="text-sm leading-6 text-muted-foreground">
                    {uiText("We sent a sign-in email to")} <span className="font-medium text-foreground">{email}</span>{uiText(". Enter the code below, or use the sign-in link in the email.")}
                </p>
            </div>
        </div>
        <form className="space-y-4" onSubmit={event => { event.preventDefault(); if (complete) void signIn(value); }}>
            <div className="space-y-2">
                <Label htmlFor="email-code">{uiText("Code from the email")}</Label>
                <Input id="email-code" autoFocus autoComplete="one-time-code" autoCapitalize="characters" spellCheck={false}
                    inputMode="text" placeholder="XXXXXX" disabled={busy}
                    className="h-12 pl-[0.3em] text-center font-mono text-xl tracking-[0.3em] placeholder:tracking-[0.3em] md:text-xl"
                    value={value} onChange={event => {
                        const next = event.target.value.toUpperCase().replace(/[^A-Z0-9]/g, '').slice(0, EMAIL_CODE_LENGTH);
                        setValue(next);
                        setError(null);
                        // A pasted or fully typed code signs in without another click.
                        if (next.length === EMAIL_CODE_LENGTH) void signIn(next);
                    }} />
            </div>
            {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
            <Button type="submit" className="w-full" disabled={!complete || busy}>
                {busy && <Loader2 className="size-4 animate-spin" aria-hidden />}{busy ? uiText("Signing in…") : uiText("Sign in")}
            </Button>
        </form>
        <Button variant="outline" className="w-full" disabled={busy} onClick={onBack}>{uiText("Use a different email")}</Button>
    </div>;
}
