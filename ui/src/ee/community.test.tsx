import { render, screen } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { LiveCalls } from "./community";

const mocks = vi.hoisted(() => ({ access: null as { deployment_mode: string } | null }));
vi.mock("@/context/AccessContext", () => ({ useAccess: () => ({ access: mocks.access }) }));

const message = "Live call monitoring is available on Dograh Cloud or the Enterprise plan.";

beforeEach(() => { mocks.access = null; });

it.each([["loading or unavailable", null], ["self-hosted", { deployment_mode: "oss" }]])(
    "says where to get Live Calls when access is %s", (_name, access) => {
        mocks.access = access;
        render(<LiveCalls />);
        expect(screen.getByText(message)).toBeTruthy();
        expect(screen.getByRole("link", { name: "Use Dograh Cloud" }).getAttribute("href")).toBe("https://app.dograh.com");
        expect(screen.getByRole("link", { name: "upgrade this install to Enterprise" })).toBeTruthy();
    });

it("says Live Calls is unavailable, without an upgrade message, on a hosted deployment", () => {
    mocks.access = { deployment_mode: "saas" };
    render(<LiveCalls />);
    expect(screen.getByText(/unavailable on this deployment/)).toBeTruthy();
    expect(screen.queryByText(message)).toBeNull();
});
