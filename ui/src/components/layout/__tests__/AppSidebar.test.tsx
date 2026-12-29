import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { AppSidebar } from "@/components/layout/AppSidebar";
import { SidebarProvider } from "@/components/ui/sidebar";

const mocks = vi.hoisted(() => ({
    config: { deploymentMode: "oss", edition: "community" },
    features: new Set<string>(),
    allowed: true,
}));

vi.mock("next/navigation", () => ({ usePathname: () => "/overview" }));
vi.mock("@/hooks/use-mobile", () => ({ useIsMobile: () => false }));
vi.mock("@/hooks/useLatestReleaseVersion", () => ({ useLatestReleaseVersion: () => ({}) }));
vi.mock("@/components/layout/SidebarTeamSwitcher", () => ({ SidebarTeamSwitcher: () => null }));
vi.mock("@/components/layout/WorkspaceSwitcher", () => ({ WorkspaceSwitcher: () => null }));
vi.mock("@/context/AppConfigContext", () => ({ useAppConfig: () => ({ config: mocks.config }) }));
vi.mock("@/context/LeadFormsContext", () => ({ useLeadForms: () => ({}) }));
vi.mock("@/lib/auth", () => ({ useAuth: () => ({ user: { id: "member" }, isAuthenticated: true }) }));
vi.mock("@/context/AccessContext", () => ({
    useAccess: () => ({ access: null, can: () => mocks.allowed, hasFeature: (name: string) => mocks.features.has(name) }),
}));

const liveCalls = () => {
    render(<SidebarProvider><AppSidebar /></SidebarProvider>);
    return screen.queryByRole("link", { name: /^Live Calls/ });
};

describe("Live Calls in the sidebar", () => {
    beforeEach(() => {
        mocks.config = { deploymentMode: "oss", edition: "community" };
        mocks.features = new Set();
        mocks.allowed = true;
    });

    it("is listed with the plans that include it in Community", () => {
        const link = liveCalls();
        expect(link?.getAttribute("href")).toBe("/live-calls");
        expect(link?.textContent).toContain("Cloud / Enterprise");
    });

    it("has no plan label when the feature is on", () => {
        mocks.config.edition = "enterprise";
        mocks.features.add("live_calls");
        expect(liveCalls()?.textContent).toBe("Live Calls");
    });

    it.each([
        ["Cloud", { deploymentMode: "saas", edition: "community" }],
        ["Enterprise installs", { deploymentMode: "oss", edition: "enterprise" }],
    ])("stays hidden on %s without the feature", (_name, config) => {
        mocks.config = config;
        expect(liveCalls()).toBeNull();
    });

    it("stays hidden from roles that cannot monitor calls", () => {
        mocks.allowed = false;
        expect(liveCalls()).toBeNull();
    });
});
