import { generateTOTP } from "@oslojs/otp";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { type ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { useAuth } from "@/lib/auth";
import { LocalProviderWrapper } from "@/lib/auth/providers/LocalProviderWrapper";
import { StackProviderWrapper } from "@/lib/auth/providers/StackProviderWrapper";

import AccountSettingsPage from "./page";

const { localChange, stack, project, sendVerification, qrCode } = vi.hoisted(() => ({
    localChange: vi.fn(),
    qrCode: vi.fn<(uri: string) => Promise<string>>(),
    project: {
        displayName: "Dograh",
        config: { credentialEnabled: true, passkeyEnabled: true, magicLinkEnabled: false, oauthProviders: [{ id: "google" }] },
    },
    stack: {
        hasPassword: true,
        primaryEmailVerified: true,
        usedForAuth: true,
        otpAuthEnabled: false,
        passkeyAuthEnabled: false,
        isMultiFactorRequired: false,
        listOAuthProviders: vi.fn(),
        registerPasskey: vi.fn(),
        update: vi.fn(),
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
vi.mock("qrcode", () => ({ default: { toDataURL: qrCode } }));
vi.mock("@stackframe/stack", () => ({
    StackProvider: ({ children }: { children: ReactNode }) => children,
    StackTheme: ({ children }: { children: ReactNode }) => children,
    useStackApp: () => ({ useProject: () => project }),
    StackClientApp: class {
        useUser() {
            const channels = [{
                type: "email", isPrimary: true, usedForAuth: stack.usedForAuth, isVerified: stack.primaryEmailVerified,
                value: email, sendVerificationEmail: sendVerification,
            }];
            return {
                ...stack, id: "stack-1", displayName: "Ada", primaryEmail: email,
                useContactChannels: () => channels,
                listContactChannels: async () => channels,
            };
        }
    },
}));

function stackPage() {
    return (
        <StackProviderWrapper projectId="project" publishableClientKey="key">
            <AccountSettingsPage />
        </StackProviderWrapper>
    );
}

function renderStack() {
    return render(stackPage());
}

function click(name: string) {
    fireEvent.click(screen.getByRole("button", { name }));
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
    project.config.credentialEnabled = true;
    project.config.passkeyEnabled = true;
    project.config.magicLinkEnabled = false;
    stack.primaryEmailVerified = true;
    stack.usedForAuth = true;
    stack.otpAuthEnabled = false;
    stack.passkeyAuthEnabled = false;
    stack.isMultiFactorRequired = false;
    stack.listOAuthProviders.mockResolvedValue([]);
    qrCode.mockResolvedValue("data:image/png;base64,dGVzdA==");
    localFetch.mockResolvedValueOnce({
        ok: true,
        json: async () => ({ token: "old", user: localUser }),
    });
    vi.stubGlobal("fetch", localFetch);
});

afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
});

it.each(["local", "stack"])("shows the same profile and validates passwords with %s auth", async provider => {
    if (provider === "stack") renderStack();
    else render(<LocalProviderWrapper><AccountSettingsPage /></LocalProviderWrapper>);

    expect(await screen.findByText(email)).toBeTruthy();
    expect(screen.getByText("Ada")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Manage workspaces" }).getAttribute("href")).toBe("/workspace");
    expect(screen.getByRole("button", { name: "Sign out" })).toBeTruthy();
    if (provider === "local") {
        expect(screen.queryByText("Passkey")).toBeNull();
        expect(screen.queryByText("Two-factor authentication")).toBeNull();
    }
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
    project.config.credentialEnabled = false;
    renderStack();
    expect(screen.getByText(/Password sign-in is unavailable/)).toBeTruthy();
    expect(screen.queryByLabelText("New password")).toBeNull();
    expect(screen.getByText("Add passkey")).toBeTruthy();
    expect(screen.getByText("Set up two-factor authentication")).toBeTruthy();
});

it("only offers passkey registration for enabled projects and verified sign-in emails", () => {
    project.config.passkeyEnabled = false;
    const view = renderStack();
    expect(screen.queryByText("Passkey")).toBeNull();
    expect(screen.getByText("Set up two-factor authentication")).toBeTruthy();

    project.config.passkeyEnabled = true;
    stack.primaryEmailVerified = false;
    view.rerender(stackPage());
    expect(screen.getByText(/Verify a sign-in email/)).toBeTruthy();
    expect(screen.queryByText("Add passkey")).toBeNull();
    stack.primaryEmailVerified = true;
    stack.usedForAuth = false;
    view.rerender(stackPage());
    expect(screen.getByText(/email address enabled for sign-in/)).toBeTruthy();
    expect(screen.queryByText("Add passkey")).toBeNull();
});

it("handles unsupported browsers and keeps registration disabled until Stack finishes a retry", async () => {
    vi.stubGlobal("isSecureContext", false);
    renderStack();
    click("Add passkey");
    expect(screen.getByRole("alert").textContent).toMatch(/HTTPS/);
    expect(stack.registerPasskey).not.toHaveBeenCalled();

    vi.stubGlobal("isSecureContext", true);
    vi.stubGlobal("PublicKeyCredential", class {});
    vi.stubGlobal("navigator", { credentials: { create: vi.fn() } });
    const registration = Promise.withResolvers<{ status: "ok" }>();
    stack.registerPasskey
        .mockResolvedValueOnce({ status: "error", error: { humanReadableMessage: "Registration cancelled" } })
        .mockRejectedValueOnce(new Error("Offline"))
        .mockReturnValueOnce(registration.promise);
    click("Add passkey");
    expect(await screen.findByText("Registration cancelled")).toBeTruthy();
    click("Add passkey");
    expect(await screen.findByText(/Could not add a passkey/)).toBeTruthy();
    click("Add passkey");
    expect(screen.getByRole("button", { name: "Waiting for your device…" }).hasAttribute("disabled")).toBe(true);
    expect(screen.queryByRole("alert")).toBeNull();
    registration.resolve({ status: "ok" });
    await waitFor(() => expect(screen.queryByText("Waiting for your device…")).toBeNull());
    expect(stack.registerPasskey).toHaveBeenCalledTimes(3);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(stack.update).not.toHaveBeenCalled();
});

it("allows removal with an existing password and a sign-in email even before verification", () => {
    stack.passkeyAuthEnabled = true;
    stack.primaryEmailVerified = false;
    renderStack();
    expect(screen.getByText(/A passkey is registered/)).toBeTruthy();
    expect(screen.queryByText("Add passkey")).toBeNull();
    expect(screen.getByText("Remove passkey")).toBeTruthy();
    expect(stack.listOAuthProviders).not.toHaveBeenCalled();
    expect(stack.update).not.toHaveBeenCalled();
});

it("does not count a password without a sign-in email as a fallback", async () => {
    stack.passkeyAuthEnabled = true;
    stack.usedForAuth = false;
    renderStack();
    expect(await screen.findByText(/Set up another sign-in method/)).toBeTruthy();
    expect(screen.queryByText("Remove passkey")).toBeNull();
});

it("only counts email codes as a fallback with a verified sign-in email", async () => {
    stack.passkeyAuthEnabled = true;
    stack.primaryEmailVerified = false;
    stack.hasPassword = false;
    stack.otpAuthEnabled = true;
    project.config.magicLinkEnabled = true;
    const view = renderStack();
    expect(await screen.findByText(/Set up another sign-in method/)).toBeTruthy();
    stack.primaryEmailVerified = true;
    view.rerender(stackPage());
    expect(screen.getByText("Remove passkey")).toBeTruthy();
});

it("keeps other settings available when Stack cannot confirm a backup sign-in method", async () => {
    stack.passkeyAuthEnabled = true;
    stack.hasPassword = false;
    stack.listOAuthProviders.mockRejectedValueOnce(new Error("Offline"));
    renderStack();
    expect((await screen.findByRole("alert")).textContent).toMatch(/Could not check other sign-in methods/);
    expect(screen.queryByText("Remove passkey")).toBeNull();
    expect(screen.getByText("Set password")).toBeTruthy();
    expect(screen.getByText("Set up two-factor authentication")).toBeTruthy();
});

it("keeps the only working sign-in method and confirms removal when another provider can sign in", async () => {
    stack.passkeyAuthEnabled = true;
    project.config.credentialEnabled = false;
    stack.listOAuthProviders.mockResolvedValue([{ id: "google", allowSignIn: false }, { id: "github", allowSignIn: true }]);
    const view = renderStack();
    expect(await screen.findByText(/Set up another sign-in method/)).toBeTruthy();
    expect(screen.queryByText("Remove passkey")).toBeNull();
    stack.listOAuthProviders.mockResolvedValue([{ id: "google", allowSignIn: true }]);
    view.rerender(stackPage());
    await screen.findByText("Remove passkey");
    click("Remove passkey");
    click("Cancel");
    expect(stack.update).not.toHaveBeenCalled();
    click("Remove passkey");
    click("Confirm");
    await screen.findByText("Remove passkey");
    expect(stack.update).toHaveBeenCalledWith({ passkeyAuthEnabled: false });
});

it("discards cancelled authenticator setup without saving a secret", async () => {
    renderStack();
    click("Set up two-factor authentication");
    await screen.findByAltText("Authenticator setup QR code");
    click("Cancel");
    expect(screen.queryByLabelText("Six-digit code")).toBeNull();
    expect(screen.queryByAltText("Authenticator setup QR code")).toBeNull();
    expect(stack.update).not.toHaveBeenCalled();
});

it("verifies the authenticator code before saving the same secret to Stack and allows retries", async () => {
    vi.spyOn(Date, "now").mockReturnValue(1700000000000);
    const secret = new Uint8Array(20).fill(7);
    renderStack();
    vi.spyOn(crypto, "getRandomValues").mockReturnValueOnce(secret);
    click("Set up two-factor authentication");
    const input = await screen.findByLabelText("Six-digit code");
    const uri = new URL(qrCode.mock.calls[0][0]);
    expect(uri.protocol).toBe("otpauth:");
    expect(decodeURIComponent(uri.pathname)).toBe("/Dograh:" + email);
    expect(screen.getByText(uri.searchParams.get("secret")!)).toBeTruthy();
    const code = generateTOTP(secret, 30, 6);
    fireEvent.change(input, { target: { value: code === "000000" ? "111111" : "000000" } });
    click("Verify and enable");
    expect(screen.getByRole("alert").textContent).toMatch(/Incorrect code/);
    expect(stack.update).not.toHaveBeenCalled();

    stack.update.mockRejectedValueOnce(new Error("Offline")).mockResolvedValueOnce(undefined);
    fireEvent.change(input, { target: { value: code } });
    click("Verify and enable");
    expect(await screen.findByText(/Could not enable/)).toBeTruthy();
    click("Verify and enable");
    await waitFor(() => expect(screen.queryByLabelText("Six-digit code")).toBeNull());
    expect(stack.update).toHaveBeenLastCalledWith({ totpMultiFactorSecret: secret });
    expect(screen.queryByAltText("Authenticator setup QR code")).toBeNull();
});

it("asks for confirmation before turning off two-factor authentication", async () => {
    stack.isMultiFactorRequired = true;
    renderStack();
    expect(screen.getByText("Two-factor authentication is on.")).toBeTruthy();
    click("Turn off two-factor authentication");
    expect(stack.update).not.toHaveBeenCalled();
    click("Confirm");
    await screen.findByText("Turn off two-factor authentication");
    expect(stack.update).toHaveBeenCalledWith({ totpMultiFactorSecret: null });
});
