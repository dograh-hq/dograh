import { fireEvent, render, screen } from "@testing-library/react";
import { type ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { useAuth } from "@/lib/auth";
import { LocalProviderWrapper } from "@/lib/auth/providers/LocalProviderWrapper";
import { StackProviderWrapper } from "@/lib/auth/providers/StackProviderWrapper";

import AccountSettingsPage from "./page";

const { localChange, stack, sendVerification } = vi.hoisted(() => ({
    localChange: vi.fn(),
    stack: {
        credentialEnabled: true,
        hasPassword: true,
        primaryEmailVerified: true,
        updatePassword: vi.fn(),
        setPassword: vi.fn(),
    },
    sendVerification: vi.fn(),
}));

const email = "ada@example.com";
const localUser = { id: 1, email, name: "Ada" };
const localFetch = vi.fn();

vi.mock("@/client/sdk.gen", () => ({ changePasswordApiV1AuthChangePasswordPost: localChange }));
vi.mock("@/lib/logger", () => ({ default: { info: vi.fn() } }));
vi.mock("@stackframe/stack", () => ({
    StackProvider: ({ children }: { children: ReactNode }) => children,
    StackTheme: ({ children }: { children: ReactNode }) => children,
    useStackApp: () => ({ useProject: () => ({ config: { credentialEnabled: stack.credentialEnabled } }) }),
    StackClientApp: class {
        useUser() {
            const channels = [{ type: "email", isPrimary: true, usedForAuth: true, value: email, sendVerificationEmail: sendVerification }];
            return {
                ...stack, id: "stack-1", displayName: "Ada", primaryEmail: email,
                useContactChannels: () => channels,
                listContactChannels: async () => channels,
            };
        }
    },
}));

function renderStack() {
    return render(
        <StackProviderWrapper projectId="project" publishableClientKey="key">
            <AccountSettingsPage />
        </StackProviderWrapper>
    );
}

function submit(password = "next password", confirmation = password) {
    const current = screen.queryByLabelText("Current password");
    if (current) fireEvent.change(current, { target: { value: "old password" } });
    fireEvent.change(screen.getByLabelText("New password"), { target: { value: password } });
    fireEvent.change(screen.getByLabelText("Confirm new password"), { target: { value: confirmation } });
    fireEvent.click(screen.getByRole("button", { name: current ? "Change password" : "Set password" }));
}

beforeEach(() => {
    vi.resetAllMocks();
    stack.hasPassword = true;
    stack.credentialEnabled = true;
    stack.primaryEmailVerified = true;
    localFetch.mockResolvedValueOnce({
        ok: true,
        json: async () => ({ token: "old", user: localUser }),
    });
    vi.stubGlobal("fetch", localFetch);
});

afterEach(() => vi.unstubAllGlobals());

it.each(["local", "stack"])("shows the same profile and validates passwords with %s auth", async provider => {
    if (provider === "stack") renderStack();
    else render(<LocalProviderWrapper><AccountSettingsPage /></LocalProviderWrapper>);

    expect(await screen.findByText(email)).toBeTruthy();
    expect(screen.getByText("Ada")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Manage workspaces" }).getAttribute("href")).toBe("/workspace");
    expect(screen.getByRole("button", { name: "Sign out" })).toBeTruthy();
    submit("short");
    expect(screen.getByRole("alert").textContent).toMatch(/8 characters/);
    submit("new password", "other password");
    expect(screen.getByRole("alert").textContent).toMatch(/do not match/);
    submit("old password");
    expect(screen.getByRole("alert").textContent).toMatch(/different/);
    expect(localChange).not.toHaveBeenCalled();
    expect(stack.updatePassword).not.toHaveBeenCalled();
});

it("replaces the local session cookie and in-memory token only on success", async () => {
    let readToken: () => Promise<string>;
    function Account() {
        readToken = useAuth().getAccessToken;
        return <AccountSettingsPage />;
    }
    render(<LocalProviderWrapper><Account /></LocalProviderWrapper>);
    await screen.findByText(email);
    localChange.mockResolvedValueOnce({ error: { detail: [{ msg: "Invalid password" }] } });
    submit();
    expect((await screen.findByRole("alert")).textContent).toBe("Invalid password");
    expect(localFetch).toHaveBeenCalledTimes(1);
    expect(await readToken!()).toBe("old");

    localChange.mockResolvedValueOnce({ data: { token: "fresh", user: localUser } });
    localFetch.mockResolvedValueOnce({ ok: true });
    submit();
    expect(await screen.findByText("Password updated.")).toBeTruthy();
    expect(localChange).toHaveBeenCalledWith({ body: { current_password: "old password", new_password: "next password" } });
    expect(localFetch).toHaveBeenLastCalledWith("/api/auth/session", expect.objectContaining({
        method: "POST", body: JSON.stringify({ token: "fresh", user: localUser }),
    }));
    expect(await readToken!()).toBe("fresh");
    expect(screen.queryAllByDisplayValue(/password/)).toHaveLength(0);
});

it("explains when the password changed but the session could not be saved", async () => {
    render(<LocalProviderWrapper><AccountSettingsPage /></LocalProviderWrapper>);
    await screen.findByText(email);
    localChange.mockResolvedValueOnce({ data: { token: "fresh" } });
    localFetch.mockRejectedValueOnce(new Error("Offline"));
    submit();
    expect(await screen.findByRole("button", { name: "Sign in again" })).toBeTruthy();
    expect(screen.queryByLabelText("Current password")).toBeNull();
});

it("handles Stack's returned errors and sends passwords only to Stack", async () => {
    renderStack();
    stack.updatePassword.mockResolvedValueOnce({ errorCode: "PASSWORD_CONFIRMATION_MISMATCH" });
    submit();
    expect((await screen.findByRole("alert")).textContent).toMatch(/current password is incorrect/);
    stack.updatePassword.mockResolvedValueOnce({ humanReadableMessage: "Password too long" });
    submit();
    expect(await screen.findByText("Password too long")).toBeTruthy();
    submit();
    expect(await screen.findByText("Password updated.")).toBeTruthy();
    expect(stack.updatePassword).toHaveBeenCalledWith({ oldPassword: "old password", newPassword: "next password" });
    expect(stack.setPassword).not.toHaveBeenCalled();
    expect(localChange).not.toHaveBeenCalled();
});

it("lets a Stack user with no password set one and verify their primary email", async () => {
    stack.primaryEmailVerified = false;
    stack.hasPassword = false;
    renderStack();
    fireEvent.click(screen.getByRole("button", { name: "Send verification email" }));
    expect(await screen.findByText(/verification link/)).toBeTruthy();
    expect(sendVerification).toHaveBeenCalledOnce();
    expect(screen.queryByLabelText("Current password")).toBeNull();
    submit();
    expect(await screen.findByText("Password updated.")).toBeTruthy();
    expect(stack.setPassword).toHaveBeenCalledWith({ password: "next password" });
    expect(stack.updatePassword).not.toHaveBeenCalled();
});

it("does not offer password changes when Stack disables password sign-in", () => {
    stack.credentialEnabled = false;
    renderStack();
    expect(screen.getByText(/Password sign-in is unavailable/)).toBeTruthy();
    expect(screen.queryByLabelText("New password")).toBeNull();
});
