import { describe, expect, it } from "vitest";

import { formatPrice, formatRoundingPolicy } from "@/lib/billingDisplay";

describe("formatRoundingPolicy", () => {
    it.each([
        ["ceil_minute", "Rounded up to whole minutes per call."],
        ["ceil_1_minute", "Rounded up to whole minutes per call."],
        ["ceil_15_seconds", "Rounded up in 15-second increments per call."],
        ["ceil_30_second", "Rounded up in 30-second increments per call."],
        ["ceil_2_minutes", "Rounded up in 2-minute increments per call."],
        ["none", "Billed using exact measured usage."],
        ["custom_contract", "Billing policy: custom contract."],
        ["", "Billing policy details are unavailable."],
    ])("formats %s", (policy, expected) => {
        expect(formatRoundingPolicy(policy)).toBe(expected);
    });
});

it("formats prices without floating point noise", () => {
    expect(formatPrice(0.07, "USD")).toBe("7¢");
    expect(formatPrice(0.005, "USD")).toBe("$0.005");
    expect(formatPrice(2, "EUR")).toBe("2 EUR");
});
