"use client";

import { Tag } from "lucide-react";
import { useEffect, useState } from "react";

import { getBillingRatesApiV1OrganizationsBillingRatesGet } from "@/client/sdk.gen";
import type { BillingRateResponse, BillingRatesResponse } from "@/client/types.gen";
import { Card, CardContent, CardDescription, CardHeader } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { detailFromError } from "@/lib/apiError";
import { formatRoundingPolicy } from "@/lib/billingDisplay";

/** "4¢/min" for a USD price per minute; other currencies as an amount. */
export function formatRatePerMinute(rate: BillingRateResponse): string {
    if (rate.currency.toUpperCase() === "USD") {
        const cents = Number((rate.price_per_minute * 100).toFixed(4));
        return `${cents}¢/min`;
    }
    return `${rate.price_per_minute} ${rate.currency}/min`;
}

function RateRow({ label, detail, rate }: { label: string; detail: string; rate: BillingRateResponse }) {
    return (
        <div className="flex items-baseline justify-between gap-4">
            <div>
                <p className="text-sm font-medium">{label}</p>
                <p className="text-xs text-muted-foreground">{detail}</p>
                {rate.rounding_policy && (
                    <p className="text-xs text-muted-foreground">{formatRoundingPolicy(rate.rounding_policy)}</p>
                )}
            </div>
            <p className="text-lg font-semibold tabular-nums">{formatRatePerMinute(rate)}</p>
        </div>
    );
}

/**
 * The per-minute rates this workspace pays, as MPS reports them, so a
 * negotiated rate shows here too. Self-hosted workspaces see the rate of the
 * Dograh account they connected, and pay no platform fee.
 */
export function BillingRatesCard({ organizationId, selfHosted = false, refreshKey = 0 }: {
    organizationId: number | null | undefined;
    selfHosted?: boolean;
    // Bumped by the page's Refresh button, so the rates reload with the balance.
    refreshKey?: number;
}) {
    const [rates, setRates] = useState<BillingRatesResponse | null>(null);
    const [error, setError] = useState<string | null>(null);

    useEffect(() => {
        if (organizationId == null) return;
        const controller = new AbortController();
        setRates(null);
        setError(null);
        (async () => {
            try {
                const response = await getBillingRatesApiV1OrganizationsBillingRatesGet({
                    signal: controller.signal,
                });
                if (response.error || !response.data) {
                    throw new Error(detailFromError(response.error, "Could not load rates"));
                }
                if (!controller.signal.aborted) setRates(response.data);
            } catch (err) {
                if (controller.signal.aborted) return;
                setError(err instanceof Error ? err.message : "Could not load rates");
            }
        })();
        return () => controller.abort();
    }, [organizationId, refreshKey]);

    const platformFee = rates?.platform_fee;
    const dograhModels = rates?.dograh_models;

    return (
        <Card>
            <CardHeader className="pb-2">
                <CardDescription className="flex items-center gap-2">
                    <Tag className="h-4 w-4" />
                    Your rates
                </CardDescription>
            </CardHeader>
            <CardContent className="space-y-3">
                {error ? (
                    <p className="text-sm text-muted-foreground">{error}</p>
                ) : rates === null ? (
                    <>
                        <Skeleton className="h-9 w-full" />
                        <Skeleton className="h-9 w-full" />
                    </>
                ) : !platformFee && !dograhModels && !rates.llm_rates?.length ? (
                    <p className="text-sm text-muted-foreground">Rates are not available right now.</p>
                ) : (
                    <>
                        {platformFee && (
                            <RateRow label="Platform fee" detail="Every voice call" rate={platformFee} />
                        )}
                        {dograhModels && (
                            <RateRow
                                label="Dograh models"
                                detail={selfHosted
                                    ? "Calls that use Dograh models"
                                    : "Added when a call uses Dograh models"}
                                rate={dograhModels}
                            />
                        )}
                        {!!rates.llm_rates?.length && (
                            <details className="border-t pt-3">
                                <summary className="cursor-pointer text-sm font-medium">LLM rates per million tokens</summary>
                                <p className="my-2 text-xs text-muted-foreground">
                                    Text chats and requests outside your voice allowance use these USD rates.
                                </p>
                                <ul className="max-h-64 divide-y overflow-y-auto text-xs">
                                    {rates.llm_rates.map(rate => (
                                        <li key={rate.model} className="space-y-1 py-2">
                                            <div className="break-all font-medium">{rate.model}</div>
                                            <div className="tabular-nums">
                                                Input ${rate.input_usd} · Cached ${rate.cached_usd} · Output ${rate.output_usd}
                                            </div>
                                            <div className="text-muted-foreground">
                                                Updated {new Date(rate.changed_at).toLocaleDateString()}
                                            </div>
                                        </li>
                                    ))}
                                </ul>
                            </details>
                        )}
                    </>
                )}
            </CardContent>
        </Card>
    );
}
