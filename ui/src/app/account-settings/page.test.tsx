import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import AccountSettingsPage from "./page";

const auth = vi.hoisted(() => ({ user: null as unknown, logout: vi.fn(), redirectToLogin: vi.fn() }));
vi.mock("@/lib/auth", () => ({ useAuth: () => ({ ...auth, loading: false }) }));

describe("Account settings", () => {
  it.each([
    { name: "Ada", email: "ada@example.com" },
    { displayName: "Ada", primaryEmail: "ada@example.com", primaryEmailVerified: true },
  ])("shows the same profile and actions for either provider", user => {
    auth.user = user;
    render(<AccountSettingsPage />);
    expect(screen.getByText("Ada")).toBeTruthy();
    expect(screen.getByText("ada@example.com")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Manage workspaces" }).getAttribute("href")).toBe("/workspace");
    expect(screen.queryByRole("button", { name: /verification/ })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    expect(auth.logout).toHaveBeenCalled();
  });

  it("sends verification through the primary Stack contact channel", async () => {
    const sendVerificationEmail = vi.fn();
    auth.user = {
      primaryEmail: "ada@example.com", primaryEmailVerified: false,
      listContactChannels: async () => [{ type: "email", isPrimary: true, sendVerificationEmail }],
    };
    render(<AccountSettingsPage />);
    fireEvent.click(screen.getByRole("button", { name: "Send verification email" }));
    expect(await screen.findByRole("status")).toBeTruthy();
    expect(sendVerificationEmail).toHaveBeenCalledOnce();
  });
});
