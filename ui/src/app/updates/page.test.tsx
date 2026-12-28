import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { AppSidebar } from "@/components/layout/AppSidebar";
import { SidebarProvider, SidebarTrigger } from "@/components/ui/sidebar";
import { UpdatesNotice, useUpdateStatus } from "@/components/updates/UpdatesNotice";
import { OnboardingProvider } from "@/context/OnboardingContext";

import UpdatesPage from "./page";

const mocks = vi.hoisted(() => ({
    appConfig: vi.fn(),
    onboarding: vi.fn(),
    list: vi.fn(),
    acknowledge: vi.fn(),
    status: vi.fn(),
    preview: vi.fn(),
    publish: vi.fn(),
    loading: false,
    userId: "member",
    mobile: false,
    pathname: "/workflow",
}));

vi.mock("@/hooks/use-mobile", () => ({ useIsMobile: () => mocks.mobile }));
vi.mock("@/components/layout/SidebarTeamSwitcher", () => ({ SidebarTeamSwitcher: () => null }));
vi.mock("@/components/layout/WorkspaceSwitcher", () => ({ WorkspaceSwitcher: () => null }));
vi.mock("@/context/AppConfigContext", () => ({ useAppConfig: mocks.appConfig }));
vi.mock("@/context/LeadFormsContext", () => ({ useLeadForms: () => ({}) }));
vi.mock("@/lib/auth", () => ({ useAuth: () => ({ user: { id: mocks.userId }, isAuthenticated: true, loading: mocks.loading }) }));
vi.mock("next/navigation", () => ({ usePathname: () => mocks.pathname }));
vi.mock("@/client/sdk.gen", () => ({
    getUserOnboardingStateApiV1UserOnboardingStateGet: mocks.onboarding,
    listProductUpdatesApiV1UpdatesGet: mocks.list,
    acknowledgeProductUpdatesApiV1UpdatesAcknowledgePost: mocks.acknowledge,
    productUpdateStatusApiV1UpdatesStatusGet: mocks.status,
    previewProductUpdateApiV1UpdatesPreviewPost: mocks.preview,
    publishProductUpdateApiV1UpdatesPost: mocks.publish,
}));

const item = {
    id: 27, is_new: true, title: "Use live data", body: "Connect your API.", category: "Feature",
    youtube_id: "gJCBmsHW8_A", published_at: "2026-12-15T12:00:00Z",
};
const feed = { items: [item], has_more: false, can_publish: false, new_count: 1, latest_unread_id: item.id };

function Navigation({ expanded = true }: { expanded?: boolean }) {
    return <OnboardingProvider><NavigationContent expanded={expanded} /></OnboardingProvider>;
}

function NavigationContent({ expanded }: { expanded: boolean }) {
    const updates = useUpdateStatus(true);
    return <SidebarProvider defaultOpen={expanded}>
        <SidebarTrigger aria-label="Open menu" />
        <AppSidebar updateStatus={updates} />
        <UpdatesNotice status={updates} />
    </SidebarProvider>;
}

describe("Product updates", () => {
    beforeEach(() => {
        vi.resetAllMocks();
        mocks.appConfig.mockReturnValue({ config: null });
        mocks.loading = false;
        mocks.userId = "member";
        mocks.mobile = false;
        mocks.pathname = "/workflow";
        mocks.onboarding.mockResolvedValue({ data: {} });
        mocks.list.mockResolvedValue({ data: feed });
        mocks.status.mockResolvedValue({ data: { new_count: 2, latest_id: 27, latest_title: item.title, notice_count: 2 } });
        mocks.acknowledge.mockImplementation(async ({ body }) => ({
            data: {
                updates_dismissed_through: body.action === "dismiss" ? body.through_id : 0,
                updates_seen_through: body.action === "seen" ? body.through_id : 0,
            },
        }));
    });

    it("waits for auth and dismisses only the notice, preserving the sidebar badge", async () => {
        mocks.loading = true;
        const { rerender } = render(<Navigation />);
        expect(mocks.status).not.toHaveBeenCalled();
        mocks.loading = false;
        rerender(<Navigation />);
        fireEvent.click(await screen.findByRole("button", { name: "Dismiss updates notice" }));
        await waitFor(() => expect(screen.queryByRole("complementary")).toBeNull());
        expect(mocks.acknowledge).toHaveBeenCalledTimes(1);
        expect(mocks.acknowledge).toHaveBeenCalledWith({ body: { action: "dismiss", through_id: 27 }, signal: expect.any(AbortSignal) });
        const link = screen.getByRole("link", { name: "What’s new, 2 new updates" });
        expect(link.getAttribute("href")).toBe("/updates");
        expect(link.textContent).toContain("2");
        const links = screen.getAllByRole("link").filter(item => item.dataset.sidebar === "menu-button").map(item => item.getAttribute("href"));
        expect(links.slice(0, 3)).toEqual(["/overview", "/updates", "/workflow"]);
    });

    it("shows only launches since the last dismissal, then clears all prior updates on Mark as seen", async () => {
        mocks.onboarding.mockResolvedValue({ data: { updates_dismissed_through: 26 } });
        mocks.status.mockResolvedValue({ data: { latest_id: 27, new_count: 2, notice_count: 1, latest_title: item.title } });
        render(<Navigation />);
        await screen.findByText("1 new update");
        expect(screen.getByRole("link", { name: "What’s new, 2 new updates" })).toBeTruthy();
        fireEvent.click(screen.getByRole("button", { name: "Mark as seen" }));
        await waitFor(() => expect(screen.queryByRole("complementary")).toBeNull());
        expect(mocks.acknowledge).toHaveBeenLastCalledWith({ body: { action: "seen", through_id: 27 }, signal: expect.any(AbortSignal) });
        expect(screen.getByRole("link", { name: "What’s new" })).toBeTruthy();
        fireEvent(document, new Event("visibilitychange"));
        await waitFor(() => expect(mocks.status).toHaveBeenCalledTimes(2));
        expect(screen.queryByRole("complementary")).toBeNull();
        expect(screen.getByRole("link", { name: "What’s new" })).toBeTruthy();
    });

    it("shows an ignored popup again on the next login without writing a dismissal", async () => {
        mocks.pathname = "/workflow/create";
        const firstVisit = render(<Navigation />);
        const popup = await screen.findByRole("complementary", { name: "New product updates" });
        expect(popup.classList.contains("fixed")).toBe(true);
        expect(screen.getByRole("link", { name: "See what’s new" }).getAttribute("href")).toBe("/updates");
        expect(mocks.acknowledge).not.toHaveBeenCalled();
        firstVisit.unmount();

        mocks.pathname = "/after-sign-in";
        const { rerender } = render(<Navigation />);
        expect(screen.queryByRole("complementary")).toBeNull();
        expect(mocks.status).toHaveBeenCalledTimes(1);
        mocks.pathname = "/workflow/create";
        rerender(<Navigation />);
        await screen.findByText("2 new updates");
        expect(mocks.acknowledge).not.toHaveBeenCalled();
    });

    it("keeps one popup across routes and only reopens a dismissed one for a newer release", async () => {
        const { rerender } = render(<Navigation />);
        const popup = await screen.findByRole("complementary");
        mocks.pathname = "/reports";
        rerender(<Navigation />);
        expect(screen.getByRole("complementary")).toBe(popup);
        fireEvent.click(screen.getByRole("button", { name: "Dismiss updates notice" }));
        await waitFor(() => expect(screen.queryByRole("complementary")).toBeNull());
        mocks.pathname = "/workflow";
        rerender(<Navigation />);
        fireEvent(window, new Event("focus"));
        await waitFor(() => expect(mocks.status).toHaveBeenCalledTimes(2));
        expect(screen.queryByRole("complementary")).toBeNull();
        mocks.status.mockResolvedValue({ data: { latest_id: 28, latest_title: "Another launch", notice_count: 1, new_count: 3 } });
        fireEvent(document, new Event("visibilitychange"));
        await screen.findByText("Another launch");
        expect(screen.getByText("1 new update")).toBeTruthy();
        expect(screen.getByRole("link", { name: "What’s new, 3 new updates" })).toBeTruthy();
        expect(mocks.acknowledge).toHaveBeenCalledOnce();
    });

    it("rechecks other devices’ dismissals on return and keeps the unread badge", async () => {
        render(<Navigation />);
        await screen.findByText("2 new updates");
        fireEvent(window, new Event("blur"));
        expect(screen.queryByRole("complementary")).toBeNull();
        mocks.status.mockResolvedValue({ data: { latest_id: 27, new_count: 2, notice_count: 0 } });
        fireEvent(window, new Event("focus"));
        await waitFor(() => expect(mocks.status).toHaveBeenCalledTimes(2));
        expect(screen.queryByRole("complementary")).toBeNull();
        expect(screen.getByRole("link", { name: "What’s new, 2 new updates" })).toBeTruthy();
        expect(mocks.acknowledge).not.toHaveBeenCalled();
    });

    it("keeps the notice and unread badge when Mark as seen fails so the user can retry", async () => {
        render(<Navigation />);
        const mark = await screen.findByRole("button", { name: "Mark as seen" });
        mocks.acknowledge.mockResolvedValueOnce({ error: { detail: "Try again" } });
        fireEvent.click(mark);
        await waitFor(() => expect(mark.hasAttribute("disabled")).toBe(false));
        expect(screen.getByRole("link", { name: "What’s new, 2 new updates" })).toBeTruthy();
        fireEvent.click(mark);
        await waitFor(() => expect(screen.queryByRole("complementary")).toBeNull());
        expect(mocks.acknowledge).toHaveBeenCalledTimes(2);
    });

    it("cancels a pending acknowledgement when the account changes", async () => {
        let pending: AbortSignal | undefined;
        mocks.acknowledge.mockImplementationOnce(({ signal }) => {
            pending = signal;
            return new Promise(resolve => signal?.addEventListener("abort", () => resolve({ error: "aborted" })));
        });
        const { rerender } = render(<Navigation />);
        fireEvent.click(await screen.findByRole("button", { name: "Mark as seen" }));
        expect(pending?.aborted).toBe(false);
        mocks.userId = "another-member";
        rerender(<Navigation />);
        expect(pending?.aborted).toBe(true);
        await screen.findByText("2 new updates");
        fireEvent.click(screen.getByRole("button", { name: "Mark as seen" }));
        await waitFor(() => expect(screen.queryByRole("complementary")).toBeNull());
        expect(mocks.acknowledge.mock.calls[1][0].signal.aborted).toBe(false);
    });

    it("loads a separate onboarding history when the signed-in account changes", async () => {
        mocks.onboarding.mockResolvedValueOnce({ data: { updates_seen_through: 27, updates_dismissed_through: 27 } });
        const { rerender } = render(<Navigation />);
        await screen.findByRole("link", { name: "What’s new" });
        expect(mocks.acknowledge).not.toHaveBeenCalled();
        mocks.userId = "another-member";
        rerender(<Navigation />);
        await screen.findByText("2 new updates");
        expect(mocks.onboarding).toHaveBeenCalledTimes(2);
        expect(mocks.acknowledge).not.toHaveBeenCalled();
    });

    it("keeps the count accessible when the rail shows just the dot", async () => {
        render(<Navigation expanded={false} />);
        const link = await screen.findByRole("link", { name: "What’s new, 2 new updates" });
        expect(link.textContent).toBe("What’s new");
    });

    it("shows the count in the mobile menu and closes it on navigation", async () => {
        mocks.mobile = true;
        render(<Navigation expanded={false} />);
        fireEvent.click(screen.getByRole("button", { name: "Open menu" }));
        const link = await screen.findByRole("link", { name: "What’s new, 2 new updates" });
        expect(link.textContent).toContain("2");
        link.addEventListener("click", event => event.preventDefault());
        fireEvent.click(link);
        await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    });

    it.each(["/campaigns", "/reports", "/workflow/57", "/workspace"])("shows the popup on direct entry to %s", async pathname => {
        mocks.pathname = pathname;
        render(<Navigation />);
        expect(await screen.findByText("2 new updates")).toBeTruthy();
        expect(mocks.acknowledge).not.toHaveBeenCalled();
    });

    it("does not show a popup over the updates page itself", async () => {
        mocks.pathname = "/updates";
        render(<Navigation />);
        await waitFor(() => expect(mocks.onboarding).toHaveBeenCalledOnce());
        expect(mocks.status).not.toHaveBeenCalled();
        expect(screen.queryByRole("complementary")).toBeNull();
    });

    it("leaves a nudge available while the tab is hidden", async () => {
        const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
        try {
            render(<Navigation />);
            await waitFor(() => expect(mocks.onboarding).toHaveBeenCalledOnce());
            expect(mocks.acknowledge).not.toHaveBeenCalled();
            hidden.mockReturnValue(false);
            fireEvent(document, new Event("visibilitychange"));
            await screen.findByText("2 new updates");
            expect(mocks.acknowledge).not.toHaveBeenCalled();
        } finally {
            hidden.mockRestore();
        }
    });

    it("does not mark a failed or background visit seen and waits for the tab to become visible", async () => {
        mocks.list.mockResolvedValueOnce({ error: { detail: "Try later" } });
        const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
        try {
            render(<UpdatesPage />, { wrapper: OnboardingProvider });
            await screen.findByText("Try later");
            expect(mocks.acknowledge).not.toHaveBeenCalled();
            fireEvent.click(screen.getByRole("button", { name: "Try again" }));
            await screen.findByText(item.title);
            expect(mocks.acknowledge).not.toHaveBeenCalled();
            hidden.mockReturnValue(false);
            fireEvent(document, new Event("visibilitychange"));
            await waitFor(() => expect(mocks.acknowledge).toHaveBeenCalledWith({ body: { action: "seen", through_id: item.id }, signal: expect.any(AbortSignal) }));
        } finally {
            hidden.mockRestore();
        }
    });

    it("retries a failed read receipt when the feed becomes visible and stops on success", async () => {
        mocks.acknowledge.mockResolvedValueOnce({ error: { detail: "Try later" } });
        render(<UpdatesPage />, { wrapper: OnboardingProvider });
        await screen.findByText(item.title);
        await waitFor(() => expect(mocks.acknowledge).toHaveBeenCalledOnce());
        fireEvent(document, new Event("visibilitychange"));
        fireEvent(document, new Event("visibilitychange"));
        await waitFor(() => expect(mocks.acknowledge).toHaveBeenCalledTimes(2));
        fireEvent(document, new Event("visibilitychange"));
        expect(mocks.acknowledge).toHaveBeenCalledTimes(2);
    });

    it("clears the visit through an eligible post beyond the first page, even for editors", async () => {
        const firstPage = Array.from({ length: 10 }, (_, index) => ({
            ...item, id: 37 - index, title: `Post ${index}`, is_new: false,
            locked: index % 2 === 0, notify: index % 2 === 0,
        }));
        mocks.list.mockResolvedValueOnce({ data: {
            ...feed, can_publish: true, has_more: true, items: firstPage,
        } }).mockResolvedValueOnce({ data: {
            ...feed, can_publish: true, latest_unread_id: 38, items: [{ ...item, is_new: false }],
        } });
        render(<UpdatesPage />, { wrapper: OnboardingProvider });
        const loadOlder = await screen.findByText("Load older updates");
        await waitFor(() => expect(mocks.acknowledge).toHaveBeenCalledWith(
            expect.objectContaining({ body: { action: "seen", through_id: item.id } }),
        ));
        expect(screen.queryByText(item.title)).toBeNull();
        // A post published during pagination belongs to the next visit.
        fireEvent.click(loadOlder);
        await screen.findByText(item.title);
        expect(mocks.acknowledge).toHaveBeenCalledTimes(1);
    });

    it("leaves the cursor untouched when the entire feed is ineligible", async () => {
        mocks.list.mockResolvedValue({ data: {
            ...feed, items: [{ ...item, is_new: false, locked: true }], new_count: 0, latest_unread_id: null,
        } });
        render(<UpdatesPage />, { wrapper: OnboardingProvider });
        await screen.findByText(item.title);
        expect(mocks.acknowledge).not.toHaveBeenCalled();
    });

    it("keeps the original new boundary when loading older posts and loads one player only on demand", async () => {
        mocks.list.mockResolvedValueOnce({ data: { ...feed, has_more: true } }).mockResolvedValueOnce({
            data: { ...feed, items: [{ ...item, id: 26, is_new: false, title: "An older update" }], new_count: 0, latest_unread_id: null },
        });
        const { container } = render(<UpdatesPage />, { wrapper: OnboardingProvider });
        fireEvent.click(await screen.findByText("Load older updates"));
        await screen.findByText("An older update");
        expect(mocks.list).toHaveBeenLastCalledWith(expect.objectContaining({ query: { before_id: 27 } }));
        expect(mocks.acknowledge).toHaveBeenCalledTimes(1);
        expect(screen.getAllByText("New")).toHaveLength(1);
        expect(screen.queryByText("New update")).toBeNull();
        expect(container.querySelector("iframe")).toBeNull();
        fireEvent.click(screen.getByRole("button", { name: "Play video: Use live data" }));
        expect(container.querySelector("iframe")?.src).toContain("https://www.youtube-nocookie.com/embed/gJCBmsHW8_A?");
        expect(screen.getByText("Open on YouTube").getAttribute("href")).toBe("https://www.youtube.com/watch?v=gJCBmsHW8_A");
        fireEvent.click(screen.getByRole("button", { name: "Play video: An older update" }));
        expect(container.querySelectorAll("iframe")).toHaveLength(1);
        expect(container.querySelector("iframe")?.title).toBe("An older update");
    });

    it("shows the upgrade guide on the collapsed rail for an eligible stack", async () => {
        mocks.appConfig.mockReturnValue({ config: {
            deploymentMode: "oss", edition: "community", updatesMode: "online",
            backendStatus: "reachable", uiVersion: "1.54.0", apiVersion: "1.54.0",
        } });
        const key = "dograh-latest-release-v2-community";
        localStorage.setItem(key, JSON.stringify({ tag: "1.55.0", fetchedAt: Date.now() }));
        try {
            render(<Navigation expanded={false} />);
            const guide = await screen.findByRole("link", { name: "Update Dograh to v1.55.0" });
            expect(guide.getAttribute("href")).toBe("https://docs.dograh.com/deployment/update");
            expect(guide.closest('[data-sidebar="header"]')).toBeNull();
        } finally {
            localStorage.removeItem(key);
        }
    });

    it("labels Enterprise features and assigns New only to eligible posts", async () => {
        mocks.list.mockResolvedValue({ data: { ...feed, items: [
            { ...item, id: 28, title: "Audit log", is_new: false, locked: true },
            { ...item, is_new: true, locked: false },
        ] } });
        render(<UpdatesPage />, { wrapper: OnboardingProvider });
        const badge = await screen.findByText("Enterprise");
        expect(mocks.acknowledge).toHaveBeenCalledWith(
            expect.objectContaining({ body: { action: "seen", through_id: item.id } }),
        );
        expect(badge.closest("article")?.textContent).toContain("Audit log");
        expect(screen.getByText("New").closest("article")?.textContent).toContain(item.title);
        expect(screen.getByText("Learn about Enterprise").getAttribute("href")).toBe("https://docs.dograh.com/deployment/enterprise");
    });

    it("requires a preview and keeps the draft when publishing fails", async () => {
        mocks.list.mockResolvedValue({ data: { ...feed, items: [], can_publish: true, new_count: 0, latest_unread_id: null } });
        mocks.preview.mockResolvedValue({ data: item });
        mocks.publish.mockResolvedValue({ error: { detail: "Permission denied" } });
        render(<UpdatesPage />, { wrapper: OnboardingProvider });
        fireEvent.click(await screen.findByText("New update"));
        fireEvent.change(screen.getByLabelText("Title"), { target: { value: item.title } });
        fireEvent.change(screen.getByLabelText("Description"), { target: { value: item.body } });
        fireEvent.change(screen.getByLabelText("Show in"), { target: { value: "self_hosted" } });
        fireEvent.change(screen.getByLabelText("Required feature"), { target: { value: "audit_log" } });
        fireEvent.change(screen.getByLabelText("Minimum version (optional)"), { target: { value: "1.52.0" } });
        fireEvent.click(screen.getByLabelText("Show a pop-up and unread badge to eligible users"));
        fireEvent.click(screen.getByText("Preview"));
        await screen.findByText("Preview update");
        expect(mocks.publish).not.toHaveBeenCalled();
        expect(mocks.preview).toHaveBeenCalledWith({ body: expect.objectContaining({
            audience: "self_hosted", required_feature: "audit_log", min_version: "1.52.0", notify: false,
        }) });
        fireEvent.click(screen.getByText("Publish update"));
        await screen.findByText("Permission denied");
        expect(mocks.publish).toHaveBeenCalledWith(mocks.preview.mock.calls[0][0]);
        fireEvent.click(screen.getByText("Back to editor"));
        expect(screen.getByDisplayValue(item.title)).toBeTruthy();
    });
});
