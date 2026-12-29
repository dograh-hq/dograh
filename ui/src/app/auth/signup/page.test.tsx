import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import SignupPage from "./page";

const mocks = vi.hoisted(() => ({ signup: vi.fn() }));

vi.mock("@/client/sdk.gen", () => ({ signupApiV1AuthSignupPost: mocks.signup }));
vi.mock("@/components/auth/AuthEnterpriseCTA", () => ({ AuthEnterpriseCTA: () => null }));
vi.mock("@/components/auth/AuthShell", () => ({ AuthShell: ({ children }: { children: React.ReactNode }) => children }));

function submit(confirm = "long-enough") {
    fireEvent.change(screen.getByLabelText("Email"), { target: { value: "taken@example.com" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "long-enough" } });
    fireEvent.change(screen.getByLabelText("Confirm password"), { target: { value: confirm } });
    fireEvent.click(screen.getByRole("button", { name: "Create account" }));
}

describe("Sign up", () => {
    beforeEach(() => vi.resetAllMocks());

    it("says next to the email field that the account exists, until the email changes", async () => {
        mocks.signup.mockResolvedValue({ error: { detail: "Email already registered" }, response: { status: 409 } });
        render(<SignupPage />);
        submit();
        expect(screen.getByLabelText("Email").hasAttribute("readonly")).toBe(true);
        expect((await screen.findByRole("alert")).textContent).toContain("An account with this email already exists.");
        expect(screen.getByRole("link", { name: "Sign in instead" }).getAttribute("href")).toBe("/auth/login");
        expect(screen.getByLabelText("Email").getAttribute("aria-invalid")).toBe("true");
        fireEvent.change(screen.getByLabelText("Email"), { target: { value: "new@example.com" } });
        expect(screen.queryByRole("alert")).toBeNull();
    });

    it("shows other failures in the form", async () => {
        mocks.signup.mockResolvedValue({ error: { detail: "Signup is disabled" }, response: { status: 403 } });
        render(<SignupPage />);
        submit("different-one");
        expect((await screen.findByRole("alert")).textContent).toBe("Passwords do not match");
        expect(mocks.signup).not.toHaveBeenCalled();
        submit();
        expect(await screen.findByText("Signup is disabled")).toBeTruthy();
    });
});
