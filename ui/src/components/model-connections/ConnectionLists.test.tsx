import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { archiveProviderConnection, confirmDograhEmailConnect, restoreProviderConnection, startDograhEmailConnect, verifyDograhEmailConnect } from "@/client/sdk.gen";
import { useDograhAccount } from "@/context/DograhAccountContext";
import { useOrgConfig } from "@/context/OrgConfigContext";

import ProviderConnectionsManager from "./ProviderConnectionsManager";
import type { ModelConnectionCatalog, NamedModelConfiguration, ProviderConnection } from "./types";
import { useModelConnections } from "./useModelConnections";

const { push } = vi.hoisted(() => ({ push: vi.fn() }));
const setup = vi.hoisted(() => ({ mode: "saas", canManage: true, refresh: vi.fn() }));
vi.mock("@/context/AppConfigContext", () => ({ useAppConfig: () => ({ config: { deploymentMode: setup.mode, authProvider: "stack" } }) }));
vi.mock("@/context/AccessContext", () => ({ useAccess: () => ({ can: () => setup.canManage }) }));
vi.mock("@/context/DograhAccountContext", () => ({ useDograhAccount: vi.fn() }));
vi.mock("@/lib/auth", () => ({ useAuth: () => ({ user: { id: "user", email: "person@example.com", organizationId: "org" }, loading: false }) }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));
vi.mock("@/client/sdk.gen", () => ({
    archiveProviderConnection: vi.fn(), restoreProviderConnection: vi.fn(),
    startDograhEmailConnect: vi.fn(), verifyDograhEmailConnect: vi.fn(), confirmDograhEmailConnect: vi.fn(),
}));
vi.mock("./useModelConnections", () => ({ useModelConnections: vi.fn() }));
vi.mock("@/context/OrgConfigContext", () => ({ useOrgConfig: vi.fn() }));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

const provider = { credential_fields: {}, connection_fields: {}, settings_schema: { properties: {} } };
const catalog: ModelConnectionCatalog = { services: { llm: { dograh: provider }, stt: { dograh: provider }, tts: { dograh: provider }, embeddings: { dograh: provider } } };
const connections: ProviderConnection[] = ["Primary", "Secondary"].map(name => ({ uuid: name, name, provider: "dograh", is_active: true, revision: 1, connection_settings: {}, configured_credentials: ["api_key"] }));
const service = { provider_connection_uuid: "Primary", settings: {} };
const configurations: NamedModelConfiguration[] = ["Sales", "Support"].map(name => ({ uuid: name, name, is_active: true, revision: 1, configuration: { version: 3, mode: "pipeline", llm: service, stt: service, tts: service, embeddings: service } }));
const reload = vi.fn();
const refreshConfig = vi.fn();

beforeEach(() => {
    vi.clearAllMocks();
    setup.mode = "saas";
    setup.canManage = true;
    vi.mocked(useDograhAccount).mockReturnValue({ status: "missing", isChecking: false, refresh: setup.refresh });
    vi.mocked(useModelConnections).mockReturnValue({ catalog, connections, configurations, defaultUuid: "Sales", loading: false, error: null, reload, addConnection: vi.fn() });
    vi.mocked(useOrgConfig).mockReturnValue({ refreshConfig, orgContext: { organization_id: 42 }, loading: false } as unknown as ReturnType<typeof useOrgConfig>);
    vi.mocked(restoreProviderConnection).mockResolvedValue({ data: {} } as never);
    reload.mockReset();
});

describe("Dograh email setup on Providers", () => {
    it("connects an empty self-hosted workspace and reloads provider and workspace settings", async () => {
        setup.mode = "oss";
        vi.mocked(useModelConnections).mockReturnValue({ catalog, connections: [], configurations: [], defaultUuid: null, loading: false, error: null, reload, addConnection: vi.fn() });
        vi.mocked(startDograhEmailConnect).mockResolvedValue({ data: { device_code: "device", expires_in: 600 } } as never);
        vi.mocked(verifyDograhEmailConnect).mockResolvedValue({ data: { selected_team: { id: "team" } } } as never);
        vi.mocked(confirmDograhEmailConnect).mockResolvedValue({ data: { status: "connected" } } as never);
        render(<ProviderConnectionsManager />);
        expect(screen.getByRole("link", { name: "Add Provider" })).toBeDefined();
        expect(startDograhEmailConnect).not.toHaveBeenCalled();
        fireEvent.click(screen.getByRole("button", { name: "Send verification code" }));
        fireEvent.change(await screen.findByLabelText("Verification code"), { target: { value: "123456" } });
        fireEvent.click(screen.getByRole("button", { name: "Verify email" }));
        await waitFor(() => expect(reload).toHaveBeenCalledOnce());
        expect(confirmDograhEmailConnect).toHaveBeenCalledWith(expect.objectContaining({ body: { device_code: "device", team_id: "team" } }));
        expect(refreshConfig).toHaveBeenCalledOnce();
        expect(setup.refresh).toHaveBeenCalledOnce();
    });

    it("offers reconnection for an invalid key", () => {
        setup.mode = "oss";
        vi.mocked(useDograhAccount).mockReturnValue({ status: "invalid", isChecking: false, refresh: setup.refresh });
        render(<ProviderConnectionsManager />);
        expect(screen.getByText(/verify your email to reconnect/i)).toBeDefined();
    });

    it.each(["connected", "loading", "unknown"] as const)("does not offer setup when status is %s", status => {
        setup.mode = "oss";
        vi.mocked(useDograhAccount).mockReturnValue({ status, isChecking: false, refresh: setup.refresh });
        render(<ProviderConnectionsManager />);
        expect(screen.queryByRole("button", { name: "Send verification code" })).toBeNull();
    });

    it.each([["saas", true], ["oss", false]] as const)("skips setup and account lookup for %s with manage permission %s", (mode, canManage) => {
        setup.mode = mode;
        setup.canManage = canManage;
        render(<ProviderConnectionsManager />);
        expect(useDograhAccount).not.toHaveBeenCalled();
        expect(screen.queryByRole("button", { name: "Send verification code" })).toBeNull();
    });
});

describe("provider connections", () => {
    it("links each provider's name to its edit page, with the row actions outside the link", () => {
        render(<ProviderConnectionsManager />);
        expect(screen.getByRole("link", { name: "Add Provider" }).getAttribute("href")).toBe("/provider-connections/new");
        expect(screen.getAllByRole("link", { name: "Edit" })[0].getAttribute("href")).toBe("/provider-connections/Primary");
        expect(screen.queryByRole("dialog")).toBeNull();
        const name = screen.getByRole("link", { name: "Primary" });
        expect(name.getAttribute("href")).toBe("/provider-connections/Primary");
        expect(name.contains(screen.getAllByRole("button", { name: "Archive" })[0])).toBe(false);
        expect(screen.queryByRole("link", { name: "Edit Primary" })).toBeNull();
        expect(push).not.toHaveBeenCalled();
    });

    it("hides the archive section when there are no archived items", () => {
        render(<ProviderConnectionsManager />);
        expect(screen.queryByRole("button", { name: "Toggle Archived" })).toBeNull();
        expect(useModelConnections).toHaveBeenCalledWith({ includeArchived: true });
    });

    it("shows collapsed archived providers and restores them to the active list", async () => {
        const activeState = vi.mocked(useModelConnections).getMockImplementation()!();
        const archived = { ...connections[1], uuid: "archived", name: "Archived item", is_active: false };
        const key = "connections";
        const archivedState = { ...activeState, [key]: [...activeState[key], archived] };
        vi.mocked(useModelConnections).mockReturnValue(archivedState);
        reload.mockImplementation(async () => {
            vi.mocked(useModelConnections).mockReturnValue({ ...activeState, [key]: [...activeState[key], { ...archived, is_active: true }] });
        });
        render(<ProviderConnectionsManager />);
        expect(screen.queryByText("Archived item")).toBeNull();
        const toggle = screen.getByRole("button", { name: "Toggle Archived" });
        expect(toggle.textContent).toContain("1");
        expect(toggle.getAttribute("aria-expanded")).toBe("false");
        fireEvent.click(toggle);
        expect(screen.getByText("Archived item")).toBeDefined();
        expect(screen.getAllByRole("link", { name: "Edit" })).toHaveLength(2);
        fireEvent.click(screen.getByRole("button", { name: "Restore" }));
        await waitFor(() => expect(refreshConfig).toHaveBeenCalledOnce());
        expect(restoreProviderConnection).toHaveBeenCalledWith({ path: { connection_uuid: "archived" } });
        await waitFor(() => expect(screen.queryByRole("button", { name: "Toggle Archived" })).toBeNull());
        expect(screen.getByText("Archived item")).toBeDefined();
        expect(screen.getAllByRole("link", { name: "Edit" })).toHaveLength(3);
    });

    it("keeps a failed restore in the archive and shows the server error", async () => {
        const state = vi.mocked(useModelConnections).getMockImplementation()!();
        vi.mocked(useModelConnections).mockReturnValue({ ...state, connections: [{ ...connections[1], is_active: false }] });
        vi.mocked(restoreProviderConnection).mockResolvedValue({ error: { detail: "Provider connection not found" } } as never);
        render(<ProviderConnectionsManager />);
        fireEvent.click(screen.getByRole("button", { name: "Toggle Archived" }));
        fireEvent.click(screen.getByRole("button", { name: "Restore" }));
        expect((await screen.findByRole("alert")).textContent).toContain("Provider connection not found");
        expect(reload).not.toHaveBeenCalled();
        expect(screen.getByText("Secondary")).toBeDefined();
    });

    it("shows newly archived providers in the archive section", async () => {
        const state = vi.mocked(useModelConnections).getMockImplementation()!();
        const key = "connections";
        const item = state[key][1];
        const archiveItem = archiveProviderConnection;
        vi.mocked(archiveItem).mockResolvedValue({ data: undefined } as never);
        reload.mockImplementation(async () => {
            vi.mocked(useModelConnections).mockReturnValue({ ...state, [key]: state[key].map(current => ({ ...current, is_active: current.uuid !== item.uuid })) });
        });
        render(<ProviderConnectionsManager />);
        fireEvent.click(screen.getAllByRole("button", { name: "Archive" })[1]);
        expect(push).not.toHaveBeenCalled();
        expect(screen.getByRole("dialog").textContent).toContain("draft and published versions");
        expect(screen.getByRole("dialog").textContent).toContain("campaign is pinned");
        fireEvent.click(screen.getAllByRole("button", { name: "Archive" }).at(-1)!);
        await waitFor(() => expect(refreshConfig).toHaveBeenCalledOnce());
        expect(archiveItem).toHaveBeenCalledWith({ path: { connection_uuid: item.uuid } });
        expect(screen.queryByText(item.name)).toBeNull();
        fireEvent.click(screen.getByRole("button", { name: "Toggle Archived" }));
        expect(screen.getByText(item.name)).toBeDefined();
    });
});
