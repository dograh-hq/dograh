import type { PhoneNumberResponse } from "@/client/types.gen";

/** What a phone-number row keeps of the rental Dograh bought it under. */
export interface PhoneNumberRental {
  rental_id: string;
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
export function rentalOf(number: PhoneNumberResponse): PhoneNumberRental | null {
  const provider = number.extra_metadata?.provider;
  if (!provider || typeof provider !== "object") return null;
  const rental = (provider as Record<string, unknown>).rental;
  if (!rental || typeof rental !== "object") return null;
  const rentalId = (rental as Record<string, unknown>).rental_id;
  return typeof rentalId === "string" && rentalId
    ? (rental as PhoneNumberRental)
    : null;
}

/** "50.0000" → "50"; keeps cents only when there are some. */
export function formatCredits(value: string | null | undefined): string {
  const amount = Number(value);
  if (!Number.isFinite(amount)) return value ?? "";
  return Number.isInteger(amount) ? String(amount) : amount.toFixed(2);
}
