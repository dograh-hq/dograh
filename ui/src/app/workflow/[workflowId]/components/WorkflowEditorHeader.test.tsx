import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { UnsavedChangesProvider } from "@/context/UnsavedChangesContext";

import { WorkflowEditorHeader } from "./WorkflowEditorHeader";

const push = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));
vi.mock("@/components/ui/sidebar", () => ({ useSidebar: () => ({ toggleSidebar: vi.fn() }) }));
vi.mock("@/components/layout/GitHubStarBadge", () => ({ GitHubStarBadge: () => null }));
vi.mock("@/context/AccessContext", () => ({ useAccess: () => ({ can: () => true }) }));
vi.mock("./PublishWorkflowPopover", () => ({ PublishWorkflowPopover: () => null }));

function renderHeader(isDirty: boolean) {
    push.mockClear();
    render(
        <UnsavedChangesProvider>
            <WorkflowEditorHeader
                workflowName="Reception"
                workflowId={42}
                workflowValidationErrors={[]}
                isDirty={isDirty}
                rfInstance={{ current: null }}
                saveWorkflow={vi.fn()}
                user={{ id: "1" }}
                onPhoneCallClick={vi.fn()}
                onTestAgentClick={vi.fn()}
                onHistoryClick={vi.fn()}
                isViewingHistoricalVersion={false}
                onBackToDraft={vi.fn()}
                onPublished={vi.fn()}
                renameWorkflow={vi.fn()}
            />
        </UnsavedChangesProvider>,
    );
}

async function openSharing() {
    expect(screen.queryByText("Share Agent")).toBeNull();
    fireEvent.keyDown(screen.getByRole("button", { name: "More options" }), { key: "Enter" });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Share Agent" }));
}

it.each([true, false])("emphasizes Save only when the canvas has edits (dirty=%s)", (isDirty) => {
    renderHeader(isDirty);
    const save = screen.getByRole<HTMLButtonElement>("button", { name: "Save" });
    expect(save.classList.contains("bg-cta")).toBe(isDirty);
    expect(save.disabled).toBe(!isDirty);
    expect(save.classList.contains("cta-pulse")).toBe(false);
});

it("opens sharing directly when the canvas is saved", async () => {
    renderHeader(false);
    await openSharing();
    expect(push).toHaveBeenCalledWith("/workflow/42/share");
    expect(screen.queryByRole("alertdialog")).toBeNull();
});

it("keeps unsaved canvas edits unless the user confirms leaving for sharing", async () => {
    renderHeader(true);
    await openSharing();
    fireEvent.click(await screen.findByRole("button", { name: "Stay on page" }));
    expect(push).not.toHaveBeenCalled();
    await openSharing();
    const discard = await screen.findByRole("button", { name: "Discard changes" });
    expect(push).not.toHaveBeenCalled();
    fireEvent.click(discard);
    expect(push).toHaveBeenCalledExactlyOnceWith("/workflow/42/share");
});
