"use client";

import {
  AlertTriangle,
  ArrowLeft,
  Copy,
  ExternalLink,
  Pencil,
  Plus,
  RefreshCw,
  RotateCcw,
  ShoppingCart,
  Star,
  Trash2,
} from "lucide-react";
import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import { toast } from "sonner";

import {
  deletePhoneNumberApiV1OrganizationsTelephonyConfigsConfigIdPhoneNumbersPhoneNumberIdDelete,
  getTelephonyConfigurationByIdApiV1OrganizationsTelephonyConfigsConfigIdGet,
  listPhoneNumbersApiV1OrganizationsTelephonyConfigsConfigIdPhoneNumbersGet,
  reactivateTelephonyConfigurationApiV1OrganizationsTelephonyConfigsConfigIdReactivatePost,
  setDefaultCallerIdApiV1OrganizationsTelephonyConfigsConfigIdPhoneNumbersPhoneNumberIdSetDefaultCallerPost,
  setDefaultOutboundApiV1OrganizationsTelephonyConfigsConfigIdSetDefaultOutboundPost,
  syncPhoneNumbersApiV1OrganizationsTelephonyConfigsConfigIdPhoneNumbersSyncPost,
} from "@/client/sdk.gen";
import type {
  PhoneNumberResponse,
  TelephonyConfigurationDetail,
} from "@/client/types.gen";
import { PageShell } from "@/components/layout/PageShell";
import { BuyPhoneNumberDialog, reconcilePendingPurchase } from "@/components/telephony/BuyPhoneNumberDialog";
import { ConfigFormDialog } from "@/components/telephony/ConfigFormDialog";
import { PhoneNumberDialog } from "@/components/telephony/PhoneNumberDialog";
import { rentalLabel, rentalOf } from "@/components/telephony/rentedPhoneNumber";
import { SetupChecklistCard } from "@/components/telephony/SetupChecklistCard";
import { SipConnectivityCard } from "@/components/telephony/SipConnectivityCard";
import { TrunkCard } from "@/components/telephony/TrunkCard";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { useAccess } from "@/context/AccessContext";
import { useAppConfig } from "@/context/AppConfigContext";
import { useOrgConfig } from "@/context/OrgConfigContext";
import { useOrganizationTimezone } from "@/hooks/useOrganizationTimezone";
import { Perm } from "@/lib/access/permissions";
import { detailFromError } from "@/lib/apiError";
import { useAuth } from "@/lib/auth";
import { copyTextToClipboard } from "@/lib/clipboard";
import { formatDateTime } from "@/lib/dateTime";
import { uiText } from "@/lib/uiText";
import { resolveWebhookBaseUrl } from "@/lib/webhookUrl";

const INBOUND_WEBHOOK_PATH = "/api/v1/telephony/inbound/run";

export default function TelephonyConfigurationDetailPage() {
  const router = useRouter();
  const params = useParams<{ configId: string }>();
  const configId = Number(params.configId);

  const { user, getAccessToken, loading: authLoading } = useAuth();
  const { can } = useAccess();
  const canManage = can(Perm.TELEPHONY_MANAGE);
  const { config: appConfig } = useAppConfig();
  const { externalPbxIntegrationsEnabled } = useOrgConfig();
  const organizationTimezone = useOrganizationTimezone();
  const [config, setConfig] = useState<TelephonyConfigurationDetail | null>(null);
  const webhookBaseUrl = resolveWebhookBaseUrl(appConfig?.tunnelUrl);
  const inboundWebhookUrl = `${webhookBaseUrl}${INBOUND_WEBHOOK_PATH}`;
  // ARI only: Dograh generates the Stasis application name, so the dialplan
  // line cannot be written until the configuration has been saved.
  const stasisAppName =
    typeof config?.credentials?.stasis_app_name === "string"
      ? config.credentials.stasis_app_name
      : "";
  const stasisDialplanLine = `same => n,Stasis(${stasisAppName})`;
  // WhatsApp only: Meta verifies the webhook with a token Dograh generates on
  // save, and delivers calls to the provider's own route rather than the
  // shared inbound dispatcher — so the customer pastes this pair into Meta.
  const webhookVerifyToken =
    typeof config?.credentials?.webhook_verify_token === "string"
      ? config.credentials.webhook_verify_token
      : "";
  const providerWebhookUrl = `${webhookBaseUrl}/api/v1/telephony/${config?.provider}/webhook`;
  const [phoneNumbers, setPhoneNumbers] = useState<PhoneNumberResponse[]>([]);
  const phoneRows = phoneNumbers.map((number) => ({ number, rental: rentalOf(number) }));
  const reservation = phoneRows.find(({ rental }) => rental?.idempotency_key)?.number;
  const canBuyOrRetry = canManage && Boolean(config?.can_buy_phone_numbers || reservation);
  const [loading, setLoading] = useState(true);
  const [syncingNumbers, setSyncingNumbers] = useState(false);
  const [editConfigOpen, setEditConfigOpen] = useState(false);

  const [phoneDialogOpen, setPhoneDialogOpen] = useState(false);
  const [buyDialogOpen, setBuyDialogOpen] = useState(false);
  const [phoneEditTarget, setPhoneEditTarget] = useState<PhoneNumberResponse | null>(
    null,
  );
  const [phoneDeleteTarget, setPhoneDeleteTarget] = useState<PhoneNumberResponse | null>(
    null,
  );
  // Set when the dialog is opened from a trunk, so the number lands on it.
  const [phoneDefaultTrunkId, setPhoneDefaultTrunkId] = useState<number | null>(null);

  const openPhoneDialog = useCallback(
    (target: PhoneNumberResponse | null, trunkId: number | null = null) => {
      setPhoneEditTarget(target);
      setPhoneDefaultTrunkId(trunkId);
      setPhoneDialogOpen(true);
    },
    [],
  );

  const fetchAll = useCallback(async () => {
    if (authLoading || !user || !configId) return;
    setLoading(true);
    try {
      const token = await getAccessToken();
      const requestedAt = Date.now();
      const [cfgRes, numbersRes] = await Promise.all([
        getTelephonyConfigurationByIdApiV1OrganizationsTelephonyConfigsConfigIdGet({
          headers: { Authorization: `Bearer ${token}` },
          path: { config_id: configId },
        }),
        listPhoneNumbersApiV1OrganizationsTelephonyConfigsConfigIdPhoneNumbersGet({
          headers: { Authorization: `Bearer ${token}` },
          path: { config_id: configId },
        }),
      ]);

      if (cfgRes.error) throw new Error(detailFromError(cfgRes.error));
      if (numbersRes.error) throw new Error(detailFromError(numbersRes.error));

      if (Array.isArray(numbersRes.data?.phone_numbers)) {
        reconcilePendingPurchase(configId, numbersRes.data.phone_numbers, requestedAt);
      }
      setConfig(cfgRes.data ?? null);
      setPhoneNumbers(numbersRes.data?.phone_numbers ?? []);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : uiText("Failed to load configuration"));
    } finally {
      setLoading(false);
    }
  }, [authLoading, user, configId, getAccessToken]);

  useEffect(() => {
    fetchAll();
  }, [fetchAll]);

  const onSetDefaultOutbound = async () => {
    if (!config) return;
    try {
      const token = await getAccessToken();
      const res = await setDefaultOutboundApiV1OrganizationsTelephonyConfigsConfigIdSetDefaultOutboundPost(
        {
          headers: { Authorization: `Bearer ${token}` },
          path: { config_id: config.id },
        },
      );
      if (res.error) throw new Error(detailFromError(res.error));
      toast.success(uiText("Set as default outbound"));
      fetchAll();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : uiText("Failed to set default"));
    }
  };

  const onReactivate = async () => {
    if (!config) return;
    try {
      const token = await getAccessToken();
      const res = await reactivateTelephonyConfigurationApiV1OrganizationsTelephonyConfigsConfigIdReactivatePost(
        {
          headers: { Authorization: `Bearer ${token}` },
          path: { config_id: config.id },
        },
      );
      if (res.error) throw new Error(detailFromError(res.error));
      toast.success(uiText("Reactivated — reconnecting within a minute"));
      fetchAll();
    } catch (err) {
      toast.error(
        err instanceof Error ? err.message : uiText("Failed to reactivate configuration"),
      );
    }
  };

  const onSetDefaultCaller = async (n: PhoneNumberResponse) => {
    try {
      const token = await getAccessToken();
      const res = await setDefaultCallerIdApiV1OrganizationsTelephonyConfigsConfigIdPhoneNumbersPhoneNumberIdSetDefaultCallerPost(
        {
          headers: { Authorization: `Bearer ${token}` },
          path: { config_id: configId, phone_number_id: n.id },
        },
      );
      if (res.error) throw new Error(detailFromError(res.error));
      toast.success(`${n.address} is now the default caller ID`);
      fetchAll();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : uiText("Failed to set default caller"));
    }
  };

  // Import the provider account's numbers. Nothing is removed on our side:
  // numbers the provider no longer lists are reported so the operator decides.
  const onSyncPhoneNumbers = async () => {
    if (!config) return;
    setSyncingNumbers(true);
    try {
      const token = await getAccessToken();
      const res = await syncPhoneNumbersApiV1OrganizationsTelephonyConfigsConfigIdPhoneNumbersSyncPost(
        {
          headers: { Authorization: `Bearer ${token}` },
          path: { config_id: config.id },
        },
      );
      if (res.error) throw new Error(detailFromError(res.error));
      const outcome = res.data;
      const created = outcome?.created.length ?? 0;
      const updated = outcome?.updated.length ?? 0;
      const skipped = outcome?.skipped ?? [];
      const missing = outcome?.missing_at_provider ?? [];
      const parts = [
        `${created} added`,
        `${updated} refreshed`,
        ...(skipped.length > 0 ? [`${skipped.length} skipped`] : []),
      ];
      toast.success(`Numbers refreshed: ${parts.join(", ")}`);
      for (const s of skipped) {
        toast.warning(`${s.address} skipped: ${s.reason}`);
      }
      if (missing.length > 0) {
        toast.warning(
          `${missing.length} number${missing.length === 1 ? " is" : "s are"} no longer listed by the provider: ${missing
            .map((n) => n.address)
            .join(", ")}`,
        );
      }
      fetchAll();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : uiText("Failed to refresh numbers"));
    } finally {
      setSyncingNumbers(false);
    }
  };

  const onConfirmDeletePhone = async () => {
    if (!phoneDeleteTarget) return;
    try {
      const token = await getAccessToken();
      const res = await deletePhoneNumberApiV1OrganizationsTelephonyConfigsConfigIdPhoneNumbersPhoneNumberIdDelete(
        {
          headers: { Authorization: `Bearer ${token}` },
          path: {
            config_id: configId,
            phone_number_id: phoneDeleteTarget.id,
          },
        },
      );
      if (res.error) throw new Error(detailFromError(res.error));
      toast.success(
        rentalOf(phoneDeleteTarget) ? uiText("Phone number released") : uiText("Phone number deleted"),
      );
      setPhoneDeleteTarget(null);
      fetchAll();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : uiText("Failed to delete phone number"));
    }
  };

  if (loading) {
    return (
      <PageShell className="space-y-3">
        <Skeleton className="h-10 w-1/3" />
        <Skeleton className="h-32 w-full" />
        <Skeleton className="h-64 w-full" />
      </PageShell>
    );
  }

  if (!config) {
    return (
      <PageShell>
        <Button variant="ghost" onClick={() => router.push("/telephony-configurations")}>
          <ArrowLeft className="h-4 w-4 mr-2" /> {uiText("Back")}
        </Button>
        <p className="mt-4 text-muted-foreground">{uiText("Configuration not found.")}</p>
      </PageShell>
    );
  }

  return (
    <PageShell className="space-y-6">
      <div>
        <Link
          href="/telephony-configurations"
          className="inline-flex items-center text-sm text-muted-foreground hover:underline"
        >
          <ArrowLeft className="h-4 w-4 mr-1" /> {uiText("All configurations")}
        </Link>
      </div>

      <Card>
        <CardHeader className="flex flex-row items-start justify-between gap-4">
          <div className="space-y-1 min-w-0">
            <div className="flex items-center gap-2 flex-wrap">
              <CardTitle className="truncate">{config.name}</CardTitle>
              <Badge variant="secondary">{config.provider}</Badge>
              {config.is_default_outbound && (
                <Badge className="gap-1">
                  <Star className="h-3 w-3 fill-current" />
                  {uiText("Default")}
                </Badge>
              )}
              {config.inactive && <Badge variant="destructive">{uiText("Inactive")}</Badge>}
            </div>
            <CardDescription>
              {uiText("Updated")} {formatDateTime(config.updated_at, organizationTimezone)}
            </CardDescription>
            <button
              type="button"
              onClick={() => {
                copyTextToClipboard(String(config.id))
                  .then(() => toast.success(uiText("Configuration ID copied")))
                  .catch(() => toast.error(uiText("Failed to copy ID")));
              }}
              title={uiText("Click to copy")}
              className="inline-flex items-center gap-1 self-start rounded font-mono text-xs text-muted-foreground hover:text-foreground"
            >
              <span className="truncate">{uiText("Configuration ID:")} {config.id}</span>
              <Copy className="h-3 w-3 shrink-0" />
            </button>
          </div>
          {canManage && (
            <div className="flex items-center gap-2 shrink-0">
              {config.inactive && (
                <Button variant="outline" size="sm" onClick={onReactivate}>
                  <RotateCcw className="h-4 w-4 mr-2" /> {uiText("Reactivate")}
                </Button>
              )}
              {!config.is_default_outbound && config.supports_outbound !== false && (
                <Button variant="outline" size="sm" onClick={onSetDefaultOutbound}>
                  <Star className="h-4 w-4 mr-2" /> {uiText("Set as default")}
                </Button>
              )}
              {!config.can_buy_phone_numbers && (
                <Button variant="outline" size="sm" onClick={() => setEditConfigOpen(true)}>
                  <Pencil className="h-4 w-4 mr-2" /> {uiText("Edit credentials")}
                </Button>
              )}
            </div>
          )}
        </CardHeader>
        <CardContent className="space-y-4">
          {config.inactive && (
            <div className="rounded-md border border-destructive/40 bg-destructive/5 p-4">
              <div className="flex items-start gap-3">
                <AlertTriangle className="h-5 w-5 shrink-0 mt-0.5 text-destructive" />
                <div className="space-y-1 text-sm">
                  <p className="font-medium text-destructive">
                    {uiText("This configuration is disabled")}
                  </p>
                  <p className="text-muted-foreground">
                    {uiText("Dograh stopped reconnecting after repeated connection failures")}
                    {config.inactive_reason ? `: ${config.inactive_reason}` : ""}{uiText(". Calls will not work until it is reconnected. Correct the settings below, then choose Reactivate to try again.")}
                  </p>
                  {config.inactive_since && (
                    <p className="text-muted-foreground">
                      {uiText("Disabled")}{" "}
                      {formatDateTime(config.inactive_since, organizationTimezone)}
                    </p>
                  )}
                </div>
              </div>
            </div>
          )}
          <dl className="grid grid-cols-2 gap-x-6 gap-y-2 text-sm">
            {Object.entries(config.credentials ?? {})
              .filter(([key]) => key !== "external_pbx" || externalPbxIntegrationsEnabled)
              .filter(([key]) => key !== "stasis_app_name" && key !== "webhook_verify_token")
              .map(([key, value]) => {
                const isObject = value !== null && typeof value === "object";
                const displayValue = isObject ? "Configured" : String(value ?? "");
                // Masked secrets are placeholders, not usable credential values.
                const canCopy = !isObject && displayValue !== "" && !displayValue.startsWith("*");

                return (
                  <div key={key} className="flex min-w-0 items-center justify-between gap-3">
                    <dt className="text-muted-foreground">{key}</dt>
                    <dd className="flex min-w-0 max-w-[60%] items-center justify-end gap-1 font-mono text-right">
                      <span className="truncate">{displayValue}</span>
                      {canCopy && (
                        <Button
                          type="button"
                          variant="ghost"
                          size="icon"
                          className="size-6 text-muted-foreground"
                          title={`Copy ${key}`}
                          aria-label={`Copy ${key}`}
                          onClick={() => {
                            copyTextToClipboard(displayValue)
                              .then(() => toast.success(`${key} copied`))
                              .catch(() => toast.error(`Failed to copy ${key}`));
                          }}
                        >
                          <Copy className="size-3" />
                        </Button>
                      )}
                    </dd>
                  </div>
                );
              })}
          </dl>
          {stasisAppName && (
            <div className="space-y-1 rounded-md border border-dashed p-3">
              <p className="text-sm font-medium">{uiText("Route calls into this Stasis application")}</p>
              <p className="text-xs text-muted-foreground">
                {uiText("Add this line to your Asterisk")} <code>extensions.conf</code>{uiText(", then run")}{" "}
                <code>dialplan reload</code>{uiText(". Until you do, calls reach Asterisk but never arrive at Dograh.")}
              </p>
              <button
                type="button"
                onClick={() => {
                  copyTextToClipboard(stasisDialplanLine)
                    .then(() => toast.success(uiText("Dialplan line copied")))
                    .catch(() => toast.error(uiText("Failed to copy")));
                }}
                title={uiText("Click to copy")}
                className="group mt-1 flex w-full items-center gap-2 rounded-md border bg-muted/20 p-2 text-left font-mono text-xs transition-colors hover:bg-muted/40"
              >
                <code className="flex-1 truncate">{stasisDialplanLine}</code>
                <Copy className="h-3 w-3 shrink-0 text-muted-foreground group-hover:text-foreground" />
              </button>
            </div>
          )}
          {webhookVerifyToken ? (
            <div className="space-y-2 rounded-md border border-dashed p-3">
              <p className="text-sm font-medium">{uiText("Webhook for your Meta app")}</p>
              <p className="text-xs text-muted-foreground">
                {uiText("Paste both into the app's webhook settings and verify, then subscribe to the")} <code>{uiText("calls")}</code> {uiText("field. Until you do, calls to your number never reach Dograh.")}
              </p>
              {[
                { label: uiText("Callback URL"), value: providerWebhookUrl },
                { label: uiText("Verify token"), value: webhookVerifyToken },
              ].map(({ label, value }) => (
                <div key={label} className="space-y-1">
                  <p className="text-xs text-muted-foreground">{label}</p>
                  <button
                    type="button"
                    onClick={() => {
                      copyTextToClipboard(value)
                        .then(() => toast.success(`${label} copied`))
                        .catch(() => toast.error(uiText("Failed to copy")));
                    }}
                    title={uiText("Click to copy")}
                    className="group flex w-full items-center gap-2 rounded-md border bg-muted/20 p-2 text-left font-mono text-xs transition-colors hover:bg-muted/40"
                  >
                    <code className="flex-1 truncate">{value}</code>
                    <Copy className="h-3 w-3 shrink-0 text-muted-foreground group-hover:text-foreground" />
                  </button>
                </div>
              ))}
            </div>
          ) : (
            <div className="space-y-1">
              <p className="text-xs text-muted-foreground">{uiText("Inbound webhook URL")}</p>
              <button
                type="button"
                onClick={() => {
                  const url = inboundWebhookUrl;
                  copyTextToClipboard(url)
                    .then(() => toast.success(uiText("Inbound webhook URL copied")))
                    .catch(() => toast.error(uiText("Failed to copy URL")));
                }}
                title={uiText("Click to copy inbound webhook URL")}
                aria-label={uiText("Copy inbound webhook URL")}
                className="inline-flex items-center gap-1 self-start rounded font-mono text-xs text-muted-foreground hover:text-foreground"
              >
                <span className="truncate">{inboundWebhookUrl}</span>
                <Copy className="h-3 w-3 shrink-0" />
              </button>
            </div>
          )}
        </CardContent>
      </Card>

      {config.setup_checklist ? (
        <SetupChecklistCard
          checklist={config.setup_checklist}
          connectivity={config.connectivity}
        />
      ) : null}

      {config.sip_connectivity?.regions.length ? (
        <SipConnectivityCard
          details={config.sip_connectivity}
          // The checklist sends the user in here for the endpoints to hand
          // their carrier, so don't make them find the toggle first.
          defaultOpen={config.setup_checklist?.ready_for_outbound === false}
        />
      ) : null}

      {config.supports_trunks ? (
        <TrunkCard
          canManage={canManage}
          configuration={config}
          phoneNumbers={phoneNumbers}
          onChanged={fetchAll}
          onAddPhoneNumber={(trunk) => openPhoneDialog(null, trunk.id)}
          onEditPhoneNumber={(number) => openPhoneDialog(number)}
        />
      ) : null}

      <Card>
        <CardHeader className="flex flex-row items-start justify-between gap-4">
          <div className="space-y-1">
            <CardTitle>{uiText("Phone numbers")}</CardTitle>
            <CardDescription>
              {config.supports_outbound === false
                ? uiText("Numbers this configuration answers calls on.")
                : uiText("Numbers used as caller ID for outbound and accepted for inbound matching.")}{" "}
              <a
                href="https://docs.dograh.com/integrations/telephony/inbound"
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-0.5 underline"
              >
                {uiText("Inbound docs")} <ExternalLink className="h-3 w-3" />
              </a>
            </CardDescription>
          </div>
          {canManage && (
            <div className="flex shrink-0 gap-2">
              {config.supports_phone_number_sync && (
                <Button
                  size="sm"
                  variant="outline"
                  onClick={onSyncPhoneNumbers}
                  disabled={syncingNumbers}
                >
                  <RefreshCw
                    className={`h-4 w-4 mr-2 ${syncingNumbers ? "animate-spin" : ""}`}
                  />
                  {uiText("Refresh numbers")}
                </Button>
              )}
              {canBuyOrRetry ? (
                <Button size="sm" onClick={() => setBuyDialogOpen(true)}>
                  <ShoppingCart className="h-4 w-4 mr-2" /> {reservation ? uiText("Retry purchase") : uiText("Buy number")}
                </Button>
              ) : (
                <Button size="sm" onClick={() => openPhoneDialog(null)}>
                  <Plus className="h-4 w-4 mr-2" /> {uiText("Add phone number")}
                </Button>
              )}
            </div>
          )}
        </CardHeader>
        <CardContent>
          {phoneNumbers.length === 0 && canManage && config.can_buy_phone_numbers ? (
            <p className="text-sm text-muted-foreground">
              {uiText("No phone numbers yet. Phone number rentals are coming soon.")}
            </p>
          ) : phoneNumbers.length === 0 ? (
            <p className="text-sm text-muted-foreground">
              {uiText("No phone numbers yet.")}{" "}
              {!canManage
                ? uiText("Ask a workspace admin to add one")
                : config.supports_phone_number_sync
                  ? uiText("Click Refresh numbers to import the numbers on your account, or add one")
                  : uiText("Add one")}{" "}
              {uiText("to start")}{" "}
              {config.supports_outbound === false
                ? uiText("receiving")
                : uiText("placing or receiving")}{" "}
              {uiText("calls on this configuration.")}
            </p>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>{uiText("Address")}</TableHead>
                  <TableHead>{uiText("Phone number ID")}</TableHead>
                  <TableHead>{uiText("Type")}</TableHead>
                  <TableHead>{uiText("Label")}</TableHead>
                  <TableHead>{uiText("Status")}</TableHead>
                  <TableHead>{uiText("Inbound workflow")}</TableHead>
                  {(config.trunks?.length ?? 0) > 0 && (
                    <TableHead>{uiText("Outbound trunk")}</TableHead>
                  )}
                  {canManage && <TableHead className="text-right">{uiText("Actions")}</TableHead>}
                </TableRow>
              </TableHeader>
              <TableBody>
                {phoneRows.map(({ number: n, rental }) => (
                  <TableRow key={n.id}>
                    <TableCell className="font-mono">{n.address}</TableCell>
                    <TableCell>
                      <button
                        type="button"
                        onClick={() => {
                          copyTextToClipboard(String(n.id))
                            .then(() => toast.success(uiText("Phone number ID copied")))
                            .catch(() => toast.error(uiText("Failed to copy ID")));
                        }}
                        title={uiText("Click to copy phone number ID")}
                        aria-label={`Copy phone number ID ${n.id}`}
                        className="group inline-flex items-center gap-1 rounded font-mono text-xs text-muted-foreground hover:text-foreground"
                      >
                        <span>{n.id}</span>
                        <Copy className="h-3 w-3 shrink-0" />
                      </button>
                    </TableCell>
                    <TableCell>
                      <Badge variant="outline">{n.address_type}</Badge>
                    </TableCell>
                    <TableCell className="text-muted-foreground">
                      {n.label ?? "-"}
                    </TableCell>
                    <TableCell>
                      <div className="flex flex-wrap gap-1">
                        {n.is_active ? (
                          <Badge variant="secondary">{uiText("Active")}</Badge>
                        ) : (
                          <Badge variant="outline">{uiText("Inactive")}</Badge>
                        )}
                        {n.is_default_caller_id && (
                          <Badge className="gap-1">
                            <Star className="h-3 w-3 fill-current" /> {uiText("Default caller")}
                          </Badge>
                        )}
                        {rental && (
                          <Badge variant="outline">{rentalLabel(rental)}</Badge>
                        )}
                      </div>
                    </TableCell>
                    <TableCell className="text-muted-foreground">
                      {n.inbound_workflow_id ? (
                        <Link
                          href={`/workflow/${n.inbound_workflow_id}`}
                          className="inline-flex items-center gap-1 hover:underline hover:text-foreground"
                        >
                          <span>#{n.inbound_workflow_id}</span>
                          {n.inbound_workflow_name && (
                            <span
                              className="truncate max-w-[160px]"
                              title={n.inbound_workflow_name}
                            >
                              {n.inbound_workflow_name.length > 24
                                ? `${n.inbound_workflow_name.slice(0, 24)}…`
                                : n.inbound_workflow_name}
                            </span>
                          )}
                        </Link>
                      ) : (
                        "-"
                      )}
                    </TableCell>
                    {(config.trunks?.length ?? 0) > 0 && (
                      <TableCell className="text-muted-foreground">
                        {/* Unassigned is only ambiguous once there are
                            several trunks; with one the call path falls
                            back to it. */}
                        {config.trunks?.find(
                          (t) => t.id === n.telephony_trunk_id,
                        )?.name ?? (
                          <span
                            className={
                              (config.trunks?.length ?? 0) > 1
                                ? "text-amber-600 dark:text-amber-500"
                                : undefined
                            }
                          >
                            {uiText("Unassigned")}
                          </span>
                        )}
                      </TableCell>
                    )}
                    {canManage && (
                      <TableCell className="text-right">
                        <div className="flex justify-end gap-1">
                          {!n.is_default_caller_id &&
                            n.is_active &&
                            config.supports_outbound !== false && (
                            <Button
                              variant="ghost"
                              size="sm"
                              onClick={() => onSetDefaultCaller(n)}
                              title={uiText("Set as default caller ID")}
                            >
                              <Star className="h-4 w-4" />
                            </Button>
                          )}
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => openPhoneDialog(n)}
                            title={uiText("Edit")}
                          >
                            <Pencil className="h-4 w-4" />
                          </Button>
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => setPhoneDeleteTarget(n)}
                            title={rental ? uiText("Release") : uiText("Delete")}
                            aria-label={rental ? uiText("Release") : uiText("Delete")}
                            disabled={Boolean(rental?.idempotency_key)}
                          >
                            <Trash2 className="h-4 w-4 text-destructive" />
                          </Button>
                        </div>
                      </TableCell>
                    )}
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>

      <ConfigFormDialog
        open={canManage && editConfigOpen}
        onOpenChange={setEditConfigOpen}
        existing={config}
        onSaved={fetchAll}
      />

      <PhoneNumberDialog
        open={canManage && phoneDialogOpen}
        onOpenChange={setPhoneDialogOpen}
        configId={configId}
        supportsOutbound={config?.supports_outbound !== false}
        trunks={config?.trunks}
        defaultTrunkId={phoneDefaultTrunkId}
        existing={phoneEditTarget}
        onSaved={fetchAll}
      />

      {canBuyOrRetry && reservation ? (
        <BuyPhoneNumberDialog
          open={buyDialogOpen}
          onOpenChange={setBuyDialogOpen}
          reservation={reservation}
          retryOnly
          configId={configId}
          onRefresh={fetchAll}
        />
      ) : (
        <AlertDialog open={canBuyOrRetry && buyDialogOpen} onOpenChange={setBuyDialogOpen}>
          <AlertDialogContent>
            <AlertDialogHeader>
              <AlertDialogTitle>{uiText("Buy a phone number")}</AlertDialogTitle>
              <AlertDialogDescription>
                {uiText("Phone number rentals are coming soon.")}
              </AlertDialogDescription>
            </AlertDialogHeader>
            <AlertDialogFooter>
              <AlertDialogAction>{uiText("Got it")}</AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialog>
      )}

      <AlertDialog
        open={canManage && !!phoneDeleteTarget}
        onOpenChange={(o) => !o && setPhoneDeleteTarget(null)}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              {phoneDeleteTarget && rentalOf(phoneDeleteTarget)
                ? uiText("Release phone number?")
                : uiText("Delete phone number?")}
            </AlertDialogTitle>
            <AlertDialogDescription>
              {phoneDeleteTarget && rentalOf(phoneDeleteTarget)
                ? `${phoneDeleteTarget.address} goes back to the carrier and can't be recovered. You stop paying for it, but this month isn't refunded.`
                : `${phoneDeleteTarget?.address} will no longer accept inbound calls or be available as a caller ID for this configuration.`}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{uiText("Cancel")}</AlertDialogCancel>
            <AlertDialogAction onClick={onConfirmDeletePhone}>
              {phoneDeleteTarget && rentalOf(phoneDeleteTarget)
                ? uiText("Release number")
                : uiText("Delete")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </PageShell>
  );
}
