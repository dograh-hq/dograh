import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import ShareAgentPage from "./page";

const api = vi.hoisted(() => ({
    workflowId: "7",
    authenticated: true,
    canPublish: true,
    canEdit: true,
    rename: vi.fn(),
    redirectToLogin: vi.fn(),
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
    updateWorkflowApiV1WorkflowWorkflowIdPut: api.rename,
    deleteShareLinkApiV1WorkflowWorkflowIdShareLinksLinkIdDelete: api.remove,
}));
vi.mock("@/lib/clipboard", () => ({ copyTextToClipboard: api.copy }));
vi.mock("next/navigation", () => ({ useParams: () => ({ workflowId: api.workflowId }) }));
vi.mock("@/context/AccessContext", () => ({
    useAccess: () => ({
        can: (permission: string) => (permission === "workflows.write" ? api.canEdit : api.canPublish),
    }),
}));
const user = { id: "1" };
vi.mock("@/lib/auth", () => ({
    useAuth: () => ({ user: api.authenticated ? user : null, loading: false, redirectToLogin: api.redirectToLogin }),
}));

const link = { id: 5, token: "abc", name: "Apollo", active: true, context: { company: "Apollo Clinic" }, calls: 2 };
const path = { workflow_id: 7, link_id: 5 };
beforeEach(() => {
    vi.resetAllMocks();
    api.workflowId = "7";
    api.authenticated = true;
    api.canPublish = true;
    api.canEdit = true;
    api.list.mockResolvedValue({
        data: { agent_name: "Front desk", links: [link], variables: ["company", "language"] },
    });
    api.update.mockResolvedValue({});
    api.remove.mockResolvedValue({});
    api.create.mockImplementation(({ body }) => ({ data: { ...link, ...body, id: 6, token: "new" } }));
});

async function openPage() {
    render(<ShareAgentPage />);
    await screen.findByText("Apollo");
}
async function menu(item: string) {
    fireEvent.keyDown(screen.getByRole("button", { name: "Options for Apollo" }), { key: "Enter" });
    fireEvent.click(await screen.findByRole("menuitem", { name: item }));
}

it("loads links for the route’s agent and links back to its editor", async () => {
    api.workflowId = "12";
    await openPage();
    expect(api.list).toHaveBeenCalledWith(expect.objectContaining({ path: { workflow_id: 12 } }));
    expect(screen.getByRole("heading", { name: "Share Agent" })).toBeTruthy();
    expect(screen.getByRole("link", { name: "Back to editor" }).getAttribute("href")).toBe("/workflow/12");
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.keyDown(screen.getByRole("button", { name: "Options for Apollo" }), { key: "Enter" });
    expect((await screen.findByRole("menuitem", { name: "Preview" })).getAttribute("href")).toBe("/share/abc");
});

it("renames the agent shown to visitors without changing the private link label or creating a draft", async () => {
    api.rename.mockResolvedValueOnce({ data: { name: "Some Testing" } });
    await openPage();
    expect(screen.getByText("Front desk").parentElement?.textContent).toContain("Visitors see");
    fireEvent.click(screen.getByRole("button", { name: "Rename agent" }));
    fireEvent.change(screen.getByLabelText("Agent name"), { target: { value: " Some Testing " } });
    fireEvent.click(screen.getByRole("button", { name: "Save name" }));
    await screen.findByText("Some Testing");
    expect(api.rename).toHaveBeenCalledWith({ path: { workflow_id: 7 }, body: { name: "Some Testing" } });
    expect(screen.getByText("Apollo")).toBeTruthy();
    expect(api.update).not.toHaveBeenCalled();
});

it("leaves the visitor name alone when editing a link label", async () => {
    await openPage();
    await menu("Edit");
    fireEvent.change(screen.getByLabelText("Internal link label"), { target: { value: "Sales team" } });
    fireEvent.click(screen.getByText("Save changes"));
    await screen.findByText("Sales team");
    expect(screen.getByText("Front desk")).toBeTruthy();
    expect(api.rename).not.toHaveBeenCalled();
});

it("keeps failed edits available for retry and supports cancelling without changing the name", async () => {
    api.rename.mockResolvedValueOnce({ error: { detail: "Couldn’t save" } });
    await openPage();
    fireEvent.click(screen.getByText("Rename agent"));
    fireEvent.change(screen.getByLabelText("Agent name"), { target: { value: "New name" } });
    fireEvent.click(screen.getByText("Save name"));
    await waitFor(() =>
        expect(screen.getByRole<HTMLButtonElement>("button", { name: "Save name" }).disabled).toBe(false),
    );
    expect(screen.getByDisplayValue("New name")).toBeTruthy();
    fireEvent.click(screen.getByText("Cancel"));
    expect(screen.getByText("Front desk")).toBeTruthy();
});

it("only offers to rename the agent to users who can edit it", async () => {
    api.canEdit = false;
    await openPage();
    expect(screen.getByText("Front desk")).toBeTruthy();
    expect(screen.queryByText("Rename agent")).toBeNull();
});

it("requires login on a direct visit", () => {
    api.authenticated = false;
    render(<ShareAgentPage />);
    expect(api.redirectToLogin).toHaveBeenCalledOnce();
    expect(api.list).not.toHaveBeenCalled();
});

it("does not load link details for a member without publish permission", () => {
    api.canPublish = false;
    render(<ShareAgentPage />);
    expect(screen.getByRole("alert").textContent).toContain("permission to publish");
    expect(api.list).not.toHaveBeenCalled();
});

it("does not show another agent's links while the next route is loading", async () => {
    const view = render(<ShareAgentPage />);
    await screen.findByText("Apollo");
    api.workflowId = "12";
    api.list.mockResolvedValueOnce({ data: { agent_name: "Second", links: [], variables: [] } });
    view.rerender(<ShareAgentPage />);
    expect(screen.queryByText("Apollo")).toBeNull();
    await screen.findByText("Second");
    expect(screen.getByText("Create link")).toBeTruthy();
});

it("keeps other links visible during an inline edit and cancels without saving", async () => {
    api.list.mockResolvedValueOnce({
        data: { agent_name: "Front desk", links: [link, { ...link, id: 6, name: "Second" }], variables: [] },
    });
    await openPage();
    await menu("Edit");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByText("Second")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Internal link label"), { target: { value: "Discard" } });
    fireEvent.click(screen.getByText("Cancel"));
    expect(screen.getByText("Apollo")).toBeTruthy();
    expect(api.update).not.toHaveBeenCalled();
});

it("only copies when requested, and switches off the selected link", async () => {
    await openPage();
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
    await openPage();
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
    await openPage();
    await menu("Duplicate");
    fireEvent.click(screen.getByText("Create link"));
    await screen.findByText("Apollo (copy)");
    expect(api.create.mock.calls[0][0].body.context).toEqual(link.context);
    expect(api.update).not.toHaveBeenCalled();
    expect(screen.getAllByRole("switch")).toHaveLength(2);
});

it("edits future context without creating a new URL", async () => {
    await openPage();
    await menu("Edit");
    fireEvent.change(screen.getByLabelText("Value for company"), { target: { value: "New clinic" } });
    fireEvent.click(screen.getByText("Save changes"));
    await screen.findByText("Apollo");
    expect(api.update).toHaveBeenCalledWith({ path, body: { name: "Apollo", context: { company: "New clinic" } } });
    expect(api.create).not.toHaveBeenCalled();
});

it("confirms deletion and keeps a link when deletion fails", async () => {
    api.remove.mockResolvedValueOnce({ error: { detail: "Try later" } });
    await openPage();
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
    api.list.mockResolvedValueOnce({ data: { agent_name: "Front desk", links: [], variables: [] } });
    render(<ShareAgentPage />);
    await screen.findByText("Create link");
    expect(screen.getByPlaceholderText("Share link 1")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Back to editor" }).getAttribute("href")).toBe("/workflow/7");
    expect(api.create).not.toHaveBeenCalled();
    expect(api.copy).not.toHaveBeenCalled();
});

it("allows revocation even if the original publisher no longer has access", async () => {
    api.list.mockResolvedValueOnce({
        data: { agent_name: "Front desk", links: [{ ...link, unavailable: true }], variables: [] },
    });
    await openPage();
    const toggle = screen.getByRole<HTMLButtonElement>("switch");
    fireEvent.click(toggle);
    await waitFor(() => expect(toggle.getAttribute("aria-checked")).toBe("false"));
    expect(toggle.disabled).toBe(true);
    expect(api.update).toHaveBeenCalledWith({ path, body: { active: false } });
});
