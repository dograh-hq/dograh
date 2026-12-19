import type { PhoneNumberResponse } from "@/client/types.gen";

/** What a phone-number row keeps of the rental Dograh bought it under. */
export interface PhoneNumberRental {
  rental_id?: string;
  idempotency_key?: string;
  status?: string | null;
  monthly_price_credits?: string | null;
  current_period_start?: string | null;
  current_period_end?: string | null;
}

/**
 * The rental behind a number bought through Dograh, or null for a number the
 * customer brought. The backend stores it under the provider-metadata key,
 * which only Dograh writes.
 */
export function rentalOf(number: Pick<PhoneNumberResponse, "extra_metadata">): PhoneNumberRental | null {
  const provider = number.extra_metadata?.provider;
  if (!provider || typeof provider !== "object") return null;
  const rental = (provider as Record<string, unknown>).rental;
  if (!rental || typeof rental !== "object") return null;
  const { rental_id, idempotency_key, status } = rental as PhoneNumberRental;
  if (typeof rental_id === "string" && rental_id) return rental as PhoneNumberRental;
  if (status === "purchasing" && typeof idempotency_key === "string" && idempotency_key) {
    return rental as PhoneNumberRental;
  }
  return null;
}

/** "50.0000" → "50"; keeps cents only when there are some. */
export function formatCredits(value: string | null | undefined): string {
  if (!value?.trim()) return "";
  const amount = Number(value);
  if (!Number.isFinite(amount)) return value ?? "";
  return Number.isInteger(amount) ? String(amount) : amount.toFixed(2);
}

export function rentalLabel(rental: PhoneNumberRental): string {
  if (rental.status === "purchasing") return "Purchase pending";
  if (rental.status !== "active") return `Rental ${rental.status ?? "unknown"}`;
  const price = formatCredits(rental.monthly_price_credits);
  return price ? `Bought · ${price} credits/mo` : "Bought";
}
