import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { WorkflowEditorHeader } from "./WorkflowEditorHeader";

const push = vi.fn();
const confirmNavigate = vi.fn<(go: () => void) => void>();
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));
vi.mock("@/components/ui/sidebar", () => ({ useSidebar: () => ({ toggleSidebar: vi.fn() }) }));
vi.mock("@/components/layout/GitHubStarBadge", () => ({ GitHubStarBadge: () => null }));
vi.mock("@/context/AccessContext", () => ({ useAccess: () => ({ can: () => true }) }));
vi.mock("@/context/UnsavedChangesContext", () => ({ useUnsavedChangesContext: () => ({ confirmNavigate }) }));
vi.mock("./PublishWorkflowPopover", () => ({ PublishWorkflowPopover: () => null }));

it("opens the agent's sharing page from More options through the editor navigation guard", async () => {
    render(
        <WorkflowEditorHeader
            workflowName="Reception"
            workflowId={42}
            workflowValidationErrors={[]}
            isDirty={false}
            rfInstance={{ current: null }}
            saveWorkflow={vi.fn()}
            user={{ id: "1" }}
            onPhoneCallClick={vi.fn()}
            onTestAgentClick={vi.fn()}
            onHistoryClick={vi.fn()}
            isViewingHistoricalVersion={false}
            onBackToDraft={vi.fn()}
            hasDraft={false}
            onPublished={vi.fn()}
            renameWorkflow={vi.fn()}
        />,
    );
    expect(screen.queryByText("Share Agent")).toBeNull();
    fireEvent.keyDown(screen.getByRole("button", { name: "More options" }), { key: "Enter" });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Share Agent" }));
    expect(confirmNavigate).toHaveBeenCalledOnce();
    expect(push).not.toHaveBeenCalled();
    confirmNavigate.mock.calls[0][0]();
    expect(push).toHaveBeenCalledWith("/workflow/42/share");
    expect(screen.queryByRole("dialog")).toBeNull();
});
