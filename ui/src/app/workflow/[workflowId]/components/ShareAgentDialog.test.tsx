import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { ShareAgentDialog } from "./ShareAgentDialog";

const api = vi.hoisted(() => ({
    list: vi.fn(),
    create: vi.fn(),
    update: vi.fn(),
    remove: vi.fn(),
    copy: vi.fn(),
}));
vi.mock("@/client/sdk.gen", () => ({
    listShareLinksApiV1WorkflowWorkflowIdShareLinksGet: api.list,
    createShareLinkApiV1WorkflowWorkflowIdShareLinksPost: api.create,
    updateShareLinkApiV1WorkflowWorkflowIdShareLinksLinkIdPatch: api.update,
    deleteShareLinkApiV1WorkflowWorkflowIdShareLinksLinkIdDelete: api.remove,
}));
vi.mock("@/lib/clipboard", () => ({ copyTextToClipboard: api.copy }));
const user = { id: "1" };
vi.mock("@/lib/auth", () => ({ useAuth: () => ({ user, loading: false }) }));

const link = { id: 5, token: "abc", name: "Apollo", active: true, context: { company: "Apollo Clinic" }, calls: 2 };
const path = { workflow_id: 7, link_id: 5 };
beforeEach(() => {
    vi.resetAllMocks();
    api.list.mockResolvedValue({ data: { links: [link], variables: ["company", "language"] } });
    api.update.mockResolvedValue({});
    api.remove.mockResolvedValue({});
    api.create.mockImplementation(({ body }) => ({ data: { ...link, ...body, id: 6, token: "new" } }));
});

async function openDialog() {
    render(<ShareAgentDialog workflowId={7} onClose={vi.fn()} hasDraft />);
    await screen.findByText("Apollo");
}
async function menu(item: string) {
    fireEvent.keyDown(screen.getByRole("button", { name: "Options for Apollo" }), { key: "Enter" });
    fireEvent.click(await screen.findByRole("menuitem", { name: item }));
}

it("only copies when requested, and switches off the selected link", async () => {
    await openDialog();
    expect(api.create).not.toHaveBeenCalled();
    expect(api.copy).not.toHaveBeenCalled();
    const copy = screen.getByRole<HTMLButtonElement>("button", { name: "Copy link for Apollo" });
    fireEvent.click(copy);
    expect(api.copy).toHaveBeenCalledWith(window.location.origin + "/share/abc");
    fireEvent.click(screen.getByRole("switch"));
    await waitFor(() => expect(copy.disabled).toBe(true));
    expect(api.update).toHaveBeenCalledWith({ path, body: { active: false } });
});

it("suggests blank variable values and gives unnamed links a default name", async () => {
    await openDialog();
    fireEvent.click(screen.getByText("New share link"));
    fireEvent.click(screen.getByText("Context variables"));
    const input = screen.getByLabelText<HTMLInputElement>("Value for company");
    expect(input.value).toBe("");
    fireEvent.change(input, { target: { value: "Clinic" } });
    fireEvent.click(screen.getByText("Create link"));
    await screen.findByText("Share link 1");
    expect(api.create).toHaveBeenCalledWith({
        path: { workflow_id: 7 },
        body: { name: "Share link 1", context: { company: "Clinic" } },
    });
    expect(api.copy).not.toHaveBeenCalled();
});

it("copies the settings but creates a separate link on duplication", async () => {
    await openDialog();
    await menu("Duplicate");
    fireEvent.click(screen.getByText("Create link"));
    await screen.findByText("Apollo (copy)");
    expect(api.create.mock.calls[0][0].body.context).toEqual(link.context);
    expect(api.update).not.toHaveBeenCalled();
    expect(screen.getAllByRole("switch")).toHaveLength(2);
});

it("edits future context without creating a new URL", async () => {
    await openDialog();
    await menu("Edit");
    fireEvent.change(screen.getByLabelText("Value for company"), { target: { value: "New clinic" } });
    fireEvent.click(screen.getByText("Save changes"));
    await screen.findByText("Apollo");
    expect(api.update).toHaveBeenCalledWith({ path, body: { name: "Apollo", context: { company: "New clinic" } } });
    expect(api.create).not.toHaveBeenCalled();
});

it("confirms deletion and keeps a link when deletion fails", async () => {
    api.remove.mockResolvedValueOnce({ error: { detail: "Try later" } });
    await openDialog();
    await menu("Delete");
    expect(api.remove).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText("Delete link"));
    await screen.findByText("Try later");
    fireEvent.click(screen.getByText("Delete link"));
    await waitFor(() => expect(screen.queryByText("Delete link")).toBeNull());
    expect(api.remove).toHaveBeenCalledWith({ path });
    expect(screen.queryByText("Apollo")).toBeNull();
});

it("opens the first link form directly without creating a link or requesting clipboard access", async () => {
    api.list.mockResolvedValueOnce({ data: { links: [], variables: [] } });
    const onClose = vi.fn();
    render(<ShareAgentDialog workflowId={7} onClose={onClose} hasDraft />);
    await screen.findByText("Create link");
    expect(screen.getByPlaceholderText("Share link 1")).toBeTruthy();
    fireEvent.click(screen.getByText("Cancel"));
    expect(api.create).not.toHaveBeenCalled();
    expect(api.copy).not.toHaveBeenCalled();
    expect(onClose).toHaveBeenCalledOnce();
});

it("allows revocation even if the original publisher no longer has access", async () => {
    api.list.mockResolvedValueOnce({ data: { links: [{ ...link, unavailable: true }], variables: [] } });
    await openDialog();
    const toggle = screen.getByRole<HTMLButtonElement>("switch");
    fireEvent.click(toggle);
    await waitFor(() => expect(toggle.getAttribute("aria-checked")).toBe("false"));
    expect(toggle.disabled).toBe(true);
    expect(api.update).toHaveBeenCalledWith({ path, body: { active: false } });
});
