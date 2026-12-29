'use client';

import { useStackApp, useUser } from '@stackframe/stack';
import {
    ArrowRight,
    Check,
    CheckCircle2,
    Copy,
    ExternalLink,
    KeyRound,
    Loader2,
    type LucideIcon,
    Mail,
} from 'lucide-react';
import Link from 'next/link';
import { useRef, useState } from 'react';

import { createServiceKeyApiV1UserServiceKeysPost } from '@/client/sdk.gen';
import { EmailSignInCode } from '@/components/auth/EmailSignInCode';
import { VerifyEmail } from '@/components/auth/VerifyEmail';
import { BrandLogo } from '@/components/BrandLogo';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { useAppConfig } from '@/context/AppConfigContext';
import { detailFromError } from '@/lib/apiError';
import { useAuth } from '@/lib/auth';
import { copyTextToClipboard } from '@/lib/clipboard';
import { uiText } from "@/lib/uiText";
import { cn } from '@/lib/utils';

function ServiceKeySteps({ step, complete = false }: { step: number; complete?: boolean }) {
    return <ol aria-label={uiText("Service key setup")} className="grid grid-cols-3 gap-3">
        {['Email', 'Verify', uiText("Service key")].map((label, index) => {
            const number = index + 1;
            const done = complete || number < step;
            return <li key={label} aria-current={!complete && number === step ? 'step' : undefined}
                className={cn('flex items-center gap-2 border-t-2 pt-3 text-xs',
                    number <= step ? 'border-cta text-foreground' : 'border-border text-muted-foreground')}>
                <span className={cn('flex size-5 shrink-0 items-center justify-center rounded-full text-[10px] font-medium',
                    done ? 'bg-cta/15 text-cta' : number === step ? 'bg-foreground text-background' : 'bg-muted')}>
                    {done ? <Check className="size-3" aria-hidden /> : number}
                </span>
                <span>{label}</span>
            </li>;
        })}
    </ol>;
}

function ServiceKeyHeading({ title, description, icon: Icon = KeyRound, success = false }: {
    title: string; description: string; icon?: LucideIcon; success?: boolean;
}) {
    return <div className="space-y-4">
        <span className={cn('flex size-11 items-center justify-center rounded-xl',
            success ? 'bg-emerald-500/10 text-emerald-600 dark:text-emerald-400' : 'bg-cta/10 text-cta')}>
            <Icon className="size-5" aria-hidden />
        </span>
        <div className="space-y-2">
            <h1 className="text-2xl font-semibold tracking-tight">{title}</h1>
            <p className="text-sm leading-6 text-muted-foreground">{description}</p>
        </div>
    </div>;
}

function VerifiedServiceKeyForm() {
    const app = useStackApp();
    const user = useUser();
    const auth = useAuth();
    const [email, setEmail] = useState('');
    const [nonce, setNonce] = useState<string | null>(null);
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const [key, setKey] = useState<string | null>(null);
    const [copied, setCopied] = useState(false);
    const pending = useRef(false);
    const verified = Boolean(user?.primaryEmail && user.primaryEmailVerified);

    async function sendEmail(event: React.FormEvent) {
        event.preventDefault();
        if (pending.current) return;
        pending.current = true;
        setBusy(true);
        setError(null);
        try {
            const result = await app.sendMagicLinkEmail(email.trim(), {
                callbackUrl: `${window.location.origin}/handler/magic-link-callback?after_auth_return_to=%2Fget-service-key`,
            });
            if (result.status === 'error') throw new Error(uiText("Unable to send the email. Please try again shortly."));
            setNonce(result.data.nonce);
        } catch {
            setError(uiText("Unable to send the email. Please try again shortly."));
        } finally {
            pending.current = false;
            setBusy(false);
        }
    }

    async function createKey() {
        if (pending.current || key || auth.loading || !auth.isAuthenticated || !verified) return;
        pending.current = true;
        setBusy(true);
        setError(null);
        try {
            const token = await auth.getAccessToken();
            const result = await createServiceKeyApiV1UserServiceKeysPost({
                body: { name: 'OSS Dograh provider' },
                headers: { Authorization: `Bearer ${token}` },
            });
            if (result.error) throw new Error(detailFromError(result.error, uiText("Unable to create a service key.")));
            if (!result.data?.service_key) throw new Error(uiText("Unable to create a service key."));
            setKey(result.data.service_key);
        } catch (cause) {
            setError(cause instanceof Error ? cause.message : uiText("Unable to create a service key."));
        } finally {
            pending.current = false;
            setBusy(false);
        }
    }

    if (!user && nonce !== null) {
        return <div className="space-y-7">
            <ServiceKeySteps step={2} />
            <EmailSignInCode email={email.trim()} nonce={nonce} onBack={() => setNonce(null)} />
        </div>;
    }

    return <div className="space-y-7">
        <ServiceKeySteps step={verified ? 3 : user ? 2 : 1} complete={Boolean(key)} />
        <ServiceKeyHeading
            title={key ? uiText("Your service key is ready") : verified ? (user?.selectedTeam ? uiText("Create your service key") : uiText("Choose a billing account")) : user ? uiText("Verify your email") : uiText("Get your service key")}
            description={key ? uiText("Copy your key before leaving this page. It will only be shown once.")
                : verified ? (user?.selectedTeam ? uiText("Use this account to connect your self-hosted installation to Dograh models.") : uiText("Select or create a team in your Dograh account, then return here to create your key."))
                    : user ? uiText("Verify the email on your Dograh account before creating a service key.")
                        : uiText("Connect your self-hosted installation to Dograh’s voice models. Start with your email.")}
            icon={key ? CheckCircle2 : user && !verified ? Mail : KeyRound} success={Boolean(key)}
        />
        {error && <p role="alert" className="rounded-lg border border-destructive/20 bg-destructive/5 p-3 text-sm text-destructive">{error}</p>}
        {key ? <div className="space-y-5 ph-no-capture" data-private>
            <div className="space-y-3 rounded-xl border bg-muted/20 p-4">
                <Label htmlFor="service-key">{uiText("Your service key")}</Label>
                <Input id="service-key" readOnly value={key} autoComplete="off" className="h-11 bg-background font-mono text-sm" onFocus={event => event.target.select()} />
                <Button className="h-11 w-full" onClick={async () => {
                try { await copyTextToClipboard(key); setCopied(true); }
                catch { setError(uiText("Copy the key from the field above.")); }
                }}>{copied ? <Check aria-hidden /> : <Copy aria-hidden />}{copied ? uiText("Copied") : uiText("Copy key")}</Button>
            </div>
            <div className="space-y-3">
                <h2 className="text-sm font-medium">{uiText("In your self-hosted installation")}</h2>
                <ol className="list-decimal space-y-2 pl-4 text-sm leading-6 text-muted-foreground marker:text-foreground">
                    <li>{uiText("Open")} <strong className="font-medium text-foreground">{uiText("Providers")}</strong> {uiText("and add a Dograh provider.")}</li>
                    <li>{uiText("Paste your Service Key and save the connection.")}</li>
                    <li>{uiText("Select the provider in your model configuration.")}</li>
                </ol>
            </div>
            <p className="border-t pt-4 text-xs leading-5 text-muted-foreground">{uiText("This key shares your team’s billing balance. Creating another key does not add trial credits.")}</p>
        </div> : verified ? <div className="space-y-5">
            <dl className="divide-y rounded-xl border bg-muted/20 px-4">
                <div className="space-y-1 py-3">
                    <dt className="text-xs text-muted-foreground">{uiText("Signed in as")}</dt>
                    <dd className="break-all text-sm font-medium">{user?.primaryEmail}</dd>
                </div>
                {user?.selectedTeam && <div className="space-y-1 py-3">
                    <dt className="text-xs text-muted-foreground">{uiText("Billing account")}</dt>
                    <dd className="break-words text-sm font-medium">{user.selectedTeam.displayName}</dd>
                </div>}
            </dl>
            {user?.selectedTeam ? <>
                <Button className="h-11 w-full" onClick={createKey} disabled={busy || auth.loading || !auth.isAuthenticated}>
                    {busy ? <Loader2 className="animate-spin" aria-hidden /> : <KeyRound aria-hidden />}{busy ? uiText("Creating key…") : uiText("Create service key")}
                </Button>
            </> : <Button asChild className="h-11 w-full"><Link href="/workspace">{uiText("Open workspaces")}<ArrowRight aria-hidden /></Link></Button>}
            <p className="text-xs leading-5 text-muted-foreground">{uiText("Eligible verified accounts receive a one-time trial grant. Your existing balance is retained.")}</p>
        </div> : user ? <VerifyEmail user={user} /> : <div className="space-y-5">
            <form onSubmit={sendEmail} className="space-y-4">
                <div className="space-y-2">
                    <Label htmlFor="key-email">Email</Label>
                    <Input id="key-email" type="email" required autoComplete="email" placeholder="you@example.com" className="h-11" value={email} onChange={event => setEmail(event.target.value)} />
                </div>
                <Button type="submit" className="h-11 w-full" disabled={busy}>
                    {busy ? <Loader2 className="animate-spin" aria-hidden /> : <Mail aria-hidden />}{busy ? uiText("Sending…") : uiText("Email me a sign-in code")}
                </Button>
            </form>
            <p className="text-xs leading-5 text-muted-foreground">{uiText("We’ll send a code to sign in or create your Dograh account. Already have an account? Use the same email.")}</p>
        </div>}
    </div>;
}

export default function GetServiceKeyPage() {
    const auth = useAuth();
    const { config, loading: configLoading, refresh } = useAppConfig();
    return <main className="auth-imprint flex min-h-svh flex-col bg-background px-4 py-8 sm:p-10">
        <div className="my-auto w-full max-w-lg self-center py-4">
            <div className="mb-6 flex flex-wrap items-center justify-between gap-3 px-1">
                <BrandLogo className="h-7" />
                <span className="text-xs text-muted-foreground">{uiText("Service key setup")}</span>
            </div>
            <div className="card-weave rounded-2xl border border-border/60 bg-card p-6 shadow-lg sm:p-8">
                {auth.loading || configLoading ? <p role="status" className="flex items-center gap-2 py-12 text-sm text-muted-foreground"><Loader2 className="size-4 animate-spin" aria-hidden />{configLoading ? uiText("Loading service key setup…") : uiText("Loading your account…")}</p>
                    : !config || config.backendStatus !== 'reachable' ? <div className="space-y-6">
                        <ServiceKeyHeading title={uiText("Unable to load setup")} description={uiText("We couldn’t reach Dograh. Please try again to continue setting up your service key.")} />
                        <Button className="h-11 w-full" onClick={() => void refresh()}>{uiText("Try again")}</Button>
                    </div>
                    : config.deploymentMode === 'saas' && auth.provider === 'stack' ? <VerifiedServiceKeyForm /> : <div className="space-y-6">
                        <ServiceKeyHeading title={uiText("Get a Dograh service key")} description={uiText("Get your key from your Dograh account, then return to connect it to this installation.")} />
                        <Button asChild className="h-11 w-full"><a href="https://app.dograh.com/get-service-key">{uiText("Continue to Dograh")}<ExternalLink aria-hidden /></a></Button>
                        <p className="border-t pt-4 text-sm leading-6 text-muted-foreground">{uiText("Already have a key?")} <Link href="/provider-connections" className="font-medium text-foreground underline underline-offset-4">{uiText("Add it in Providers")}</Link>.</p>
                    </div>}
            </div>
        </div>
    </main>;
}
