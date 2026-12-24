"use client";

import { ArrowLeft, Gauge, MessageSquare, Phone } from "lucide-react";
import Link from "next/link";
import { type ReactNode, useEffect, useState } from "react";

import { getBillingRatesApiV1OrganizationsBillingRatesGet } from "@/client/sdk.gen";
import type { BillingRateResponse, BillingRatesResponse } from "@/client/types.gen";
import { PageLayout } from "@/components/layout/PageLayout";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { useAppConfig } from "@/context/AppConfigContext";
import { useOrgConfig } from "@/context/OrgConfigContext";
import { detailFromError } from "@/lib/apiError";
import { useAuth } from "@/lib/auth";
import { formatPrice, formatRoundingPolicy } from "@/lib/billingDisplay";

const CONTACT_EMAIL = "founders@dograh.com";

function PriceRow({ label, detail, price, unit }: { label: string; detail: ReactNode; price: string; unit: string }) {
    return (
        <div className="flex items-start justify-between gap-6 py-4 first:pt-0 last:pb-0">
            <div className="space-y-1">
                <p className="font-medium">{label}</p>
                <div className="text-sm text-muted-foreground">{detail}</div>
            </div>
            <p className="whitespace-nowrap text-right">
                <span className="text-2xl font-semibold tabular-nums">{price}</span>
                <span className="text-sm text-muted-foreground"> / {unit}</span>
            </p>
        </div>
    );
}

function MinuteRow({ label, detail, rate }: { label: string; detail: string; rate: BillingRateResponse }) {
    return (
        <PriceRow
            label={label}
            price={formatPrice(rate.price_per_minute, rate.currency)}
            unit="min"
            detail={<>
                <p>{detail}</p>
                {rate.rounding_policy && <p>{formatRoundingPolicy(rate.rounding_policy)}</p>}
            </>}
        />
    );
}

function Section({ icon, title, children }: { icon: ReactNode; title: string; children: ReactNode }) {
    return (
        <Card>
            <CardHeader>
                <CardTitle className="flex items-center gap-2 text-lg">{icon}{title}</CardTitle>
            </CardHeader>
            <CardContent className="divide-y">{children}</CardContent>
        </Card>
    );
}

/** What this workspace pays, as MPS reports it, so negotiated prices show here too. */
export default function PlansPage() {
    const auth = useAuth();
    const { redirectToLogin } = auth;
    const { config, loading: configLoading } = useAppConfig();
    const { orgContext, loading: orgLoading } = useOrgConfig();
    const [rates, setRates] = useState<BillingRatesResponse | null>(null);
    const [error, setError] = useState<string | null>(null);
    const isOssMode = !configLoading && config?.deploymentMode === "oss";
    const organizationId = orgContext?.organization_id;
    const ready = !auth.loading && auth.isAuthenticated && !orgLoading && organizationId != null;

    useEffect(() => {
        if (!auth.loading && !auth.isAuthenticated) redirectToLogin();
    }, [auth.loading, auth.isAuthenticated, redirectToLogin]);

    useEffect(() => {
        if (!ready) return;
        const controller = new AbortController();
        setRates(null);
        setError(null);
        (async () => {
            try {
                const response = await getBillingRatesApiV1OrganizationsBillingRatesGet({
                    signal: controller.signal,
                });
                if (response.error || !response.data) {
                    throw new Error(detailFromError(response.error, "Could not load prices"));
                }
                if (!controller.signal.aborted) setRates(response.data);
            } catch (err) {
                if (controller.signal.aborted) return;
                setError(err instanceof Error ? err.message : "Could not load prices");
            }
        })();
        return () => controller.abort();
    }, [ready, organizationId]);

    const platformFee = rates?.platform_fee;
    const dograhModels = rates?.dograh_models;
    const aiMessage = rates?.ai_message;

    return (
        <PageLayout title="Plans & pricing" description="What this workspace pays for calls and text chats."
            actions={<Button variant="outline" asChild>
                <Link href="/billing">
                    <ArrowLeft className="h-4 w-4 mr-2" />
                    Billing
                </Link>
            </Button>}>
            {error ? (
                <p role="alert" className="rounded-lg border border-destructive/40 p-4 text-sm text-destructive">{error}</p>
            ) : rates === null ? (
                <>
                    <Skeleton className="h-24 w-full" />
                    <Skeleton className="h-48 w-full" />
                </>
            ) : !platformFee && !dograhModels && !aiMessage ? (
                <p className="rounded-lg border p-4 text-sm text-muted-foreground">
                    {isOssMode
                        ? <>Connect a Dograh account in <Link href="/model-configurations" className="font-medium underline underline-offset-2">Model Configurations</Link> to see its prices.</>
                        : "Prices are not available right now."}
                </p>
            ) : (
                <>
                    <Card>
                        <CardHeader>
                            <p className="text-sm text-muted-foreground">Your plan</p>
                            <CardTitle className="text-2xl">Pay as you go</CardTitle>
                            <p className="text-sm text-muted-foreground">
                                No monthly fee. Usage comes out of your credits, and 1 credit = 1 cent.
                            </p>
                        </CardHeader>
                    </Card>

                    {(platformFee || dograhModels) && (
                        <Section icon={<Phone className="h-5 w-5 text-muted-foreground" />} title="Voice calls">
                            {platformFee && (
                                <MinuteRow label="Platform fee" detail="Every voice call." rate={platformFee} />
                            )}
                            {dograhModels && (
                                <MinuteRow
                                    label="Dograh models"
                                    detail={isOssMode
                                        ? "Calls that use Dograh models. AI replies are included when Dograh does the speech recognition."
                                        : "Added when a call uses Dograh models. AI replies are included when Dograh does the speech recognition."}
                                    rate={dograhModels}
                                />
                            )}
                        </Section>
                    )}

                    {aiMessage && (
                        <Section icon={<MessageSquare className="h-5 w-5 text-muted-foreground" />} title="Text chats">
                            <PriceRow
                                label="AI messages"
                                price={formatPrice(aiMessage.price_per_message, aiMessage.currency)}
                                unit="message"
                                detail={<>
                                    <p>Each reply written by a Dograh model, whichever model tier you choose.</p>
                                    <ul className="mt-2 list-disc space-y-1 pl-5">
                                        <li>Your customers&apos; messages, scripted messages and failed replies are free.</li>
                                        <li>Tool calls and data extraction are free, up to {aiMessage.free_steps_per_message} per message.</li>
                                        <li>A very long conversation counts as one message per {aiMessage.input_tokens_per_message.toLocaleString()} input tokens.</li>
                                        <li>Voice calls that use a Dograh model with another speech recognition provider also pay this price per reply.</li>
                                    </ul>
                                </>}
                            />
                        </Section>
                    )}

                    {aiMessage && (
                        <Section icon={<Gauge className="h-5 w-5 text-muted-foreground" />} title="Limits">
                            <PriceRow
                                label="Text requests at once"
                                price={String(aiMessage.concurrent_requests)}
                                unit="workspace"
                                detail={<p>Need more? Write to {CONTACT_EMAIL} to reserve extra capacity.</p>}
                            />
                        </Section>
                    )}
                </>
            )}
        </PageLayout>
    );
}
