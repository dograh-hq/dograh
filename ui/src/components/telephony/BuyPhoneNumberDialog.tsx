"use client";

import { Loader2, Search } from "lucide-react";
import { useEffect, useState } from "react";
import { toast } from "sonner";

import {
  purchasePhoneNumberApiV1OrganizationsTelephonyConfigsConfigIdPhoneNumbersPurchasePost,
  searchAvailablePhoneNumbersApiV1OrganizationsTelephonyConfigsConfigIdAvailablePhoneNumbersGet,
} from "@/client/sdk.gen";
import type { AvailablePhoneNumber } from "@/client/types.gen";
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

import { formatCredits } from "./rentedPhoneNumber";

interface BuyPhoneNumberDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  configId: number;
  onPurchased: () => void;
}

function newPurchaseKey(): string {
  return typeof crypto !== "undefined" && "randomUUID" in crypto
    ? crypto.randomUUID()
    : `${Date.now()}-${Math.random().toString(36).slice(2)}`;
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
  onPurchased,
}: BuyPhoneNumberDialogProps) {
  const { getAccessToken } = useAuth();
  const [areaCode, setAreaCode] = useState("");
  const [results, setResults] = useState<AvailablePhoneNumber[] | null>(null);
  const [searching, setSearching] = useState(false);
  const [selected, setSelected] = useState<AvailablePhoneNumber | null>(null);
  const [label, setLabel] = useState("");
  const [buying, setBuying] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // One key per number the customer decides to buy, reused when they retry,
  // so a request that timed out can never buy (or charge for) a second one.
  const [purchaseKey, setPurchaseKey] = useState("");
  const pendingKey = `managed-number-purchase:${configId}`;

  useEffect(() => {
    if (!open) return;
    setAreaCode("");
    setResults(null);
    setSelected(null);
    setLabel("");
    setError(null);
    try {
      const saved = localStorage.getItem(pendingKey);
      if (saved) {
        const pending = JSON.parse(saved);
        if (pending.number?.number && typeof pending.key === "string") {
          setSelected(pending.number);
          setPurchaseKey(pending.key);
          setError("A previous purchase may be pending. Retry to confirm it without paying twice.");
        }
      }
    } catch { /* Storage may be unavailable. In-dialog retries still work. */ }
  }, [open, pendingKey]);

  const search = async () => {
    setSearching(true);
    setError(null);
    setSelected(null);
    try {
      const token = await getAccessToken();
      const res =
        await searchAvailablePhoneNumbersApiV1OrganizationsTelephonyConfigsConfigIdAvailablePhoneNumbersGet(
          {
            headers: { Authorization: `Bearer ${token}` },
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
        setError(detailFromError(res.error, "Failed to search numbers"));
        return;
      }
      setResults(res.data?.numbers ?? []);
    } catch {
      setError("Failed to search numbers");
    } finally {
      setSearching(false);
    }
  };

  const choose = (number: AvailablePhoneNumber) => {
    if (selected?.number !== number.number) setPurchaseKey(newPurchaseKey());
    setSelected(number);
    setError(null);
  };

  const buy = async () => {
    if (!selected) return;
    setBuying(true);
    setError(null);
    try {
      localStorage.setItem(pendingKey, JSON.stringify({number: selected, key: purchaseKey}));
    } catch { /* Keep the in-memory retry identity. */ }
    try {
      const token = await getAccessToken();
      const res =
        await purchasePhoneNumberApiV1OrganizationsTelephonyConfigsConfigIdPhoneNumbersPurchasePost(
          {
            headers: { Authorization: `Bearer ${token}` },
            path: { config_id: configId },
            body: {
              number: selected.number,
              idempotency_key: purchaseKey,
              label: label.trim() || null,
            },
          },
        );
      if (res.error) {
        const detail = (res.error as { detail?: unknown }).detail;
        if (detail && typeof detail === "object" && "error" in detail &&
            detail.error === "purchase_failed" && "message" in detail &&
            typeof detail.message === "string") {
          setError(detail.message);
          // The backend confirmed failure and reversed any debit. A new click
          // may create a new purchase. Timeouts/pending results keep the old key.
          try { localStorage.removeItem(pendingKey); } catch { /* optional persistence */ }
          setPurchaseKey(newPurchaseKey());
        } else {
          setError(detailFromError(res.error, "Failed to buy this number"));
        }
        return;
      }
      try { localStorage.removeItem(pendingKey); } catch { /* optional persistence */ }
      toast.success(`${selected.number} added to this configuration`);
      onPurchased();
      onOpenChange(false);
    } catch {
      // The purchase may have gone through; retrying reuses the same key.
      setError("Couldn't confirm the purchase. Try again — you won't be charged twice.");
    } finally {
      setBuying(false);
    }
  };

  const price = selected ? formatCredits(selected.monthly_price_credits) : null;

  return (
    <Dialog open={open} onOpenChange={(next) => !buying && onOpenChange(next)}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>Buy a phone number</DialogTitle>
          <DialogDescription>
            US local numbers, paid from your Dograh credits.
          </DialogDescription>
        </DialogHeader>

        <form
          className="flex items-end gap-2"
          onSubmit={(event) => {
            event.preventDefault();
            search();
          }}
        >
          <div className="flex-1 space-y-2">
            <Label htmlFor="buy-number-area-code">Area code (optional)</Label>
            <Input
              id="buy-number-area-code"
              inputMode="numeric"
              placeholder="415"
              value={areaCode}
              onChange={(event) =>
                setAreaCode(event.target.value.replace(/\D/g, "").slice(0, 10))
              }
              disabled={searching || buying}
            />
          </div>
          <Button type="submit" variant="outline" disabled={searching || buying}>
            {searching ? (
              <Loader2 className="h-4 w-4 mr-2 animate-spin" />
            ) : (
              <Search className="h-4 w-4 mr-2" />
            )}
            Search
          </Button>
        </form>

        {results !== null &&
          (results.length === 0 ? (
            <p className="text-sm text-muted-foreground">
              No numbers available{areaCode ? ` in area code ${areaCode}` : ""}. Try
              another area code.
            </p>
          ) : (
            <ul
              className="max-h-64 space-y-1 overflow-y-auto"
              aria-label="Available numbers"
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
                      disabled={buying}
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
                        {formatCredits(number.monthly_price_credits)} credits/month
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          ))}

        {selected && (
          <div className="space-y-2">
            <Label htmlFor="buy-number-label">Label (optional)</Label>
            <Input
              id="buy-number-label"
              maxLength={64}
              placeholder="Sales line"
              value={label}
              onChange={(event) => setLabel(event.target.value)}
              disabled={buying}
            />
            <p className="text-xs text-muted-foreground">
              {price} credits are charged now for the first month. Releasing a
              number later is permanent: it goes back to the carrier. It renews monthly;
              insufficient credits at renewal cause permanent release without a grace period.
              Carrier calls are charged separately after completion at carrier cost.
            </p>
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
            onClick={() => onOpenChange(false)}
            disabled={buying}
          >
            Cancel
          </Button>
          <Button onClick={buy} disabled={!selected || buying}>
            {buying && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
            {selected ? `Buy for ${price} credits` : "Buy number"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
