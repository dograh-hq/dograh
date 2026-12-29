"use client";

import { ArrowLeft } from 'lucide-react';
import { useParams, useRouter, useSearchParams } from 'next/navigation';
import { useCallback, useEffect, useState } from 'react';
import type { ITimezoneOption } from 'react-timezone-select';
import { toast } from 'sonner';

import {
    getCampaignApiV1CampaignCampaignIdGet,
    getCampaignDefaultsApiV1OrganizationsCampaignDefaultsGet,
    listTelephonyConfigurationsApiV1OrganizationsTelephonyConfigsGet,
    updateCampaignApiV1CampaignCampaignIdPatch
} from '@/client/sdk.gen';
import type { CampaignResponse, TrafficVariantRequest } from '@/client/types.gen';
import { PageShell } from '@/components/layout/PageShell';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Separator } from '@/components/ui/separator';
import { detailFromError } from '@/lib/apiError';
import { useAuth } from '@/lib/auth';
import { campaignPath } from '@/lib/campaignNavigation';
import { uiText } from "@/lib/uiText";

import CampaignAdvancedSettings, { getTimezoneValue, type TimeSlot } from '../../CampaignAdvancedSettings';
import TrafficSplitEditor, { trafficSplitError } from '../../TrafficSplitEditor';

export default function EditCampaignPage() {
    const { user, getAccessToken, redirectToLogin, loading } = useAuth();
    const router = useRouter();
    const params = useParams();
    const campaignId = parseInt(params.campaignId as string);

    const detailPath = campaignPath(campaignId, useSearchParams().get('list'));

    // Loading state
    const [isLoading, setIsLoading] = useState(true);
    const [campaign, setCampaign] = useState<CampaignResponse | null>(null);

    // Form state
    const [campaignName, setCampaignName] = useState('');
    const [variants, setVariants] = useState<TrafficVariantRequest[]>([]);
    const [splitChanged, setSplitChanged] = useState(false);
    const [maxConcurrency, setMaxConcurrency] = useState<string>('');
    const [rateLimitPerSecond, setRateLimitPerSecond] = useState('1');
    const [isSubmitting, setIsSubmitting] = useState(false);
    const [submitError, setSubmitError] = useState<string | null>(null);

    const [outboundBlockedReason, setOutboundBlockedReason] = useState<string | null>(null);

    // Limits state
    const [orgConcurrentLimit, setOrgConcurrentLimit] = useState<number>(2);
    const [fromNumbersCount, setFromNumbersCount] = useState<number>(0);

    // Retry config state
    const [retryEnabled, setRetryEnabled] = useState(true);
    const [maxRetries, setMaxRetries] = useState<string>('2');
    const [retryDelaySeconds, setRetryDelaySeconds] = useState<string>('120');
    const [retryOnBusy, setRetryOnBusy] = useState(true);
    const [retryOnNoAnswer, setRetryOnNoAnswer] = useState(true);
    const [retryOnVoicemail, setRetryOnVoicemail] = useState(true);

    // Schedule config state
    const [scheduleEnabled, setScheduleEnabled] = useState(false);
    const [scheduleTimezone, setScheduleTimezone] = useState<ITimezoneOption | string>('UTC');
    const [timeSlots, setTimeSlots] = useState<TimeSlot[]>([
        { day_of_week: 0, start_time: '09:00', end_time: '17:00' },
    ]);
    // Circuit breaker config state
    const [circuitBreakerEnabled, setCircuitBreakerEnabled] = useState(true);
    const [circuitBreakerFailureThreshold, setCircuitBreakerFailureThreshold] = useState<string>('50');
    const [circuitBreakerWindowSeconds, setCircuitBreakerWindowSeconds] = useState<string>('120');
    const [circuitBreakerMinCalls, setCircuitBreakerMinCalls] = useState<string>('5');

    // Redirect if not authenticated
    useEffect(() => {
        if (!loading && !user) {
            redirectToLogin();
        }
    }, [loading, user, redirectToLogin]);

    // Fetch campaign and populate form
    const fetchCampaign = useCallback(async () => {
        if (!user) return;
        setIsLoading(true);
        try {
            const accessToken = await getAccessToken();
            const headers = { 'Authorization': `Bearer ${accessToken}` };
            const [response, defaultsResponse, configsResponse] = await Promise.all([
                getCampaignApiV1CampaignCampaignIdGet({
                    path: { campaign_id: campaignId },
                    headers,
                }),
                getCampaignDefaultsApiV1OrganizationsCampaignDefaultsGet({ headers }),
                listTelephonyConfigurationsApiV1OrganizationsTelephonyConfigsGet({ headers }),
            ]);

            if (response.error || !response.data) {
                throw new Error(detailFromError(response.error, uiText("Failed to load campaign")));
            }
            if (defaultsResponse.error || !defaultsResponse.data) {
                throw new Error(detailFromError(defaultsResponse.error, uiText("Failed to load campaign limits")));
            }
            if (configsResponse.error || !configsResponse.data) {
                throw new Error(detailFromError(configsResponse.error, uiText("Failed to load telephony configurations")));
            }

            if (response.data) {
                const c = response.data;

                // Redirect if campaign is completed or failed
                if (['completed', 'failed'].includes(c.state)) {
                    router.replace(detailPath);
                    return;
                }

                // Pinned campaigns use their own caller IDs. Only legacy campaigns
                // without a selected configuration use the organization default.
                const selectedConfig = configsResponse.data.configurations.find(
                    (config) => config.id === c.telephony_configuration_id,
                );
                if (c.telephony_configuration_id != null && !selectedConfig) {
                    throw new Error('The campaign\'s telephony configuration could not be found');
                }
                setOrgConcurrentLimit(defaultsResponse.data.concurrent_call_limit);
                setOutboundBlockedReason(selectedConfig?.outbound_blocked_reason ?? null);
                setFromNumbersCount(selectedConfig
                    ? selectedConfig.phone_number_count ?? 0
                    : defaultsResponse.data.from_numbers_count);
                setCampaign(c);

                // Populate form state
                setCampaignName(c.name);
                setVariants(c.traffic_split?.variants.map(v => ({ workflow_id: v.workflow_id, workflow_definition_id: v.workflow_definition_id, weight: v.weight })) ?? [{ workflow_id: c.workflow_id, workflow_definition_id: null, weight: 100 }]);
                setSplitChanged(false);
                setRateLimitPerSecond(String(c.rate_limit_per_second));
                setMaxConcurrency(c.max_concurrency ? String(c.max_concurrency) : '');

                // Retry config
                setRetryEnabled(c.retry_config.enabled);
                setMaxRetries(String(c.retry_config.max_retries));
                setRetryDelaySeconds(String(c.retry_config.retry_delay_seconds));
                setRetryOnBusy(c.retry_config.retry_on_busy);
                setRetryOnNoAnswer(c.retry_config.retry_on_no_answer);
                setRetryOnVoicemail(c.retry_config.retry_on_voicemail);

                // Schedule config
                if (c.schedule_config) {
                    setScheduleEnabled(c.schedule_config.enabled);
                    setScheduleTimezone(c.schedule_config.timezone);
                    if (c.schedule_config.slots.length > 0) {
                        setTimeSlots(c.schedule_config.slots.map((s: TimeSlot) => ({ ...s })));
                    }
                }

                // Circuit breaker config
                const cb = (c as unknown as { circuit_breaker?: { enabled: boolean; failure_threshold: number; window_seconds: number; min_calls_in_window: number } }).circuit_breaker;
                if (cb) {
                    setCircuitBreakerEnabled(cb.enabled);
                    setCircuitBreakerFailureThreshold(String(Math.round(cb.failure_threshold * 100)));
                    setCircuitBreakerWindowSeconds(String(cb.window_seconds));
                    setCircuitBreakerMinCalls(String(cb.min_calls_in_window));
                }
            }
        } catch (error) {
            console.error('Failed to fetch campaign:', error);
            toast.error(error instanceof Error ? error.message : uiText("Failed to load campaign"));
            router.replace(detailPath);
        } finally {
            setIsLoading(false);
        }
    }, [user, getAccessToken, campaignId, router, detailPath]);

    // Initial load
    useEffect(() => {
        if (!loading && user) {
            fetchCampaign();
        }
    }, [fetchCampaign, loading, user]);

    const effectiveLimit = orgConcurrentLimit;

    // Handle form submission
    const handleSubmit = async (e: React.FormEvent) => {
        e.preventDefault();
        setSubmitError(null);

        if (!campaignName.trim()) {
            toast.error(uiText("Campaign name is required"));
            return;
        }

        const splitError = trafficSplitError(variants);
        if (splitChanged && splitError) {
            toast.error(splitError);
            return;
        }

        const maxConcurrencyValue = maxConcurrency ? Number(maxConcurrency) : null;
        if (maxConcurrencyValue !== null && (
            !Number.isInteger(maxConcurrencyValue) || maxConcurrencyValue < 1 || maxConcurrencyValue > effectiveLimit
        )) {
            toast.error(`Max concurrent calls must be between 1 and your organization limit (${effectiveLimit})`);
            return;
        }
        const dialRate = Number(rateLimitPerSecond);
        if (!Number.isInteger(dialRate) || dialRate < 1 || dialRate > orgConcurrentLimit) {
            toast.error(`Calls started per second must be between 1 and ${orgConcurrentLimit}`);
            return;
        }

        // Validate schedule slots if enabled
        if (scheduleEnabled) {
            if (timeSlots.length === 0) {
                toast.error(uiText("Add at least one time slot"));
                return;
            }
            for (const slot of timeSlots) {
                if (slot.start_time >= slot.end_time) {
                    toast.error(uiText("Start time must be before end time for each slot"));
                    return;
                }
            }
        }

        setIsSubmitting(true);

        try {
            const accessToken = await getAccessToken();

            const parsedMaxRetries = Number.parseInt(maxRetries, 10);
            const retryConfig = {
                enabled: retryEnabled,
                max_retries: Number.isNaN(parsedMaxRetries) ? 2 : parsedMaxRetries,
                retry_delay_seconds: parseInt(retryDelaySeconds) || 120,
                retry_on_busy: retryOnBusy,
                retry_on_no_answer: retryOnNoAnswer,
                retry_on_voicemail: retryOnVoicemail,
            };

            const timezoneValue = getTimezoneValue(scheduleTimezone);
            const scheduleConfig = scheduleEnabled && timeSlots.length > 0
                ? {
                    enabled: true,
                    timezone: timezoneValue,
                    slots: timeSlots,
                }
                : {
                    enabled: false,
                    timezone: timezoneValue,
                    slots: [{ day_of_week: 0, start_time: '09:00', end_time: '17:00' }],
                };

            const circuitBreakerConfig = {
                enabled: circuitBreakerEnabled,
                failure_threshold: (parseInt(circuitBreakerFailureThreshold) || 50) / 100,
                window_seconds: parseInt(circuitBreakerWindowSeconds) || 120,
                min_calls_in_window: parseInt(circuitBreakerMinCalls) || 5,
            };


            const response = await updateCampaignApiV1CampaignCampaignIdPatch({
                path: { campaign_id: campaignId },
                body: {
                    name: campaignName,
                    ...(splitChanged ? { traffic_split: { variants } } : {}),
                    retry_config: retryConfig,
                    max_concurrency: maxConcurrencyValue,
                    rate_limit_per_second: dialRate,
                    schedule_config: scheduleConfig,
                    circuit_breaker: circuitBreakerConfig,
                },
                headers: { 'Authorization': `Bearer ${accessToken}` },
            });

            if (response.error) {
                const errorMessage = detailFromError(response.error, uiText("Failed to update campaign"));
                setSubmitError(errorMessage);
                toast.error(errorMessage);
                return;
            }

            if (response.data) {
                toast.success(uiText("Campaign updated successfully"));
                router.push(detailPath);
            }
        } catch (error) {
            console.error('Failed to update campaign:', error);
            const errorMessage = uiText("Failed to update campaign");
            setSubmitError(errorMessage);
            toast.error(errorMessage);
        } finally {
            setIsSubmitting(false);
        }
    };

    const handleBack = () => {
        router.push(detailPath);
    };

    if (isLoading) {
        return (
            <PageShell width="narrow" className="space-y-6">
                <div className="animate-pulse">
                    <div className="h-8 bg-muted rounded w-1/4 mb-4"></div>
                    <div className="h-64 bg-muted rounded"></div>
                </div>
            </PageShell>
        );
    }

    if (!campaign) {
        return (
            <PageShell width="narrow" className="space-y-6">
                <p className="text-center text-muted-foreground">{uiText("Campaign not found")}</p>
            </PageShell>
        );
    }

    return (
        <PageShell width="narrow" className="space-y-6 pb-12">
            <div>
                <Button
                    variant="ghost"
                    onClick={handleBack}
                    className="mb-4"
                >
                    <ArrowLeft className="h-4 w-4 mr-2" />
                    {uiText("Back to Campaign")}
                </Button>
                <h1 className="text-3xl font-bold mb-2">{uiText("Edit Campaign")}</h1>
                <p className="text-muted-foreground">{uiText("Modify campaign settings")}</p>
            </div>

            <Card>
                <CardHeader>
                    <CardTitle>{uiText("Campaign Settings")}</CardTitle>
                    <CardDescription>
                        {uiText("Update name, concurrency, retry, and schedule configuration")}
                    </CardDescription>
                </CardHeader>
                <CardContent>
                    <form onSubmit={handleSubmit} className="space-y-6">
                        {/* Campaign Name */}
                        <div className="space-y-2">
                            <Label htmlFor="campaign-name">{uiText("Campaign Name")}</Label>
                            <Input
                                id="campaign-name"
                                placeholder={uiText("Enter campaign name")}
                                value={campaignName}
                                onChange={(e) => setCampaignName(e.target.value)}
                                maxLength={255}
                                required
                            />
                        </div>

                        <Separator />

                        <TrafficSplitEditor value={variants} onChange={value => { setVariants(value); setSplitChanged(true); }} disabled={isSubmitting} editing />

                        <CampaignAdvancedSettings
                            maxConcurrency={maxConcurrency}
                            onMaxConcurrencyChange={setMaxConcurrency}
                            effectiveLimit={effectiveLimit}
                            orgConcurrentLimit={orgConcurrentLimit}
                            fromNumbersCount={fromNumbersCount}
                            rateLimitPerSecond={rateLimitPerSecond}
                            onRateLimitPerSecondChange={setRateLimitPerSecond}
                            outboundBlockedReason={outboundBlockedReason}
                            retryEnabled={retryEnabled}
                            onRetryEnabledChange={setRetryEnabled}
                            maxRetries={maxRetries}
                            onMaxRetriesChange={setMaxRetries}
                            retryDelaySeconds={retryDelaySeconds}
                            onRetryDelaySecondsChange={setRetryDelaySeconds}
                            retryOnBusy={retryOnBusy}
                            onRetryOnBusyChange={setRetryOnBusy}
                            retryOnNoAnswer={retryOnNoAnswer}
                            onRetryOnNoAnswerChange={setRetryOnNoAnswer}
                            retryOnVoicemail={retryOnVoicemail}
                            onRetryOnVoicemailChange={setRetryOnVoicemail}
                            scheduleEnabled={scheduleEnabled}
                            onScheduleEnabledChange={setScheduleEnabled}
                            scheduleTimezone={scheduleTimezone}
                            onScheduleTimezoneChange={setScheduleTimezone}
                            timeSlots={timeSlots}
                            onTimeSlotsChange={setTimeSlots}
                            circuitBreakerEnabled={circuitBreakerEnabled}
                            onCircuitBreakerEnabledChange={setCircuitBreakerEnabled}
                            circuitBreakerFailureThreshold={circuitBreakerFailureThreshold}
                            onCircuitBreakerFailureThresholdChange={setCircuitBreakerFailureThreshold}
                            circuitBreakerWindowSeconds={circuitBreakerWindowSeconds}
                            onCircuitBreakerWindowSecondsChange={setCircuitBreakerWindowSeconds}
                            circuitBreakerMinCalls={circuitBreakerMinCalls}
                            onCircuitBreakerMinCallsChange={setCircuitBreakerMinCalls}
                        />

                        {submitError && (
                            <div className="rounded-md bg-destructive/15 p-3 text-sm text-destructive">
                                {submitError}
                            </div>
                        )}

                        <div className="flex gap-4 pt-4">
                            <Button
                                type="submit"
                                disabled={isSubmitting || !campaignName.trim()}
                            >
                                {isSubmitting ? uiText("Saving...") : uiText("Save Changes")}
                            </Button>
                            <Button
                                type="button"
                                variant="outline"
                                onClick={handleBack}
                                disabled={isSubmitting}
                            >
                                {uiText("Cancel")}
                            </Button>
                        </div>
                    </form>
                </CardContent>
            </Card>
        </PageShell>
    );
}
