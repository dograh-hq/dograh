import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { BillingRatesCard, formatRatePerMinute } from "./BillingRatesCard";

const mocks = vi.hoisted(() => ({ getRates: vi.fn() }));
vi.mock("@/client/sdk.gen", () => ({
    getBillingRatesApiV1OrganizationsBillingRatesGet: mocks.getRates,
}));

const rate = (price_per_minute: number, rounding_policy: string) => ({
    display_name: "", price_per_minute, currency: "USD", rounding_policy,
});

describe("BillingRatesCard", () => {
    beforeEach(() => mocks.getRates.mockReset());

    it("shows the platform fee and the Dograh model rate in cents", async () => {
        mocks.getRates.mockResolvedValue({
            data: { platform_fee: rate(0.01, "ceil_minute"), dograh_models: rate(0.045, "ceil_1_second") },
        });
        render(<BillingRatesCard organizationId={42} />);

        expect(await screen.findByText("4.5¢/min")).toBeTruthy();
        expect(screen.getByText("1¢/min")).toBeTruthy();
        expect(screen.getByText("Rounded up to whole minutes per call.")).toBeTruthy();
        expect(screen.getByText("Rounded up in 1-second increments per call.")).toBeTruthy();
    });

    it("says so when MPS prices nothing for the workspace", async () => {
        mocks.getRates.mockResolvedValue({ data: { platform_fee: null, dograh_models: null } });
        render(<BillingRatesCard organizationId={42} />);

        expect(await screen.findByText("Rates are not available right now.")).toBeTruthy();
    });

    it("says so when the rates cannot be loaded", async () => {
        mocks.getRates.mockResolvedValue({ error: { detail: "MPS is unavailable" } });
        render(<BillingRatesCard organizationId={42} />);

        expect(await screen.findByText("MPS is unavailable")).toBeTruthy();
    });

    it("does not ask before the workspace is known", () => {
        render(<BillingRatesCard organizationId={undefined} />);
        expect(mocks.getRates).not.toHaveBeenCalled();
    });
});

describe("formatRatePerMinute", () => {
    it("avoids floating point noise", () => {
        expect(formatRatePerMinute(rate(0.07, "none"))).toBe("7¢/min");
        expect(formatRatePerMinute(rate(0.04, "none"))).toBe("4¢/min");
    });
});

describe("BillingRatesCard self-hosted", () => {
    beforeEach(() => mocks.getRates.mockReset());

    it("shows only the Dograh model rate of the connected account", async () => {
        mocks.getRates.mockResolvedValue({
            data: { platform_fee: null, dograh_models: rate(0.04, "ceil_1_second") },
        });
        render(<BillingRatesCard organizationId={42} selfHosted />);

        expect(await screen.findByText("4¢/min")).toBeTruthy();
        expect(screen.getByText("Calls that use Dograh models")).toBeTruthy();
        expect(screen.queryByText("Platform fee")).toBeNull();
    });
});

describe("BillingRatesCard refresh", () => {
    beforeEach(() => mocks.getRates.mockReset());

    it("asks again when the page refreshes", async () => {
        mocks.getRates.mockResolvedValueOnce({ error: { detail: "MPS is unavailable" } });
        const { rerender } = render(<BillingRatesCard organizationId={42} refreshKey={0} />);
        expect(await screen.findByText("MPS is unavailable")).toBeTruthy();

        mocks.getRates.mockResolvedValueOnce({
            data: { platform_fee: rate(0.01, "ceil_minute"), dograh_models: rate(0.04, "ceil_1_second") },
        });
        rerender(<BillingRatesCard organizationId={42} refreshKey={1} />);

        expect(await screen.findByText("4¢/min")).toBeTruthy();
        expect(mocks.getRates).toHaveBeenCalledTimes(2);
    });
});
