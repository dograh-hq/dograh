import { act, fireEvent, render, screen } from "@testing-library/react";
import { useEffect } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { OnboardingProvider, useOnboarding } from "@/context/OnboardingContext";

const mocks = vi.hoisted(() => ({
    onboarding: vi.fn(),
    save: vi.fn(),
    auth: { user: undefined as { id: string } | undefined, isAuthenticated: false, loading: true },
}));

vi.mock("@/lib/auth", () => ({ useAuth: () => mocks.auth }));
vi.mock("@/client/sdk.gen", () => ({
    getUserOnboardingStateApiV1UserOnboardingStateGet: mocks.onboarding,
    updateUserOnboardingStateApiV1UserOnboardingStatePut: mocks.save,
    acknowledgeProductUpdatesApiV1UpdatesAcknowledgePost: vi.fn(),
}));

const signIn = (id: string) => { mocks.auth = { user: { id }, isAuthenticated: true, loading: false }; };
const mounted = vi.fn();

function Page() {
    const { loading, onboardingSkipped, markTooltipSeen } = useOnboarding();
    useEffect(() => { mounted(); }, []);
    return <>
        <p>{loading ? "loading" : onboardingSkipped ? "skipped" : "new"}</p>
        <button onClick={() => markTooltipSeen("web_call")}>save</button>
    </>;
}

const app = () => <OnboardingProvider><Page /></OnboardingProvider>;

describe("OnboardingProvider", () => {
    beforeEach(() => {
        vi.resetAllMocks();
        mocks.auth = { user: undefined, isAuthenticated: false, loading: true };
    });

    // Remounting a page that is in the middle of a redirect crashes the Next.js router.
    it("keeps the page mounted when the user loads and when the account changes", async () => {
        mocks.onboarding.mockResolvedValueOnce({ data: { skipped: true } }).mockResolvedValueOnce({ data: {} });
        const { rerender } = render(app());
        signIn("member");
        rerender(app());
        await screen.findByText("skipped");
        signIn("another-member");
        rerender(app());
        screen.getByText("loading");
        await screen.findByText("new");
        expect(mounted).toHaveBeenCalledOnce();
    });

    it("ignores the previous account's history when it arrives late", async () => {
        let finish: (value: unknown) => void = () => {};
        mocks.onboarding
            .mockReturnValueOnce(new Promise(resolve => { finish = resolve; }))
            .mockResolvedValueOnce({ data: {} });
        signIn("member");
        const { rerender } = render(app());
        signIn("another-member");
        rerender(app());
        await screen.findByText("new");
        await act(async () => finish({ data: { skipped: true } }));
        screen.getByText("new");
    });

    it("ignores the previous account's save when it finishes late", async () => {
        let finish: (value: unknown) => void = () => {};
        mocks.onboarding.mockResolvedValue({ data: {} });
        mocks.save.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
        signIn("member");
        const { rerender } = render(app());
        await screen.findByText("new");
        fireEvent.click(screen.getByRole("button", { name: "save" }));
        signIn("another-member");
        rerender(app());
        await screen.findByText("new");
        await act(async () => finish({ data: { skipped: true } }));
        screen.getByText("new");
        expect(mocks.save.mock.calls[0][0].signal.aborted).toBe(true);
    });
});
