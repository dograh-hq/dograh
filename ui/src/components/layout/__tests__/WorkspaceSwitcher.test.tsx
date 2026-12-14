import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { AccessContextResponse } from "@/client/types.gen";

import { WorkspaceSwitcher } from "../WorkspaceSwitcher";

const restartAppMock = vi.hoisted(() => vi.fn());
const toastErrorMock = vi.hoisted(() => vi.fn());
const switchMock = vi.hoisted(() => vi.fn());
const accessState = vi.hoisted(() => ({
  access: null as AccessContextResponse | null,
  features: new Set<string>(),
  isMobile: false,
}));

vi.mock("@/lib/browserReload", () => ({ restartApp: restartAppMock }));
vi.mock("@/components/ui/sidebar", () => ({
  useSidebar: () => ({ state: "expanded", isMobile: accessState.isMobile }),
}));
vi.mock("sonner", () => ({ toast: { error: toastErrorMock } }));
vi.mock("@/client/sdk.gen", () => ({
  switchWorkspaceApiV1OrganizationsSwitchPost: switchMock,
}));
vi.mock("@/ee", () => ({
  CreateWorkspaceDialog: ({ open }: { open: boolean }) =>
    open ? <div role="dialog">Add a workspace</div> : null,
}));
vi.mock("@/context/AccessContext", () => ({
  useAccess: () => ({
    access: accessState.access,
    can: (permission: string) => accessState.access?.permissions?.includes(permission),
    hasFeature: (feature: string) => accessState.features.has(feature),
  }),
}));

const ACME = { id: 1, name: "Acme", role: "owner" };
const GLOBEX = { id: 2, name: "Globex", role: "viewer" };

function access(overrides: Partial<AccessContextResponse> = {}): AccessContextResponse {
  return {
    user_id: 7,
    email: "me@example.com",
    auth_provider: "local",
    deployment_mode: "oss",
    workspace: ACME,
    permissions: [],
    workspaces: [ACME, GLOBEX],
    features: [],
    manages_membership: true,
    ...overrides,
  };
}

function open() {
  fireEvent.click(screen.getByRole("button", { name: /^Switch workspace/ }));
}

describe("WorkspaceSwitcher", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    accessState.access = access();
    accessState.features = new Set();
    accessState.isMobile = false;
  });

  it("shows the current workspace and lists the others with the member's role", () => {
    render(<WorkspaceSwitcher />);
    expect(screen.getByRole("button", { name: /^Switch workspace/ }).textContent).toContain("Acme");

    open();
    const options = within(screen.getByRole("list", { name: "Workspaces" })).getAllByRole("button");
    expect(options.map((option) => option.textContent)).toEqual([
      expect.stringContaining("Acme"),
      expect.stringContaining("Globex"),
    ]);
    expect(options[0].getAttribute("aria-current")).toBe("true");
    expect(options[1].getAttribute("aria-current")).toBeNull();
    expect(options[1].textContent).toContain("Viewer");
  });

  it("switches workspace and restarts the app", async () => {
    switchMock.mockResolvedValue({ data: GLOBEX });
    render(<WorkspaceSwitcher />);
    open();
    fireEvent.click(screen.getByText("Globex"));

    await waitFor(() => expect(restartAppMock).toHaveBeenCalledTimes(1));
    expect(switchMock).toHaveBeenCalledWith({ body: { organization_id: 2 } });
  });

  it("stays put and says why when the switch is refused", async () => {
    switchMock.mockResolvedValue({ error: { detail: "Workspace not found" } });
    render(<WorkspaceSwitcher />);
    open();
    fireEvent.click(screen.getByText("Globex"));

    await waitFor(() => expect(toastErrorMock).toHaveBeenCalledWith("Workspace not found"));
    expect(restartAppMock).not.toHaveBeenCalled();
  });

  it("does nothing when the current workspace is picked", () => {
    render(<WorkspaceSwitcher />);
    open();
    fireEvent.click(within(screen.getByRole("list", { name: "Workspaces" })).getAllByRole("button")[0]);
    expect(switchMock).not.toHaveBeenCalled();
  });

  it("offers a new workspace only when the licence allows it", () => {
    const { unmount } = render(<WorkspaceSwitcher />);
    open();
    expect(screen.queryByText("Add another workspace")).toBeNull();
    unmount();

    accessState.features = new Set(["multi_workspace"]);
    render(<WorkspaceSwitcher />);
    open();
    fireEvent.click(screen.getByText("Add another workspace"));
    expect(screen.getByRole("dialog").textContent).toContain("Add a workspace");
  });

  it("links to invitations only for a selected workspace with permission and the feature", () => {
    accessState.access = access({ permissions: ["members.manage"] });
    const { rerender } = render(<WorkspaceSwitcher />);
    open();
    const inviteLink = () => screen.queryByRole("link", { name: "Invite members" });
    expect(inviteLink()).toBeNull();

    accessState.features.add("member_invites");
    rerender(<WorkspaceSwitcher />);
    expect(inviteLink()?.getAttribute("href")).toBe("/workspace#invitations");

    accessState.access = access({ workspace: GLOBEX, permissions: ["members.read"] });
    rerender(<WorkspaceSwitcher />);
    expect(inviteLink()).toBeNull();

    accessState.access = access({ workspace: null, permissions: ["members.manage"] });
    rerender(<WorkspaceSwitcher />);
    expect(inviteLink()).toBeNull();
  });

  it("renders the workspace list and invite link inside the mobile sidebar", () => {
    accessState.isMobile = true;
    accessState.access = access({ permissions: ["members.manage"] });
    accessState.features.add("member_invites");
    const { container } = render(<WorkspaceSwitcher />);
    open();
    within(container).getByRole("list", { name: "Workspaces" });
    within(container).getByRole("link", { name: "Invite members" });
  });

  it("renders nothing when the auth provider manages teams, or before access loads", () => {
    accessState.access = access({ manages_membership: false });
    const { container, rerender } = render(<WorkspaceSwitcher />);
    expect(container.innerHTML).toBe("");

    accessState.access = null;
    rerender(<WorkspaceSwitcher />);
    expect(container.innerHTML).toBe("");
  });
});
