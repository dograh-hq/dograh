import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { DograhAccountState } from "@/context/DograhAccountContext";

import BillingPage from "./page";

const mocks = vi.hoisted(() => ({
    getCredits: vi.fn(), push: vi.fn(), error: vi.fn(), success: vi.fn(),
    start: vi.fn(), verify: vi.fn(), confirm: vi.fn(), refreshConfig: vi.fn(),
    canManage: true,
    orgContext: { organization_id: 42 } as null | { organization_id: number },
    params: new URLSearchParams(),
    auth: { isAuthenticated: true, loading: false, user: { id: "user", primaryEmail: "alice@example.com" } },
    config: { deploymentMode: "saas", backendStatus: "reachable" },
    dograh: { status: "connected" as DograhAccountState, isChecking: false, refresh: vi.fn() },
    useDograhAccount: vi.fn(),
    access: null as null | { workspace: { id: number; name: string }; workspaces: { id: number; name: string }[] },
}));
vi.mock("next/navigation", () => ({
    useRouter: () => ({ push: mocks.push }), useSearchParams: () => mocks.params,
}));
vi.mock("@/client/sdk.gen", () => ({
    getBillingCreditsApiV1OrganizationsBillingCreditsGet: mocks.getCredits,
    startDograhEmailConnect: mocks.start,
    verifyDograhEmailConnect: mocks.verify,
    confirmDograhEmailConnect: mocks.confirm,
    createMpsCreditPurchaseUrlApiV1OrganizationsUsageMpsCreditsPurchaseUrlPost: vi.fn(),
}));
vi.mock("@/lib/auth", () => ({ useAuth: () => mocks.auth }));
vi.mock("@/context/AppConfigContext", () => ({
    useAppConfig: () => ({ config: mocks.config, loading: false }),
}));
vi.mock("@/context/OrgConfigContext", () => ({
    useOrgConfig: () => ({ orgContext: mocks.orgContext, loading: false, refreshConfig: mocks.refreshConfig }),
}));
vi.mock("@/context/AccessContext", () => ({ useAccess: () => ({ access: mocks.access, can: () => mocks.canManage }) }));
vi.mock("@/context/DograhAccountContext", () => ({
    useDograhAccount: mocks.useDograhAccount,
}));
vi.mock("@/hooks/useOrganizationTimezone", () => ({
    useOrganizationTimezone: () => "America/Los_Angeles",
}));
vi.mock("@/lib/metaPixel", () => ({ trackMetaInitiateCheckout: vi.fn() }));
vi.mock("sonner", () => ({ toast: { error: mocks.error, success: mocks.success } }));

const response = {
    data: { remaining_credits: 1000, total_credits_used: 25, ledger_entries: [],
        total_count: 101, total_pages: 3, page: 1 },
};

beforeEach(() => {
    vi.clearAllMocks();
    mocks.params = new URLSearchParams();
    mocks.auth.loading = false;
    mocks.config.deploymentMode = "saas";
    mocks.config.backendStatus = "reachable";
    mocks.dograh.status = "connected";
    mocks.dograh.isChecking = false;
    mocks.dograh.refresh.mockResolvedValue(undefined);
    mocks.useDograhAccount.mockReturnValue(mocks.dograh);
    mocks.getCredits.mockResolvedValue(response);
    mocks.orgContext = { organization_id: 42 };
    mocks.access = null;
    mocks.canManage = true;
    mocks.start.mockResolvedValue({ data: { device_code: "device", expires_in: 600 } });
    mocks.verify.mockResolvedValue({ data: { selected_team: { id: "team" } } });
    mocks.confirm.mockResolvedValue({ data: { status: "connected" } });
});

describe("self-hosted billing connection", () => {
    beforeEach(() => { mocks.config.deploymentMode = "oss"; });

    it.each(["missing", "invalid"] as const)("offers setup instead of a zero balance or checkout when the key is %s", async status => {
        mocks.dograh.status = status;
        mocks.getCredits.mockResolvedValue({ data: {} });
        render(<BillingPage />);
        const setup = await screen.findByRole("region", { name: status === "invalid" ? "Reconnect your Dograh account" : "Connect your Dograh account" });
        expect(screen.getAllByRole("heading")).toHaveLength(2);
        expect(within(setup).getByDisplayValue("alice@example.com")).toBeDefined();
        expect(within(setup).getByRole("button", { name: "Send verification code" })).toBeDefined();
        expect(mocks.start).not.toHaveBeenCalled();
        expect(within(setup).getByRole("link", { name: "Manage provider keys" }).getAttribute("href"))
            .toBe("/provider-connections");
        expect(screen.queryByRole("button", { name: "Add Credits" })).toBeNull();
        expect(screen.queryByText("Credits remaining")).toBeNull();
        expect(screen.queryByText("Credit Usage")).toBeNull();
    });

    it("verifies in place and loads the connected balance without a manual refresh", async () => {
        mocks.dograh.status = "missing";
        let showBalance!: () => void;
        mocks.dograh.refresh.mockImplementationOnce(async () => {
            mocks.dograh.status = "connected";
            mocks.getCredits.mockReturnValue(new Promise(resolve => {
                showBalance = () => resolve({ data: { ...response.data, connected_account: true, connected_account_name: "Acme" } });
            }));
        });
        render(<BillingPage />);
        const setup = await screen.findByRole("region", { name: "Connect your Dograh account" });
        fireEvent.click(within(setup).getByRole("button", { name: "Send verification code" }));
        const code = await within(setup).findByLabelText("Verification code");
        expect(within(setup).getByText("alice@example.com")).toBeDefined();
        expect(screen.getByRole("button", { name: "Refresh" }).hasAttribute("disabled")).toBe(true);
        expect(screen.queryByRole("link", { name: "Manage provider keys" })).toBeNull();
        fireEvent.change(code, { target: { value: "123 456" } });
        fireEvent.click(within(setup).getByRole("button", { name: "Verify email" }));
        await waitFor(() => expect(mocks.getCredits).toHaveBeenCalledTimes(2));
        expect(screen.queryByText("Credits remaining")).toBeNull();
        expect(screen.queryByRole("button", { name: "Add Credits" })).toBeNull();
        await act(async () => showBalance());
        await screen.findByText("Balance of your connected Dograh account (Acme)");
        expect(mocks.verify).toHaveBeenCalledWith(expect.objectContaining({ body: { device_code: "device", code: "123456" } }));
        expect(mocks.confirm).toHaveBeenCalledOnce();
        expect(mocks.refreshConfig).toHaveBeenCalledOnce();
        expect(mocks.dograh.refresh).toHaveBeenCalledOnce();
        expect(screen.getByRole("button", { name: "Refresh" }).hasAttribute("disabled")).toBe(false);
        expect(screen.queryByLabelText("Email address")).toBeNull();
    });

    it("lets a user correct the email without losing access to other billing actions", async () => {
        mocks.dograh.status = "invalid";
        render(<BillingPage />);
        fireEvent.click(await screen.findByRole("button", { name: "Send verification code" }));
        fireEvent.click(await screen.findByRole("button", { name: "Change email" }));
        expect(screen.getByLabelText("Email address")).toBeDefined();
        expect(screen.getByRole("button", { name: "Refresh" }).hasAttribute("disabled")).toBe(false);
        expect(screen.getByRole("link", { name: "Manage provider keys" })).toBeDefined();
        expect(mocks.verify).not.toHaveBeenCalled();
    });

    it("directs billing viewers to a workspace admin instead of offering inaccessible actions", async () => {
        mocks.dograh.status = "missing";
        mocks.canManage = false;
        render(<BillingPage />);
        await screen.findByText(/Ask a workspace admin/);
        expect(screen.queryByLabelText("Email address")).toBeNull();
        expect(screen.queryByRole("link", { name: "Manage provider keys" })).toBeNull();
        expect(screen.getByRole("button", { name: "Refresh" })).toBeDefined();
    });

    it.each(["missing", "invalid"] as const)("keeps the connected account's balance and checkout when the provider key is %s", async status => {
        mocks.dograh.status = status;
        mocks.getCredits.mockResolvedValue({ data: { ...response.data, connected_account: true, connected_account_name: "Acme" } });
        render(<BillingPage />);
        await screen.findByText("Credits remaining");
        expect(screen.getByText(/Balance of your connected Dograh account \(Acme\)/)).toBeDefined();
        expect(screen.getByRole("button", { name: "Add Credits" })).toBeDefined();
        const toggle = screen.getByText(status === "invalid" ? "Reconnect Dograh models" : "Set up Dograh models");
        expect(toggle.closest("details")?.open).toBe(false);
        fireEvent.click(toggle);
        expect(toggle.closest("details")?.open).toBe(true);
        expect(screen.getByRole("button", { name: "Send verification code" })).toBeDefined();
    });

    it.each(["missing", "invalid"] as const)("shows a failed balance request as an error, not as setup, when the key is %s", async status => {
        mocks.dograh.status = status;
        mocks.getCredits.mockResolvedValue({ error: { detail: "Could not reach Dograh" } });
        render(<BillingPage />);
        expect((await screen.findByRole("alert")).textContent).toBe("Could not reach Dograh");
        expect(screen.queryByLabelText("Email address")).toBeNull();
        expect(screen.getByRole("button", { name: "Refresh" })).toBeDefined();
    });

    it("keeps the connected account when a refresh fails with an invalid key", async () => {
        mocks.dograh.status = "invalid";
        mocks.getCredits.mockResolvedValueOnce({ data: { ...response.data, connected_account: true, connected_account_name: "Acme" } });
        render(<BillingPage />);
        await screen.findByText("Credits remaining");
        mocks.getCredits.mockResolvedValue({ error: { detail: "Could not reach Dograh" } });
        fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
        expect((await screen.findByRole("alert")).textContent).toBe("Could not reach Dograh");
        expect(screen.queryByLabelText("Email address")).toBeNull();
    });

    it("waits for the connection check before requesting a balance or offering checkout", async () => {
        mocks.dograh.status = "loading";
        const view = render(<BillingPage />);
        expect(mocks.getCredits).not.toHaveBeenCalled();
        expect(screen.queryByRole("button", { name: "Add Credits" })).toBeNull();
        mocks.dograh.status = "connected";
        view.rerender(<BillingPage />);
        expect(await screen.findByRole("button", { name: "Add Credits" })).toBeDefined();
    });

    it("rechecks a missing connection on refresh and loads credits once connected", async () => {
        mocks.dograh.status = "missing";
        mocks.dograh.refresh.mockImplementationOnce(async () => { mocks.dograh.status = "connected"; });
        render(<BillingPage />);
        fireEvent.click(await screen.findByRole("button", { name: "Refresh" }));
        expect(await screen.findByRole("button", { name: "Add Credits" })).toBeDefined();
        expect(mocks.dograh.refresh).toHaveBeenCalledOnce();
        expect(mocks.getCredits).toHaveBeenCalled();
        expect(screen.queryByLabelText("Email address")).toBeNull();
    });

    it("withholds balance requests and checkout while a cached connection is revalidated", async () => {
        mocks.dograh.isChecking = true;
        const view = render(<BillingPage />);
        expect(mocks.getCredits).not.toHaveBeenCalled();
        expect(screen.queryByRole("button", { name: "Add Credits" })).toBeNull();
        mocks.dograh.isChecking = false;
        view.rerender(<BillingPage />);
        await screen.findByRole("button", { name: "Add Credits" });

        mocks.dograh.isChecking = true;
        view.rerender(<BillingPage />);
        expect(screen.queryByRole("button", { name: "Add Credits" })).toBeNull();
        mocks.dograh.status = "invalid";
        mocks.dograh.isChecking = false;
        view.rerender(<BillingPage />);
        expect(screen.queryByRole("button", { name: "Add Credits" })).toBeNull();
        expect(screen.getByRole("heading", { name: "Reconnect your Dograh account" })).toBeDefined();
    });

    it("discards an in-flight balance when the connection becomes invalid", async () => {
        let resolveCredits!: (value: typeof response) => void;
        mocks.getCredits.mockReturnValueOnce(new Promise(resolve => { resolveCredits = resolve; }));
        const view = render(<BillingPage />);
        mocks.dograh.status = "invalid";
        view.rerender(<BillingPage />);
        expect(mocks.getCredits.mock.calls[0][0].signal.aborted).toBe(true);
        await act(async () => resolveCredits(response));
        expect(screen.queryByText("Credits remaining")).toBeNull();
        expect(screen.queryByRole("button", { name: "Add Credits" })).toBeNull();
        expect(screen.getByRole("heading", { name: "Reconnect your Dograh account" })).toBeDefined();
    });

    it("keeps balance viewing available but asks to retry verification before checkout when status is unknown", async () => {
        mocks.dograh.status = "unknown";
        render(<BillingPage />);
        await screen.findByText("Credits remaining");
        expect(screen.getByRole("status").textContent).toContain("couldn't verify");
        expect(screen.queryByRole("button", { name: "Add Credits" })).toBeNull();
        expect(screen.queryByLabelText("Email address")).toBeNull();
    });

    it("offers checkout for a connected account with no remaining credits", async () => {
        mocks.getCredits.mockResolvedValue({ data: { remaining_credits: 0, total_credits_used: 0, total_quota: 0 } });
        render(<BillingPage />);
        await screen.findByText("Credits remaining");
        expect(screen.getByRole("button", { name: "Add Credits" })).toBeDefined();
    });

    it("shows a failed balance request with a retry instead of zero usage", async () => {
        mocks.getCredits.mockResolvedValueOnce({ error: { detail: "Unable to load credit balance" } });
        render(<BillingPage />);
        expect((await screen.findByRole("alert")).textContent).toBe("Unable to load credit balance");
        expect(screen.queryByText("Credits remaining")).toBeNull();
        expect(screen.queryByText("Credit Usage")).toBeNull();
        fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
        await screen.findByText("Credits remaining");
        expect(screen.queryByRole("alert")).toBeNull();
    });

    it("keeps cloud billing independent of self-hosted connection status", async () => {
        mocks.config.deploymentMode = "saas";
        mocks.dograh.status = "missing";
        render(<BillingPage />);
        await screen.findByText("Credit Ledger");
        expect(mocks.useDograhAccount).toHaveBeenCalledWith(false);
        expect(screen.queryByLabelText("Email address")).toBeNull();
        expect(screen.getByRole("button", { name: "Add Credits" })).toBeDefined();
    });
});

describe("billing ledger filters", () => {
    it("does not offer checkout while the backend is unreachable", async () => {
        mocks.config.deploymentMode = "oss";
        mocks.config.backendStatus = "unreachable";
        render(<BillingPage />);
        await screen.findByText("Credits remaining");
        expect(screen.queryByRole("button", { name: "Add Credits" })).toBeNull();
    });

    it("shows each Agent Builder charge with request quantity and small-credit precision", async () => {
        mocks.getCredits.mockResolvedValue({ data: {
            ...response.data,
            total_count: 2, total_pages: 1,
            ledger_entries: [
                { id: 2, entry_type: "debit", origin: "agent_builder", metric_code: "agent_builder",
                    billable_quantity: 1, quantity_unit: "request", credits_delta: -0.002,
                    balance_after: 49.997, created_at: "2026-11-05T19:00:00Z" },
                { id: 1, entry_type: "debit", origin: "agent_builder", metric_code: "agent_builder",
                    billable_quantity: 1, quantity_unit: "request", credits_delta: -0.001,
                    balance_after: 49.999, created_at: "2026-11-05T18:00:00Z" },
            ],
        } });
        render(<BillingPage />);
        await screen.findByText("-0.001");
        expect(screen.getByText("-0.002")).toBeTruthy();
        expect(screen.getAllByText("1 request")).toHaveLength(2);
        const rows = screen.getAllByRole("row").filter(row => row.textContent?.includes("Agent Builder"));
        expect(rows).toHaveLength(2);
        expect(rows[0].querySelector("td")?.textContent).not.toBe(rows[1].querySelector("td")?.textContent);
    });

    it("waits for auth and defaults to all activity for all time", async () => {
        mocks.auth.loading = true;
        const view = render(<BillingPage />);
        expect(mocks.getCredits).not.toHaveBeenCalled();
        mocks.auth.loading = false;
        view.rerender(<BillingPage />);
        await screen.findByText("Credit Ledger");
        expect(mocks.getCredits.mock.calls[0][0].query).toEqual({
            page: 1, limit: 50, timezone: "America/Los_Angeles",
        });
        expect(screen.getByRole("combobox", { name: "Activity" }).textContent).toBe("All activity");
        expect(screen.getByText("All-time credits used")).toBeTruthy();
    });

    it("resets pagination when selecting Credit", async () => {
        mocks.params = new URLSearchParams("page=3");
        Element.prototype.scrollIntoView = vi.fn();
        render(<BillingPage />);
        await screen.findByText("Credit Ledger");
        fireEvent.keyDown(screen.getByRole("combobox", { name: "Activity" }), { key: "Enter" });
        fireEvent.click(await screen.findByRole("option", { name: "Credit" }));
        expect(mocks.push).toHaveBeenCalledWith("/billing?activity=credit", { scroll: false });
    });

    it("restores URL filters and resets pagination when dates are applied", async () => {
        mocks.params = new URLSearchParams("activity=debit&period=custom&start_date=2026-03-01&end_date=2026-03-31&page=3");
        render(<BillingPage />);
        await screen.findByText("Credit Ledger");
        expect(mocks.getCredits.mock.calls[0][0].query).toEqual({
            page: 3, limit: 50, entry_type: "debit", start_date: "2026-03-01",
            end_date: "2026-03-31", timezone: "America/Los_Angeles",
        });
        fireEvent.change(screen.getByLabelText("From"), { target: { value: "2026-03-08" } });
        fireEvent.change(screen.getByLabelText("To"), { target: { value: "2026-03-08" } });
        expect(mocks.getCredits).toHaveBeenCalledTimes(1);
        fireEvent.click(screen.getByRole("button", { name: "Apply dates" }));
        expect(mocks.push).toHaveBeenCalledWith(
            "/billing?activity=debit&period=custom&start_date=2026-03-08&end_date=2026-03-08", { scroll: false },
        );
    });

    it("keeps activity and dates when paging, and restores All activity", async () => {
        mocks.params = new URLSearchParams("activity=all&period=custom&start_date=2026-06-01&end_date=2026-06-30");
        render(<BillingPage />);
        await screen.findByText("Credit Ledger");
        expect(mocks.getCredits.mock.calls[0][0].query.entry_type).toBeUndefined();
        fireEvent.click(screen.getByRole("button", { name: "Next" }));
        expect(mocks.push).toHaveBeenCalledWith(
            "/billing?activity=all&period=custom&start_date=2026-06-01&end_date=2026-06-30&page=2", { scroll: false },
        );
    });

    it("ignores stale responses after filters change", async () => {
        let resolveFirst!: (value: typeof response) => void;
        mocks.getCredits.mockReturnValueOnce(new Promise(resolve => { resolveFirst = resolve; }));
        const view = render(<BillingPage />);
        mocks.params = new URLSearchParams("activity=debit");
        view.rerender(<BillingPage />);
        await screen.findByText("Credit Ledger");
        expect(mocks.getCredits.mock.calls[0][0].signal.aborted).toBe(true);
        await act(async () => resolveFirst({ data: { ...response.data, total_credits_used: 999 } }));
        expect(screen.queryByText("999")).toBeNull();
    });

    it("hides the previous filtered total while new filters load and after a failure", async () => {
        mocks.getCredits.mockResolvedValueOnce({ data: { ...response.data, filtered_debits_credits: 7 } });
        const view = render(<BillingPage />);
        await screen.findByText(/credits used across matching entries/);

        let finish!: (value: { error: { detail: string } }) => void;
        mocks.getCredits.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
        mocks.params = new URLSearchParams("activity=debit");
        view.rerender(<BillingPage />);
        expect(screen.queryByText(/credits used across matching entries/)).toBeNull();
        await act(async () => finish({ error: { detail: "Failed to refresh ledger" } }));
        await screen.findByRole("alert");
        expect(screen.queryByText(/credits used across matching entries/)).toBeNull();
    });

    it("shows filter failures instead of an empty or stale result", async () => {
        mocks.getCredits.mockResolvedValue({ error: { detail: "Invalid billing date range or timezone" } });
        render(<BillingPage />);
        await waitFor(() => expect(screen.getByRole("alert").textContent).toBe("Invalid billing date range or timezone"));
        expect(screen.queryByText("No entries match these filters.")).toBeNull();
    });

    it("links to the invoices page", async () => {
        render(<BillingPage />);
        await screen.findByText("Credit Ledger");
        expect(screen.getByRole("link", { name: "Invoices" }).getAttribute("href")).toBe("/billing/invoices");
    });

    it("preserves the OSS credit view without ledger filters", async () => {
        mocks.config.deploymentMode = "oss";
        render(<BillingPage />);
        await screen.findByText("Credits remaining");
        expect(mocks.getCredits.mock.calls[0][0].query).toEqual({ page: 1, limit: 50 });
        expect(screen.queryByLabelText("Activity")).toBeNull();
        expect(screen.getByRole("button", { name: "Add Credits" })).toBeDefined();
        expect(screen.queryByRole("link", { name: "Invoices" })).toBeNull();
    });
});

describe("workspace credits", () => {
    const acme = { id: 42, name: "Acme" };
    const other = { id: 7, name: "Other" };

    it("names the workspace the balance belongs to", async () => {
        mocks.access = { workspace: acme, workspaces: [acme] };
        render(<BillingPage />);
        expect(await screen.findByText("For Acme · 1 credit = USD $0.01")).toBeDefined();
        expect(screen.queryByText("Credits are per workspace")).toBeNull();
    });

    it("tells members of several workspaces that credits are not shared", async () => {
        mocks.access = { workspace: acme, workspaces: [acme, other] };
        render(<BillingPage />);
        expect(await screen.findByText("Credits are per workspace")).toBeDefined();
        expect(screen.getByText(/can only be used in Acme/)).toBeDefined();
        expect(screen.queryByText("Acme has no credits")).toBeNull();
    });

    it("asks for credits in an empty workspace when others have their own", async () => {
        mocks.access = { workspace: acme, workspaces: [acme, other] };
        mocks.getCredits.mockResolvedValue({ data: { ...response.data, remaining_credits: 0 } });
        render(<BillingPage />);
        expect(await screen.findByText("Acme has no credits")).toBeDefined();
        expect(screen.getByText(/Add credits to this workspace/)).toBeDefined();
        expect(screen.getByRole("button", { name: "Add Credits" })).toBeDefined();
    });

    it("leaves self-hosted balances to the connected Dograh account", async () => {
        mocks.config.deploymentMode = "oss";
        mocks.access = { workspace: acme, workspaces: [acme, other] };
        render(<BillingPage />);
        await screen.findByText("Credits remaining");
        expect(screen.queryByText("Credits are per workspace")).toBeNull();
        expect(screen.getByText("1 credit = USD $0.01")).toBeDefined();
    });

    it("names the connected Dograh account whose balance a self-hosted workspace sees", async () => {
        mocks.config.deploymentMode = "oss";
        mocks.getCredits.mockResolvedValue({ data: {
            remaining_credits: 90, total_credits_used: 10, total_quota: 100,
            connected_account: true, connected_account_name: "Acme",
        } });
        render(<BillingPage />);
        expect(await screen.findByText("Balance of your connected Dograh account (Acme)")).toBeDefined();
        expect(screen.getByText(/charged to the Dograh key in their model configuration/)).toBeDefined();
        expect(screen.getByText("Usage on your connected Dograh account")).toBeDefined();
    });
});

describe("plans and pricing link", () => {
    it("is offered to hosted workspaces, without loading prices here", async () => {
        render(<BillingPage />);
        expect((await screen.findByRole("link", { name: "Plans & pricing" })).getAttribute("href")).toBe("/billing/plans");
    });

    it.each([[true, 1], [false, 0]])("follows the connected account when self-hosted (%s)", async (connected, links) => {
        mocks.config.deploymentMode = "oss";
        mocks.getCredits.mockResolvedValue({ data: { ...response.data, connected_account: connected } });
        render(<BillingPage />);
        await screen.findByText("Credits remaining");
        expect(screen.queryAllByRole("link", { name: "Plans & pricing" })).toHaveLength(links);
    });
});

it("shows a text chat as a number of messages", async () => {
    mocks.getCredits.mockResolvedValue({ data: {
        ...response.data, filtered_debits_credits: 6, ledger_entries: [{
            id: 5, origin: "llm_usage", entry_type: "debit", credits_delta: -6,
            created_at: "2026-12-11T00:00:00Z", metric_code: "ai_message",
            billable_quantity: 12, quantity_unit: "message",
        }],
    } });
    render(<BillingPage />);
    expect(await screen.findByText("AI messages")).toBeTruthy();
    expect(screen.getByText("12 messages")).toBeTruthy();
    expect(screen.getByText("-6")).toBeTruthy();
});
