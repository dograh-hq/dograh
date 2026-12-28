import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { impersonateAsSuperadmin } from "@/lib/auth/impersonate";

import SuperadminPage from "./page";

const mocks = vi.hoisted(() => ({
    fetch: vi.fn(),
    getAccessToken: vi.fn(),
    impersonate: vi.fn(),
}));

vi.mock("@/lib/auth", () => ({
    useAuth: () => ({ user: { id: "admin" }, getAccessToken: mocks.getAccessToken }),
}));

vi.mock("@/client/sdk.gen", () => ({
    impersonateApiV1SuperuserImpersonatePost: mocks.impersonate,
}));

function makeTab() {
    return {
        opener: window as Window | null,
        location: { href: "", replace(url: string) { this.href = url; } },
        close: vi.fn(),
    };
}

describe("superadmin deployment selection", () => {
    let tab: ReturnType<typeof makeTab>;

    beforeEach(() => {
        vi.clearAllMocks();
        vi.stubEnv("NEXT_PUBLIC_APP_URL", "https://app.dograh.com");
        mocks.getAccessToken.mockResolvedValue("admin-access-token");
        mocks.impersonate.mockResolvedValue({ data: { code: "one-time-code" } });
        vi.stubGlobal("fetch", mocks.fetch);
        mocks.fetch.mockImplementation(async (_url, options) => JSON.parse(options.body).prepare
            ? Response.json({ challenge: "a".repeat(64) })
            : new Response(null, { status: 204 }));
        const held = new Set<string>();
        vi.stubGlobal("navigator", {
            locks: {
                async request(name: string, options: LockOptions, callback: LockGrantedCallback) {
                    expect(options.ifAvailable).toBe(true);
                    if (held.has(name)) return callback(null);
                    held.add(name);
                    try {
                        return await callback({ name, mode: "exclusive" });
                    } finally {
                        held.delete(name);
                    }
                },
            },
        });
        tab = makeTab();
        vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
        Element.prototype.scrollIntoView = vi.fn();
    });

    afterEach(() => {
        vi.restoreAllMocks();
        vi.unstubAllEnvs();
        vi.unstubAllGlobals();
    });

    describe.each([
        { deployment: "Europe (EU) — eu.dograh.com", origin: "https://eu.dograh.com" },
        { deployment: "India (IN) — in.dograh.com", origin: "https://in.dograh.com" },
    ])("$deployment", ({ deployment, origin }) => {
        it.each([
            { label: "Provider User ID", value: "provider-user", button: "Impersonate by Provider ID", body: { provider_user_id: "provider-user" } },
            { label: "Email Address", value: "user@example.com", button: "Impersonate by Email", body: { email: "user@example.com" } },
        ])("opens the selected deployment when impersonating by $label", async ({ label, value, button, body }) => {
            render(<SuperadminPage />);
            fireEvent.keyDown(screen.getByRole("combobox", { name: "Deployment" }), { key: "Enter" });
            fireEvent.click(await screen.findByRole("option", { name: deployment }));
            fireEvent.change(screen.getByLabelText(label), { target: { value } });
            fireEvent.click(screen.getByRole("button", { name: button }));

            await waitFor(() => expect(tab.location.href).not.toBe(""));
            const destination = new URL(tab.location.href);
            expect(destination.origin).toBe(origin);
            expect(destination.pathname).toBe("/workflow");
            expect(destination.search).toBe("");
            expect(mocks.fetch).toHaveBeenCalledTimes(2);
            for (const [url, options] of mocks.fetch.mock.calls) {
                expect(url.href).toBe(origin + "/impersonate");
                expect(options.method).toBe("POST");
                expect(options.credentials).toBe("include");
                expect(options.redirect).toBe("error");
                expect(JSON.stringify(options)).not.toContain("admin-access-token");
            }
            expect(JSON.parse(mocks.fetch.mock.calls[0][1].body)).toEqual({ prepare: true });
            expect(JSON.parse(mocks.fetch.mock.calls[1][1].body)).toEqual({ code: "one-time-code" });
            expect(tab.opener).toBeNull();
            expect(window.open).toHaveBeenCalledWith("", "_blank");
            expect(mocks.impersonate).toHaveBeenCalledWith({
                body: { ...body, destination: origin, challenge: "a".repeat(64) },
                redirect: "error",
                headers: { Authorization: "Bearer admin-access-token" },
            });
        });
    });

    it.each(["https://app.dograh.com", "https://staging.dograh.com", ""])(
        "preserves the default destination with NEXT_PUBLIC_APP_URL=%s",
        async (appUrl) => {
            vi.stubEnv("NEXT_PUBLIC_APP_URL", appUrl);
            render(<SuperadminPage />);
            fireEvent.change(screen.getByLabelText("Provider User ID"), { target: { value: "provider-user" } });
            fireEvent.click(screen.getByRole("button", { name: "Impersonate by Provider ID" }));

            await waitFor(() => expect(tab.location.href).not.toBe(""));
            expect(new URL(tab.location.href).origin).toBe(appUrl || window.location.origin);
        },
    );

    it("opens run details only after redemption succeeds", async () => {
        await impersonateAsSuperadmin({ getAccessToken: mocks.getAccessToken, userId: 17, redirectPath: "/workflow/42/run/7" });
        expect(tab.location.href).toBe("https://app.dograh.com/workflow/42/run/7");
        expect(mocks.impersonate.mock.calls[0][0].body.user_id).toBe(17);
    });

    it("closes the blank tab without navigating when redemption fails", async () => {
        mocks.fetch.mockResolvedValueOnce(Response.json({ challenge: "a".repeat(64) }))
            .mockResolvedValueOnce(new Response(null, { status: 403 }));
        await expect(impersonateAsSuperadmin({
            getAccessToken: mocks.getAccessToken, userId: 17, redirectPath: "/workflow/42/run/7",
        })).rejects.toThrow("Unable to switch sessions");
        expect(mocks.fetch).toHaveBeenCalledTimes(2);
        expect(tab.location.href).toBe("");
        expect(tab.close).toHaveBeenCalledOnce();
    });

    it("blocks another switch on the same host until redemption finishes, while allowing other hosts", async () => {
        const pending = Promise.withResolvers<Response>();
        mocks.fetch.mockResolvedValueOnce(Response.json({ challenge: "a".repeat(64) }))
            .mockReturnValueOnce(pending.promise);
        const params = { getAccessToken: mocks.getAccessToken, userId: 17 };
        const first = impersonateAsSuperadmin(params);
        await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(2));
        expect(tab.location.href).toBe("");

        const second = makeTab();
        vi.mocked(window.open).mockReturnValueOnce(second as unknown as Window);
        await expect(impersonateAsSuperadmin({ ...params, userId: 18 })).rejects.toThrow("in progress");
        expect(second.close).toHaveBeenCalledOnce();
        expect(mocks.fetch).toHaveBeenCalledTimes(2);
        expect(mocks.impersonate).toHaveBeenCalledOnce();

        const regional = makeTab();
        vi.mocked(window.open).mockReturnValueOnce(regional as unknown as Window);
        await impersonateAsSuperadmin({ ...params, appUrl: "https://eu.dograh.com" });
        expect(regional.location.href).toBe("https://eu.dograh.com/workflow");

        pending.resolve(new Response(null, { status: 204 }));
        await first;
        expect(tab.location.href).toBe("https://app.dograh.com/workflow");
        expect(tab.close).not.toHaveBeenCalled();
    });

    it("does not start an uncoordinated session switch when locks are unavailable", async () => {
        vi.stubGlobal("navigator", {});
        await expect(impersonateAsSuperadmin({ getAccessToken: mocks.getAccessToken, userId: 17 }))
            .rejects.toThrow("Web Locks");
        expect(window.open).not.toHaveBeenCalled();
        expect(mocks.fetch).not.toHaveBeenCalled();
    });

    it("closes the empty tab on rejected authorization without redeeming", async () => {
        mocks.impersonate.mockResolvedValueOnce({ error: { detail: "Restricted" } });
        await expect(impersonateAsSuperadmin({ getAccessToken: mocks.getAccessToken, userId: 17 })).rejects.toThrow("Restricted");
        expect(mocks.fetch).toHaveBeenCalledTimes(1);
        expect(tab.close).toHaveBeenCalledOnce();
        expect(tab.location.href).toBe("");
    });

    it.each([
        { redirectPath: "//evil.test/" },
        { redirectPath: "blob:https://app.dograh.com/some-id" },
        { appUrl: "http://app.dograh.com" },
    ])("rejects unsafe destinations before starting the exchange (%o)", async (params) => {
        await expect(impersonateAsSuperadmin({
            getAccessToken: mocks.getAccessToken, userId: 17, ...params,
        })).rejects.toThrow("Invalid impersonation destination");
        expect(window.open).not.toHaveBeenCalled();
        expect(mocks.fetch).not.toHaveBeenCalled();
    });
});
