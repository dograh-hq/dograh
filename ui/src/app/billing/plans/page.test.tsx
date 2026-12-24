import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import PlansPage from "./page";

const mocks = vi.hoisted(() => ({
    getRates: vi.fn(),
    auth: { isAuthenticated: true, loading: false, redirectToLogin: vi.fn() },
    config: { deploymentMode: "saas" },
    orgContext: { organization_id: 42 } as null | { organization_id: number },
    orgError: null as Error | null,
    configLoading: false,
}));
vi.mock("@/client/sdk.gen", () => ({
    getBillingRatesApiV1OrganizationsBillingRatesGet: mocks.getRates,
}));
vi.mock("@/lib/auth", () => ({ useAuth: () => mocks.auth }));
vi.mock("@/context/AppConfigContext", () => ({
    useAppConfig: () => ({ config: mocks.config, loading: mocks.configLoading }),
}));
vi.mock("@/context/OrgConfigContext", () => ({
    useOrgConfig: () => ({ orgContext: mocks.orgContext, loading: false, error: mocks.orgError }),
}));

const minute = (price_per_minute: number, rounding_policy: string) => ({
    display_name: "", price_per_minute, currency: "USD", rounding_policy,
});
const aiMessage = {
    price_per_message: 0.005, currency: "USD", input_tokens_per_message: 16000,
    concurrent_requests: 20,
};

beforeEach(() => {
    vi.clearAllMocks();
    mocks.config.deploymentMode = "saas";
    mocks.orgContext = { organization_id: 42 };
    mocks.orgError = null;
    mocks.configLoading = false;
});

describe("plans page", () => {
    it("shows the voice, message and limit figures MPS reports", async () => {
        mocks.getRates.mockResolvedValue({ data: {
            platform_fee: minute(0.01, "ceil_minute"), dograh_models: minute(0.045, "ceil_1_second"),
            ai_message: aiMessage,
        } });
        render(<PlansPage />);

        expect(await screen.findByText("4.5¢")).toBeTruthy();
        expect(screen.getByText("1¢")).toBeTruthy();
        expect(screen.getByText("Rounded up to whole minutes per call.")).toBeTruthy();
        expect(screen.getByText("$0.005")).toBeTruthy();
        expect(screen.getByText("20")).toBeTruthy();
    });

    it("leaves text chats out until they are charged", async () => {
        mocks.getRates.mockResolvedValue({ data: {
            platform_fee: minute(0.01, "ceil_minute"), dograh_models: null, ai_message: null,
        } });
        render(<PlansPage />);

        expect(await screen.findByText("Platform fee")).toBeTruthy();
        expect(screen.queryByText("AI messages")).toBeNull();
        expect(screen.queryByText("Limits")).toBeNull();
    });

    it("asks a self-hosted workspace without prices to connect an account", async () => {
        mocks.config.deploymentMode = "oss";
        mocks.getRates.mockResolvedValue({ data: { platform_fee: null, dograh_models: null, ai_message: null } });
        render(<PlansPage />);

        expect((await screen.findByRole("link", { name: "Model Configurations" })).getAttribute("href"))
            .toBe("/model-configurations");
    });

    it("shows why prices could not be loaded", async () => {
        mocks.getRates.mockResolvedValue({ error: { detail: "MPS is unavailable" } });
        render(<PlansPage />);

        expect((await screen.findByRole("alert")).textContent).toBe("MPS is unavailable");
    });

    it("waits for the app config before asking", async () => {
        mocks.configLoading = true;
        mocks.getRates.mockResolvedValue({ data: { platform_fee: minute(0.01, "none") } });
        const view = render(<PlansPage />);
        expect(mocks.getRates).not.toHaveBeenCalled();

        mocks.configLoading = false;
        view.rerender(<PlansPage />);
        expect(await screen.findByText("1¢")).toBeTruthy();
    });

    it("shows an error when the workspace cannot be loaded", () => {
        mocks.orgContext = null;
        mocks.orgError = new Error("Failed to load workspace");
        render(<PlansPage />);
        expect(screen.getByRole("alert").textContent).toBe("Failed to load workspace");
    });

    it("waits for the workspace", () => {
        mocks.orgContext = null;
        render(<PlansPage />);
        expect(mocks.getRates).not.toHaveBeenCalled();
    });
});
