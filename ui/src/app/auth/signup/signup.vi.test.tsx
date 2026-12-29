import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

vi.mock("@/client/sdk.gen", () => ({ signupApiV1AuthSignupPost: vi.fn() }));
vi.mock("@/components/auth/AuthEnterpriseCTA", () => ({ AuthEnterpriseCTA: () => null }));

afterEach(() => {
    vi.unstubAllEnvs();
    vi.resetModules();
});

it("renders the Vietnamese signup form and validates matching passwords", async () => {
    vi.stubEnv("NEXT_PUBLIC_UI_LANGUAGE", "vi");
    const { default: SignupPage } = await import("./page");
    render(<SignupPage />);
    fireEvent.change(screen.getByLabelText("Email"), { target: { value: "test@example.org" } });
    fireEvent.change(screen.getByLabelText("Mật khẩu"), { target: { value: "example-123" } });
    fireEvent.change(screen.getByLabelText("Xác nhận mật khẩu"), { target: { value: "example-456" } });
    fireEvent.click(screen.getByRole("button", { name: "Tạo tài khoản" }));
    expect(screen.getByRole("alert").textContent).toBe("Mật khẩu không khớp");
    expect(screen.getByRole("link", { name: "Đăng nhập" }).getAttribute("href")).toBe("/auth/login");
});
