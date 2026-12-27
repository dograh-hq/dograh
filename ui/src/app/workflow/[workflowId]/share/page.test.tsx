import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import ShareAgentPage from "./page";

const api = vi.hoisted(() => ({
    workflowId: "7",
    authenticated: true,
    canPublish: true,
    redirectToLogin: vi.fn(),
    list: vi.fn(),
    create: vi.fn(),
    update: vi.fn(),
    remove: vi.fn(),
    copy: vi.fn(),
    upload: vi.fn(),
    logo: vi.fn(),
}));
vi.mock("@/client/sdk.gen", () => ({
    listShareLinksApiV1WorkflowWorkflowIdShareLinksGet: api.list,
    uploadShareLogoApiV1WorkflowWorkflowIdShareLinksLogosPost: api.upload,
    getShareLogoApiV1WorkflowWorkflowIdShareLinksLogosLogoIdGet: api.logo,
    createShareLinkApiV1WorkflowWorkflowIdShareLinksPost: api.create,
    updateShareLinkApiV1WorkflowWorkflowIdShareLinksLinkIdPatch: api.update,
    deleteShareLinkApiV1WorkflowWorkflowIdShareLinksLinkIdDelete: api.remove,
}));
vi.mock("@/lib/clipboard", () => ({ copyTextToClipboard: api.copy }));
vi.mock("next/navigation", () => ({ useParams: () => ({ workflowId: api.workflowId }) }));
vi.mock("@/context/AccessContext", () => ({
    useAccess: () => ({
        can: () => api.canPublish,
    }),
}));
const user = { id: "1" };
vi.mock("@/lib/auth", () => ({
    useAuth: () => ({ user: api.authenticated ? user : null, loading: false, redirectToLogin: api.redirectToLogin }),
}));

const link = {
    id: 5,
    token: "abc",
    name: "Apollo",
    display_name: "Reception",
    description: "Book a call.",
    active: true,
    context: { company: "Apollo Clinic" },
    calls: 2,
};
const path = { workflow_id: 7, link_id: 5 };
beforeEach(() => {
    vi.resetAllMocks();
    api.workflowId = "7";
    api.authenticated = true;
    api.canPublish = true;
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
    expect(screen.getByRole("link", { name: "Back to Front desk" }).getAttribute("href")).toBe("/workflow/12");
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.keyDown(screen.getByRole("button", { name: "Options for Apollo" }), { key: "Enter" });
    expect((await screen.findByRole("menuitem", { name: "Preview" })).getAttribute("href")).toBe("/share/abc");
});

it("edits the public name and description on one link without changing the agent or the private label", async () => {
    await openPage();
    expect(screen.queryByText("Rename agent")).toBeNull();
    expect(screen.getByText("Reception")).toBeTruthy();
    await menu("Edit");
    expect(screen.getByDisplayValue("Book a call.")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Public name"), { target: { value: "  Appointments " } });
    fireEvent.change(screen.getByLabelText(/^Description/), { target: { value: "Ask about availability." } });
    fireEvent.click(screen.getByText("Save changes"));
    await screen.findByText("Appointments");
    expect(api.update).toHaveBeenCalledWith({
        path,
        body: {
            name: "Apollo",
            display_name: "Appointments",
            description: "Ask about availability.",
            context: link.context,
        },
    });
    expect(screen.getByText("Back to Front desk")).toBeTruthy();
    expect(api.create).not.toHaveBeenCalled();
});

it("never prefills the public fields from a private label or agent name on an old link", async () => {
    api.list.mockResolvedValueOnce({
        data: {
            agent_name: "Private",
            links: [{ ...link, display_name: undefined, description: undefined }],
            variables: [],
        },
    });
    await openPage();
    expect(screen.getByText("AI voice agent")).toBeTruthy();
    await menu("Edit");
    expect(screen.getByLabelText<HTMLInputElement>("Public name").value).toBe("");
    expect(screen.getByLabelText<HTMLTextAreaElement>(/^Description/).value).toBe("");
    expect(screen.getByLabelText<HTMLInputElement>("Internal link label").value).toBe("Apollo");
});

it("creates a new share with its own public copy", async () => {
    await openPage();
    fireEvent.click(screen.getByText("New share link"));
    fireEvent.change(screen.getByLabelText("Public name"), { target: { value: "Scheduling" } });
    fireEvent.change(screen.getByLabelText(/^Description/), { target: { value: "Choose a time." } });
    fireEvent.click(screen.getByText("Create link"));
    await screen.findByText("Scheduling");
    expect(api.create).toHaveBeenCalledWith({
        path: { workflow_id: 7 },
        body: { name: "Share link 1", display_name: "Scheduling", description: "Choose a time.", context: {} },
    });
});

afterEach(() => vi.unstubAllGlobals());

function chooseLogo(file: File) {
    fireEvent.change(screen.getByLabelText("Logo file"), { target: { files: [file] } });
}

it("previews a new logo locally, keeps the draft when upload fails, and retries on save", async () => {
    const revoke = vi.fn();
    vi.stubGlobal("URL", class extends URL {
        static createObjectURL = () => "blob:preview";
        static revokeObjectURL = revoke;
    });
    await openPage();
    fireEvent.click(screen.getByText("New share link"));
    chooseLogo(new File(["wrong"], "wrong.svg", { type: "image/svg+xml" }));
    expect(screen.getByText("Choose a PNG, JPEG or WebP image.")).toBeTruthy();
    chooseLogo(new File([new Uint8Array(2097153)], "big.png", { type: "image/png" }));
    expect(screen.getByText("Choose a logo up to 2 MB.")).toBeTruthy();
    const file = new File(["png"], "clinic.png", { type: "image/png" });
    chooseLogo(file);
    expect(screen.getByAltText("Logo preview").getAttribute("src")).toBe("blob:preview");
    expect(api.upload).not.toHaveBeenCalled();
    api.upload.mockResolvedValueOnce({ error: { detail: "Upload failed." } }).mockResolvedValueOnce({ data: "new-id" });
    fireEvent.click(screen.getByText("Create link"));
    await screen.findByText("Upload failed.");
    expect(api.create).not.toHaveBeenCalled();
    expect(screen.getByText("clinic.png")).toBeTruthy();
    fireEvent.click(screen.getByText("Create link"));
    await screen.findByText("Share link 1");
    expect(api.upload).toHaveBeenCalledWith({ path: { workflow_id: 7 }, body: { file } });
    expect(api.create.mock.calls[0][0].body.logo_id).toBe("new-id");
    expect(revoke).toHaveBeenCalledWith("blob:preview");
});

it("duplicates the saved logo and removes it independently from the original link", async () => {
    api.list.mockResolvedValueOnce({
        data: { agent_name: "Front desk", links: [{ ...link, logo_id: "old-id" }], variables: [] },
    });
    api.logo.mockResolvedValue({ data: "data:image/png;base64,YQ==" });
    await openPage();
    await menu("Duplicate");
    expect((await screen.findByAltText("Logo preview")).getAttribute("src")).toBe("data:image/png;base64,YQ==");
    expect(api.logo).toHaveBeenCalledWith(expect.objectContaining({ path: { workflow_id: 7, logo_id: "old-id" } }));
    fireEvent.click(screen.getByText("Create link"));
    await screen.findByText("Apollo (copy)");
    expect(api.create.mock.calls[0][0].body.logo_id).toBe("old-id");
    await menu("Edit");
    fireEvent.click(await screen.findByText("Remove logo"));
    expect(screen.getByAltText("Default Dograh logo")).toBeTruthy();
    fireEvent.click(screen.getByText("Save changes"));
    await screen.findByText("Apollo");
    expect(api.update).toHaveBeenCalledWith({ path, body: expect.objectContaining({ logo_id: null }) });
    expect(api.upload).not.toHaveBeenCalled();
});

it("allows text edits without overwriting a saved logo that could not load", async () => {
    api.list.mockResolvedValueOnce({
        data: { agent_name: "Front desk", links: [{ ...link, logo_id: "old-id" }], variables: [] },
    });
    api.logo.mockResolvedValue({ error: { detail: "Image storage unavailable" } });
    await openPage();
    await menu("Edit");
    await screen.findByText("Couldn’t load the saved logo.");
    fireEvent.change(screen.getByLabelText("Public name"), { target: { value: "Help desk" } });
    fireEvent.click(screen.getByText("Save changes"));
    await screen.findByText("Help desk");
    expect(api.update.mock.calls[0][0].body).not.toHaveProperty("logo_id");
    expect(api.upload).not.toHaveBeenCalled();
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
    await screen.findByText("Back to Second");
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
    fireEvent.click(screen.getByText("Context and internal label"));
    const input = screen.getByLabelText<HTMLInputElement>("Value for company");
    expect(input.value).toBe("");
    fireEvent.change(input, { target: { value: "Clinic" } });
    fireEvent.click(screen.getByText("Create link"));
    await screen.findByText("Share link 1");
    expect(api.create).toHaveBeenCalledWith({
        path: { workflow_id: 7 },
        body: { name: "Share link 1", display_name: "", description: "", context: { company: "Clinic" } },
    });
    expect(api.copy).not.toHaveBeenCalled();
});

it("copies the settings but creates a separate link on duplication", async () => {
    await openPage();
    await menu("Duplicate");
    fireEvent.click(screen.getByText("Create link"));
    await screen.findByText("Apollo (copy)");
    expect(api.create.mock.calls[0][0].body).toEqual({
        name: "Apollo (copy)",
        display_name: link.display_name,
        description: link.description,
        context: link.context,
    });
    expect(api.update).not.toHaveBeenCalled();
    expect(screen.getAllByRole("switch")).toHaveLength(2);
});

it("edits future context without creating a new URL", async () => {
    await openPage();
    await menu("Edit");
    fireEvent.change(screen.getByLabelText("Value for company"), { target: { value: "New clinic" } });
    fireEvent.click(screen.getByText("Save changes"));
    await screen.findByText("Apollo");
    expect(api.update).toHaveBeenCalledWith({
        path,
        body: {
            name: "Apollo",
            display_name: link.display_name,
            description: link.description,
            context: { company: "New clinic" },
        },
    });
    expect(api.create).not.toHaveBeenCalled();
});

it("locks the full form during save and restores the draft after a failed request", async () => {
    let finish!: (value: unknown) => void;
    api.update.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    await openPage();
    await menu("Edit");
    const name = screen.getByLabelText("Public name") as HTMLInputElement;
    fireEvent.change(name, { target: { value: "Draft" } });
    fireEvent.click(screen.getByText("Save changes"));
    const form = name.form!;
    expect(form.querySelector("input:enabled, textarea:enabled, button:enabled")).toBeNull();
    finish({ error: { detail: "Try later" } });
    await screen.findByText("Try later");
    expect(name.matches(":disabled")).toBe(false);
    expect(name.value).toBe("Draft");
});

it("confirms deletion and keeps a link when deletion fails", async () => {
    api.remove.mockResolvedValueOnce({ error: { detail: "Try later" } });
    await openPage();
    await menu("Delete");
    expect(api.remove).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText("Delete link"));
    await screen.findByText("Try later");
    fireEvent.click(screen.getByText("Cancel"));
    expect(await screen.findByText("Apollo")).toBeTruthy();
    await menu("Delete");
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
    expect(screen.getByRole("link", { name: "Back to Front desk" }).getAttribute("href")).toBe("/workflow/7");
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
