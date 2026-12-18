import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import WorkspacePage from "./page";

const { auth, access, listMembers, listRoles, deleteWorkspace, restartApp } = vi.hoisted(() => ({
    auth: { user: { id: 1 }, loading: false, redirectToLogin: vi.fn() },
    access: {
        ready: true, loading: false, refresh: vi.fn(),
        access: null as { workspace: { id: number; name: string; role: string } | null } | null,
        can: vi.fn<(permission: string) => boolean>(),
        hasFeature: vi.fn<(feature: string) => boolean>(),
    },
    listMembers: vi.fn(),
    listRoles: vi.fn(),
    deleteWorkspace: vi.fn(),
    restartApp: vi.fn(),
}));

vi.mock("@/lib/auth", () => ({ useAuth: () => auth }));
vi.mock("@/lib/browserReload", () => ({ restartApp }));
vi.mock("@/context/AccessContext", () => ({ useAccess: () => access }));
vi.mock("@/client/sdk.gen", () => ({
    listMembersApiV1OrganizationsMembersGet: listMembers,
    listRolesApiV1OrganizationsRolesGet: listRoles,
    deleteWorkspaceApiV1OrganizationsCurrentDelete: deleteWorkspace,
}));

beforeEach(() => {
    vi.clearAllMocks();
    auth.loading = false;
    access.ready = true;
    access.hasFeature.mockReturnValue(false);
    access.can.mockImplementation(permission => permission === "members.read");
    access.access = { workspace: { id: 12, name: "Support", role: "viewer" } };
    listRoles.mockResolvedValue({ data: [] });
    listMembers.mockResolvedValue({ data: { members: [] } });
});

it("requires ownership and a fresh exact name confirmation before deleting", async () => {
    const { rerender } = render(<WorkspacePage />);
    await screen.findByText(/0 people have access/);
    expect(screen.queryByRole("button", { name: "Delete workspace" })).toBeNull();

    access.can.mockImplementation(permission => ["members.read", "org.ownership"].includes(permission));
    rerender(<WorkspacePage />);
    const open = () => fireEvent.click(screen.getByRole("button", { name: "Delete workspace" }));
    const confirm = () => screen.getByRole("button", { name: "Confirm deletion" });
    const typeName = (value: string) => fireEvent.change(screen.getByLabelText("Type Support to confirm"), { target: { value } });
    open();
    typeName("support");
    expect(confirm().hasAttribute("disabled")).toBe(true);
    typeName("Support");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(deleteWorkspace).not.toHaveBeenCalled();
    open();
    expect(confirm().hasAttribute("disabled")).toBe(true);
    typeName("Support");
    deleteWorkspace.mockResolvedValueOnce({ error: { detail: "Pause campaigns first." } });
    fireEvent.click(confirm());
    expect((await screen.findByRole("alert")).textContent).toBe("Pause campaigns first.");
    expect(restartApp).not.toHaveBeenCalled();

    deleteWorkspace.mockResolvedValueOnce({ data: undefined });
    fireEvent.click(confirm());
    expect(deleteWorkspace).toHaveBeenCalledWith({ body: { organization_id: 12, confirmation_name: "Support" } });
    await waitFor(() => expect(restartApp).toHaveBeenCalledOnce());
});

it("offers workspace creation with or without a selected team only when entitled", async () => {
    const { rerender } = render(<WorkspacePage />);
    await screen.findByText(/0 people have access/);
    expect(screen.queryByRole("button", { name: "Add another workspace" })).toBeNull();

    access.hasFeature.mockImplementation(feature => feature === "multi_workspace");
    rerender(<WorkspacePage />);
    expect(screen.getByRole("button", { name: "Add another workspace" })).toBeTruthy();

    access.access = { workspace: null };
    rerender(<WorkspacePage />);
    expect(screen.getByRole("button", { name: "Add a workspace" })).toBeTruthy();

    access.hasFeature.mockReturnValue(false);
    rerender(<WorkspacePage />);
    expect(screen.queryByRole("button", { name: "Add a workspace" })).toBeNull();
});

it("waits for access, then shows member progress until the count is known", async () => {
    const request = Promise.withResolvers<unknown>();
    listMembers.mockReturnValueOnce(request.promise);
    auth.loading = true;
    access.ready = false;
    const { rerender } = render(<WorkspacePage />);
    expect(screen.getByRole("status", { name: /Loading workspace/ })).toBeTruthy();
    auth.loading = false;
    rerender(<WorkspacePage />);
    expect(screen.queryByText("No workspace")).toBeNull();
    expect(listMembers).not.toHaveBeenCalled();
    expect(listRoles).not.toHaveBeenCalled();

    access.ready = true;
    rerender(<WorkspacePage />);
    expect(screen.getByRole("heading", { name: "Support" })).toBeTruthy();
    expect(screen.getByRole("status", { name: /Loading members/ })).toBeTruthy();
    expect(screen.queryByText(/0 people/)).toBeNull();
    request.resolve({ data: { members: [{ user_id: 1, role: "viewer", email: "user@example.com" }] } });
    expect(await screen.findByText("user@example.com")).toBeTruthy();
    expect(screen.getByText(/1 person has access/)).toBeTruthy();
    expect(screen.queryByRole("status")).toBeNull();
});

it("reports a member request failure without displaying a zero count", async () => {
    listMembers.mockResolvedValueOnce({ error: { detail: "Could not retrieve members" } });
    render(<WorkspacePage />);
    expect((await screen.findByRole("alert")).textContent).toBe("Could not retrieve members");
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.queryByText(/0 people/)).toBeNull();
});

it("offers a retry when access fails and distinguishes an account with no workspace", () => {
    access.access = null;
    const { rerender } = render(<WorkspacePage />);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(access.refresh).toHaveBeenCalledOnce();
    access.access = { workspace: null };
    rerender(<WorkspacePage />);
    expect(screen.getByRole("heading", { name: "No workspace" })).toBeTruthy();
    expect(screen.queryByRole("status")).toBeNull();
    expect(listMembers).not.toHaveBeenCalled();
});
