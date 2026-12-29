"use client";

import { Loader2, Search } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { toast } from "sonner";

import {
  purchasePhoneNumberApiV1OrganizationsTelephonyConfigsConfigIdPhoneNumbersPurchasePost,
  searchAvailablePhoneNumbersApiV1OrganizationsTelephonyConfigsConfigIdAvailablePhoneNumbersGet,
} from "@/client/sdk.gen";
import type { AvailablePhoneNumber, PhoneNumberResponse } from "@/client/types.gen";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { detailFromError } from "@/lib/apiError";
import { useAuth } from "@/lib/auth";
import { uiText } from "@/lib/uiText";
import { createUuid } from "@/lib/uuid";

import { formatCredits, rentalOf } from "./rentedPhoneNumber";

interface BuyPhoneNumberDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  configId: number;
  retryOnly?: boolean;
  reservation?: Pick<PhoneNumberResponse, "address" | "label" | "extra_metadata">;
  onRefresh: () => void;
}

type SelectedNumber = Pick<AvailablePhoneNumber, "number" | "monthly_price_credits">;

interface PendingPurchase {
  number: SelectedNumber;
  key: string;
  label?: string;
  attemptedAt?: number;
}

function readPending(storageKey: string): PendingPurchase | null {
  try {
    const saved = localStorage.getItem(storageKey);
    if (!saved) return null;
    const attempt = JSON.parse(saved);
    if (typeof attempt?.number?.number === "string" && typeof attempt.key === "string") {
      return attempt;
    }
  } catch { /* Server-side reservations also survive a reload. */ }
  return null;
}

function clearPending(storageKey: string, key: string) {
  // A second tab may already have moved on to another purchase.
  if (readPending(storageKey)?.key !== key) return;
  try { localStorage.removeItem(storageKey); } catch { /* optional persistence */ }
}

// Only a fresh, successful server listing can retire the browser copy.
// The server keeps a reservation until MPS confirms the outcome or a full
// sweep finds no matching rental after the purchase window.
export function reconcilePendingPurchase(
  configId: number,
  numbers: PhoneNumberResponse[],
  requestedAt: number,
) {
  const storageKey = `managed-number-purchase:${configId}`;
  const saved = readPending(storageKey);
  if (!saved?.attemptedAt || requestedAt - saved.attemptedAt < 15 * 60_000) return;
  if (!numbers.some((n) => rentalOf(n)?.idempotency_key === saved.key)) {
    clearPending(storageKey, saved.key);
  }
}

/**
 * Search the numbers Dograh can rent on a managed configuration and buy one.
 * Dograh-managed numbers are US local numbers for now, so the only filter is
 * an area code.
 */
export function BuyPhoneNumberDialog({
  open,
  onOpenChange,
  configId,
  reservation,
  retryOnly = false,
  onRefresh,
}: BuyPhoneNumberDialogProps) {
  const { user, loading: authLoading } = useAuth();
  const [areaCode, setAreaCode] = useState("");
  const [results, setResults] = useState<AvailablePhoneNumber[] | null>(null);
  const [searching, setSearching] = useState(false);
  const [selected, setSelected] = useState<SelectedNumber | null>(null);
  const [pending, setPending] = useState(false);
  const [label, setLabel] = useState("");
  const [buying, setBuying] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // One key per number the customer decides to buy, reused when they retry,
  // so a request that timed out can never buy (or charge for) a second one.
  const [purchaseKey, setPurchaseKey] = useState("");
  const pendingKey = `managed-number-purchase:${configId}`;

  const restorePurchase = useCallback((attempt: PendingPurchase) => {
    setPending(true);
    setSelected(attempt.number);
    setPurchaseKey(attempt.key);
    setLabel(attempt.label ?? "");
  }, []);

  useEffect(() => {
    if (!open) return;
    setAreaCode("");
    setResults(null);
    setSelected(null);
    setPending(false);
    setLabel("");
    setError(null);
    const saved = readPending(pendingKey);
    if (saved) {
      restorePurchase(saved);
      return;
    }
    const key = reservation && rentalOf(reservation)?.idempotency_key;
    if (reservation && key) {
      restorePurchase({
        number: { number: reservation.address, monthly_price_credits: "" },
        label: reservation.label ?? "",
        key,
      });
    }
  }, [open, pendingKey, reservation, restorePurchase]);

  const search = async () => {
    if (authLoading || !user || pending || buying || retryOnly) return;
    setSearching(true);
    setError(null);
    setSelected(null);
    try {
      const res =
        await searchAvailablePhoneNumbersApiV1OrganizationsTelephonyConfigsConfigIdAvailablePhoneNumbersGet(
          {
            path: { config_id: configId },
            query: {
              country_iso: "US",
              number_type: "local",
              pattern: areaCode || undefined,
            },
          },
        );
      if (res.error) {
        setResults(null);
        setError(detailFromError(res.error, uiText("Failed to search numbers")));
        return;
      }
      setResults(res.data?.numbers ?? []);
    } catch {
      setError(uiText("Failed to search numbers"));
    } finally {
      setSearching(false);
    }
  };

  const choose = (number: AvailablePhoneNumber) => {
    if (pending || buying || retryOnly) return;
    if (selected?.number !== number.number) setPurchaseKey(createUuid());
    setSelected(number);
    setError(null);
  };

  const buy = async () => {
    if (!selected || authLoading || !user || buying || (retryOnly && !pending)) return;
    const saved = readPending(pendingKey);
    if (saved && saved.key !== purchaseKey) {
      restorePurchase(saved);
      setError(uiText("Another tab started a purchase. Confirm that purchase first."));
      return;
    }
    setBuying(true);
    setPending(true);
    setError(null);
    try {
      localStorage.setItem(
        pendingKey,
        JSON.stringify({ number: selected, key: purchaseKey, label, attemptedAt: Date.now() }),
      );
    } catch { /* Keep the in-memory retry identity. */ }
    try {
      const res =
        await purchasePhoneNumberApiV1OrganizationsTelephonyConfigsConfigIdPhoneNumbersPurchasePost(
          {
            path: { config_id: configId },
            body: {
              number: selected.number,
              idempotency_key: purchaseKey,
              label: label.trim() || null,
            },
          },
        );
      if (!res.data?.id) {
        const detail = (res.error as { detail?: unknown } | undefined)?.detail;
        const reason = detail && typeof detail === "object" && "error" in detail
          ? detail.error
          : undefined;
        setError(
          detail && typeof detail === "object" && "message" in detail &&
            typeof detail.message === "string"
            ? detail.message
            : detailFromError(res.error, "") || uiText("Couldn't confirm the purchase. Retry to check its status."),
        );
        // MPS uses 409 for both a definite refusal and a pending purchase.
        // Transport failures and server errors leave the outcome unknown.
        const refused = [400, 402, 404, 409, 422].includes(res.response?.status ?? 0);
        if (reason === "purchase_failed" || (refused && reason !== "purchase_in_progress")) {
          clearPending(pendingKey, purchaseKey);
          setPending(false);
          setPurchaseKey(createUuid());
          if (retryOnly || !selected.monthly_price_credits) setSelected(null);
        }
        return;
      }
      clearPending(pendingKey, purchaseKey);
      setPending(false);
      if (rentalOf(res.data)?.status === "purchasing") {
        toast.info(`Purchase pending for ${selected.number}`);
      } else {
        toast.success(`${selected.number} added to this configuration`);
      }
      onRefresh();
      onOpenChange(false);
    } catch {
      // The purchase may have gone through; retrying reuses the same key.
      setError(uiText("Couldn't confirm the purchase. Try again — you won't be charged twice."));
    } finally {
      setBuying(false);
    }
  };

  const dismiss = () => {
    if (buying) return;
    onOpenChange(false);
    if (pending || reservation) onRefresh();
  };

  const price = selected ? formatCredits(selected.monthly_price_credits) : null;

  return (
    <Dialog open={open} onOpenChange={(next) => !next && dismiss()}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>{retryOnly ? uiText("Retry purchase") : uiText("Buy a phone number")}</DialogTitle>
          <DialogDescription>
            {retryOnly
              ? uiText("New purchases are disabled. You can still finish the original purchase.")
              : uiText("US local numbers, paid from your Dograh credits.")}
          </DialogDescription>
        </DialogHeader>

        {!retryOnly && (
          <form
            className="flex items-end gap-2"
            onSubmit={(event) => {
              event.preventDefault();
              search();
            }}
          >
            <div className="flex-1 space-y-2">
              <Label htmlFor="buy-number-area-code">{uiText("Area code (optional)")}</Label>
              <Input
                id="buy-number-area-code"
                inputMode="numeric"
                placeholder="415"
                value={areaCode}
                onChange={(event) =>
                  setAreaCode(event.target.value.replace(/\D/g, "").slice(0, 10))
                }
                disabled={searching || buying || pending}
              />
            </div>
            <Button type="submit" variant="outline" disabled={searching || buying || pending}>
              {searching ? (
                <Loader2 className="h-4 w-4 mr-2 animate-spin" />
              ) : (
                <Search className="h-4 w-4 mr-2" />
              )}
              {uiText("Search")}
            </Button>
          </form>
        )}

        {results !== null &&
          (results.length === 0 ? (
            <p className="text-sm text-muted-foreground">
              {uiText("No numbers available")}{areaCode ? ` in area code ${areaCode}` : ""}{uiText(". Try another area code.")}
            </p>
          ) : (
            <ul
              className="max-h-64 space-y-1 overflow-y-auto"
              aria-label={uiText("Available numbers")}
            >
              {results.map((number) => {
                const isSelected = selected?.number === number.number;
                const place = [number.city, number.region].filter(Boolean).join(", ");
                return (
                  <li key={number.number}>
                    <button
                      type="button"
                      onClick={() => choose(number)}
                      aria-pressed={isSelected}
                      disabled={buying || pending}
                      className={`flex w-full items-center justify-between gap-3 rounded-md border px-3 py-2 text-left text-sm ${
                        isSelected
                          ? "border-primary bg-primary/5"
                          : "hover:bg-muted/50"
                      }`}
                    >
                      <span>
                        <span className="font-mono">{number.number}</span>
                        {place && (
                          <span className="ml-2 text-muted-foreground">{place}</span>
                        )}
                      </span>
                      <span className="shrink-0 text-muted-foreground">
                        {formatCredits(number.monthly_price_credits)} {uiText("credits/month")}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          ))}

        {selected && (
          <div className="space-y-2">
            <Label htmlFor="buy-number-label">{uiText("Label (optional)")}</Label>
            <Input
              id="buy-number-label"
              maxLength={64}
              placeholder={uiText("Sales line")}
              value={label}
              onChange={(event) => setLabel(event.target.value)}
              disabled={buying || pending}
            />
            {pending ? (
              <p className="text-sm">
                {uiText("Purchase pending for")} {selected.number}{uiText(". Retrying can complete the purchase and charge the first month if it hasn’t gone through yet. You won’t pay twice.")}
              </p>
            ) : (
              <p className="text-xs text-muted-foreground">
                {uiText("You’ll pay")} {price} {uiText("credits now and each month at renewal. If your balance is too low at renewal, the carrier takes the number back permanently. There’s no grace period. You’ll also pay the carrier’s cost for each call after it ends.")}
              </p>
            )}
          </div>
        )}

        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}

        <DialogFooter>
          <Button
            variant="outline"
            onClick={dismiss}
            disabled={buying}
          >
            {uiText("Cancel")}
          </Button>
          {(!retryOnly || pending) && (
            <Button onClick={buy} disabled={!selected || buying}>
              {buying && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
              {pending ? uiText("Retry purchase") : selected ? `Buy for ${price} credits` : uiText("Buy number")}
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
