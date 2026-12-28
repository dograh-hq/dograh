import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { initializeWorkspaceServices } from "@/client/sdk.gen";
import { UnsavedChangesProvider } from "@/context/UnsavedChangesContext";
import { resolveWorkflowConfigurations, type WorkflowConfigurations } from "@/types/workflow-configurations";

import { chooseMode, selectedMode, servicePanel } from "./test-helpers";
import type { ConfigurationSpec, ModelConnectionCatalog, NamedModelConfiguration, ProviderConnection } from "./types";
import { useModelConnections } from "./useModelConnections";
import { WorkflowModelConfiguration } from "./WorkflowModelConfiguration";

vi.mock("./useModelConnections", () => ({ useModelConnections: vi.fn() }));
vi.mock("@/context/AppConfigContext", () => ({ useAppConfig: () => ({ config: { deploymentMode: "oss" } }) }));
vi.mock("@/context/DograhAccountContext", () => ({ useDograhAccount: () => ({ status: "missing", refresh: vi.fn() }) }));
vi.mock("@/context/OrgConfigContext", () => ({ useOrgConfig: () => ({ orgContext: { organization_id: 42 }, loading: false, refreshConfig: vi.fn() }) }));
vi.mock("@/lib/auth", () => ({ useAuth: () => ({ user: { id: "user" }, loading: false }) }));
vi.mock("@/client/sdk.gen", () => ({ initializeWorkspaceServices: vi.fn(), getVoicesApiV1UserConfigurationsVoicesProviderGet: vi.fn(async () => ({ data: { voices: [] } })) }));

const catalog: ModelConnectionCatalog = { services: { llm: { openai: {
    title: "OpenAI", credential_fields: {}, connection_fields: {}, settings_schema: { properties: {
        model: { type: "string", title: "Model", default: "model-a" },
        temperature: { title: "Temperature", anyOf: [{ type: "number", minimum: 0, maximum: 2 }, { type: "null" }], default: 0.1 },
    } },
} }, tts: { openai: { credential_fields: {}, connection_fields: {}, settings_schema: { properties: { voice: { type: "string", title: "Voice", examples: ["Alice", "Bob"] } } } } }, stt: { openai: { credential_fields: {}, connection_fields: {}, settings_schema: { properties: { model: { type: "string", title: "Model" } } } } } } };
const connections: ProviderConnection[] = [{ uuid: "connection", name: "OpenAI Production", provider: "openai", connection_settings: {}, configured_credentials: ["api_key"], is_active: true, revision: 1 }];
const spec = (model: string, voice: string): ConfigurationSpec => ({
    version: 3, mode: "pipeline", llm: { provider_connection_uuid: "connection", settings: { model, temperature: 0.2 } },
    stt: { provider_connection_uuid: "connection", settings: { model: "transcribe" } }, tts: { provider_connection_uuid: "connection", settings: { voice } }, embeddings: null,
});
const configurations: NamedModelConfiguration[] = [
    { uuid: "Sales", name: "Sales", is_active: true, revision: 1, configuration: spec("model-a", "Alice") },
    { uuid: "Support", name: "Support", is_active: true, revision: 1, configuration: spec("model-b", "Bob") },
];

type SaveHandler = (configurations: WorkflowConfigurations, workflowName: string) => Promise<void>;

function renderCard(overrides: Parameters<typeof resolveWorkflowConfigurations>[0] = {}) {
    const onSave = vi.fn<SaveHandler>(async () => undefined);
    const card = (workflowConfigurations: WorkflowConfigurations) =>
        <UnsavedChangesProvider><WorkflowModelConfiguration workflowName="Agent" onSave={onSave} workflowConfigurations={workflowConfigurations} /></UnsavedChangesProvider>;
    const workflowConfigurations = resolveWorkflowConfigurations({ dictionary: "customer name", ...overrides });
    const { rerender } = render(card(workflowConfigurations));
    const saveAt = (index: number) => onSave.mock.calls[index] as [WorkflowConfigurations, string];
    return { onSave, workflowConfigurations, saveAt, rerender: (next: WorkflowConfigurations) => rerender(card(next)) };
}

const llmModel = () => within(servicePanel("LLM")).getByLabelText("Model") as HTMLInputElement;
const changed = {
    mode: "pipeline",
    llm: { provider_connection_uuid: "connection", settings: { model: "model-z", temperature: 0.2 } },
    stt: { provider_connection_uuid: "connection", settings: { model: "transcribe" } },
    tts: { provider_connection_uuid: "connection", settings: { voice: "Alice" } },
    embeddings: null,
    llm_fallback: { rules: [] },
} as const;

beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(useModelConnections).mockReturnValue({ catalog, connections, configurations, defaultUuid: "Sales", loading: false, error: null, reload: vi.fn(), addConnection: vi.fn() });
});

describe("workflow model configuration", () => {
    it("keeps email setup available when an unconfigured agent switches to Dograh", () => {
        vi.mocked(useModelConnections).mockReturnValue({ catalog, connections: [], configurations: [], defaultUuid: null, loading: false, error: null, reload: vi.fn(), addConnection: vi.fn() });
        const { onSave } = renderCard();
        const email = screen.getByLabelText("Email address");
        fireEvent.change(email, { target: { value: "owner@example.com" } });
        fireEvent.click(screen.getByRole("radio", { name: "Dograh" }));
        expect(screen.getByLabelText("Email address")).toBe(email);
        expect(screen.getByRole("button", { name: "Send verification code" })).toBeDefined();
        expect(onSave).not.toHaveBeenCalled();
    });

    it("only initializes workspace services on a separate explicit action", async () => {
        const refresh = vi.fn();
        const initial = vi.mocked(useModelConnections).getMockImplementation()!();
        vi.mocked(useModelConnections).mockReturnValue({ ...initial, onWorkspaceInitialized: refresh });
        vi.mocked(initializeWorkspaceServices).mockResolvedValue({ data: undefined } as never);
        const { onSave } = renderCard({ model_configuration_override: { ...changed, llm_fallback: { rules: [] } } });
        expect(initializeWorkspaceServices).not.toHaveBeenCalled();
        fireEvent.click(screen.getByText("Set up workspace services"));
        fireEvent.click(screen.getByRole("button", { name: "Initialize workspace services" }));
        await waitFor(() => expect(refresh).toHaveBeenCalledOnce());
        expect(initializeWorkspaceServices).toHaveBeenCalledWith({ body: expect.objectContaining({ llm: changed.llm, stt: changed.stt, tts: changed.tts }) });
        expect(onSave).not.toHaveBeenCalled();
    });

    it("opens inherited settings directly without changing the agent", () => {
        const { onSave } = renderCard();
        expect(screen.queryByRole("button", { name: "Send verification code" })).toBeNull();
        expect(screen.queryByRole("tab", { name: "Preset configuration" })).toBeNull();
        expect(screen.queryByLabelText("Configuration")).toBeNull();
        expect(selectedMode()).toBe("BYOK");
        expect(llmModel().value).toBe("model-a");
        expect(screen.getByLabelText("Voice").textContent).toBe("Alice");
        expect(onSave).not.toHaveBeenCalled();
    });

    it("preserves a saved per-call realtime selection on an unrelated pipeline edit", async () => {
        const realtime = { provider_connection_uuid: "connection", settings: { model: "rt", voice: "marin" } };
        const { onSave, saveAt } = renderCard({ model_configuration_override: { ...changed, realtime, llm_fallback: { rules: [] } } });
        expect(useModelConnections).toHaveBeenCalledWith({ enabled: true, includeLegacy: false });
        expect(llmModel().value).toBe("model-z");
        fireEvent.change(llmModel(), { target: { value: "model-y" } });
        await waitFor(() => expect(onSave).toHaveBeenCalledOnce(), { timeout: 2000 });
        expect(saveAt(0)[0].model_configuration_override).toMatchObject({
            mode: "pipeline", realtime, llm: { settings: { model: "model-y" } },
        });
        expect(saveAt(0)[0].dictionary).toBe("customer name");
    });

    it("can return to the original voice after the realtime switch has autosaved", async () => {
        const initial = vi.mocked(useModelConnections).getMockImplementation()!();
        vi.mocked(useModelConnections).mockReturnValue({ ...initial, catalog: {
            services: { ...catalog.services, realtime: catalog.services.llm },
        } });
        const original = { ...changed, tts: { ...changed.tts, settings: { voice: "Bob" } }, llm_fallback: { rules: [] } };
        const { onSave, saveAt, rerender } = renderCard({ model_configuration_override: original });
        chooseMode("Realtime");
        await waitFor(() => expect(onSave).toHaveBeenCalledOnce(), { timeout: 2000 });
        const saved = saveAt(0)[0];
        expect(saved.model_configuration_override).not.toHaveProperty("tts");
        rerender(saved);
        chooseMode("BYOK");
        expect(screen.getByLabelText("Voice").textContent).toBe("Bob");
        await waitFor(() => expect(onSave).toHaveBeenCalledTimes(2), { timeout: 2000 });
        expect(saveAt(1)[0].model_configuration_override).toEqual(original);
    });

    it("requires a user action before using a suggestion when a configuration is missing", async () => {
        const { onSave, saveAt } = renderCard({ model_configuration_override: { model_configuration_uuid: "missing" } });
        expect(screen.getByRole("status").textContent).toContain("unavailable");
        expect(onSave).not.toHaveBeenCalled();
        fireEvent.click(screen.getByRole("button", { name: "Use these settings" }));
        await waitFor(() => expect(onSave).toHaveBeenCalledOnce(), { timeout: 2000 });
        expect(saveAt(0)[0].model_configuration_override).not.toHaveProperty("model_configuration_uuid");
    });

    it("identifies an unavailable voice provider and leaves the saved draft alone", () => {
        const { onSave } = renderCard({ model_configuration_override: {
            ...changed, tts: { provider_connection_uuid: "retired", settings: { voice: "legacy" } }, llm_fallback: { rules: [] },
        } });
        expect(screen.getByRole("status").textContent).toContain("TTS provider is unavailable");
        expect(screen.queryByRole("button", { name: "Use these settings" })).toBeNull();
        expect(onSave).not.toHaveBeenCalled();
    });

    it("keeps a custom edit that is waiting to save while other settings are saved, and saves it on top of them", async () => {
        const { onSave, saveAt, rerender } = renderCard();
        fireEvent.change(llmModel(), { target: { value: "model-z" } });
        // Another setting is saved before the edit is.
        rerender(resolveWorkflowConfigurations({ dictionary: "customer name", max_call_duration: 600 }));
        expect(llmModel().value).toBe("model-z");
        await waitFor(() => expect(onSave).toHaveBeenCalledOnce(), { timeout: 2000 });
        expect(saveAt(0)[0].max_call_duration).toBe(600);
        expect(saveAt(0)[0].model_configuration_override).toEqual(changed);
    });

    it("shows a saved patch as custom settings and re-saves them in full", async () => {
        const { onSave, saveAt } = renderCard({ model_configuration_override: { model_configuration_uuid: "Support", tts: { settings: { voice: "Alice" } } } });
        expect(llmModel().value).toBe("model-b");
        expect(screen.getByLabelText("Voice").textContent).toBe("Alice");
        fireEvent.change(llmModel(), { target: { value: "model-z" } });
        await waitFor(() => expect(onSave).toHaveBeenCalledOnce(), { timeout: 2000 });
        const [saved] = saveAt(0);
        expect(saved.model_configuration_override).toEqual({
            mode: "pipeline",
            llm: { provider_connection_uuid: "connection", settings: { model: "model-z", temperature: 0.2 } },
            stt: { provider_connection_uuid: "connection", settings: { model: "transcribe" } },
            tts: { provider_connection_uuid: "connection", settings: { voice: "Alice" } },
            embeddings: null,
            llm_fallback: { rules: [] },
        });
    });

    it("keeps a failed edit on screen and retries it", async () => {
        const { onSave, saveAt } = renderCard();
        onSave.mockRejectedValueOnce(new Error("Provider connection not found"));
        fireEvent.change(llmModel(), { target: { value: "model-z" } });
        await waitFor(() => expect(onSave).toHaveBeenCalledOnce(), { timeout: 2000 });
        await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("Provider connection not found"));
        expect(llmModel().value).toBe("model-z");
        fireEvent.click(within(screen.getByRole("alert")).getByRole("button", { name: "Retry" }));
        await waitFor(() => expect(onSave).toHaveBeenCalledTimes(2));
        expect(saveAt(1)[0].model_configuration_override).toEqual(changed);
        await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
    });

    it("keeps Flux expressivity when an LLM edit saves an older voice-only selection", async () => {
        const initial = vi.mocked(useModelConnections).getMockImplementation()!();
        const deepgram = { ...connections[0], uuid: "speech", provider: "deepgram", name: "Deepgram" };
        const speechCatalog: ModelConnectionCatalog = { services: { ...catalog.services, tts: { deepgram: {
            credential_fields: {}, connection_fields: {}, settings_schema: { properties: {
                model: { type: "string", title: "Model", default: "aura-2", enum: ["aura-2", "flux"], default_by_voice_prefix: [["flux-", "flux"]] },
                voice: { type: "string", title: "Voice" },
                expressivity: { type: "integer", title: "Expressivity", visible_for_models: ["flux"] },
            } },
        } } } };
        vi.mocked(useModelConnections).mockReturnValue({ ...initial, catalog: speechCatalog, connections: [...connections, deepgram] });
        const tts = { provider_connection_uuid: deepgram.uuid, settings: { voice: "flux-maeve-en", expressivity: 1 } };
        const { onSave, saveAt } = renderCard({ model_configuration_override: { ...changed, tts, llm_fallback: { rules: [] } } });
        const panel = within(servicePanel("TTS"));
        expect(panel.getByLabelText("Model").textContent).toBe("flux");
        expect(panel.getByLabelText<HTMLInputElement>("Expressivity").value).toBe("1");
        fireEvent.change(llmModel(), { target: { value: "new-primary" } });
        await waitFor(() => expect(onSave).toHaveBeenCalledOnce(), { timeout: 2000 });
        expect(saveAt(0)[0].model_configuration_override?.tts).toEqual(tts);
    });

    it("cleans unchanged service and fallback settings against the current catalog on save", async () => {
        const { onSave, saveAt } = renderCard({ model_configuration_override: {
            ...changed,
            tts: { ...changed.tts, settings: { voice: "Bob", retired: true } },
            llm_fallback: { rules: [{ condition: { type: "error" }, target: {
                provider_connection_uuid: "connection", settings: { model: "backup", retired: true },
            } }] },
        } });
        fireEvent.change(screen.getByDisplayValue("model-z"), { target: { value: "new-primary" } });
        await waitFor(() => expect(onSave).toHaveBeenCalledOnce(), { timeout: 2000 });
        const saved = saveAt(0)[0].model_configuration_override;
        expect(saved?.tts?.settings).toEqual({ voice: "Bob" });
        expect(saved?.llm_fallback?.rules?.[0].target.settings).toEqual({ model: "backup" });
    });

    it("blocks autosave for a duplicate fallback until its target changes", async () => {
        vi.useFakeTimers();
        try {
            const { onSave } = renderCard({ model_configuration_override: {
                ...changed, llm: { provider_connection_uuid: "connection", settings: {} }, llm_fallback: { rules: [] },
            } });
            fireEvent.click(screen.getByText("LLM fallbacks"));
            fireEvent.click(screen.getByRole("switch", { name: "Request error" }));
            expect(screen.getByRole("alert").textContent).toContain("different connection or model");
            await act(() => vi.advanceTimersByTimeAsync(500));
            expect(onSave).not.toHaveBeenCalled();
            fireEvent.change(within(screen.getByText(/^LLM fallbacks/).parentElement!).getByLabelText("Model"), { target: { value: "backup" } });
            await act(() => vi.advanceTimersByTimeAsync(500));
            expect(onSave).toHaveBeenCalledOnce();
            expect(screen.queryByRole("alert")).toBeNull();
        } finally {
            vi.useRealTimers();
        }
    });

    it("saves a fallback in the same draft without changing the primary", async () => {
        const { onSave, saveAt } = renderCard();
        fireEvent.click(screen.getByText("LLM fallbacks"));
        fireEvent.click(screen.getByRole("switch", { name: "Request error" }));
        fireEvent.change(within(screen.getByText(/^LLM fallbacks/).parentElement!).getByLabelText("Model"), { target: { value: "backup" } });
        await waitFor(() => expect(onSave).toHaveBeenCalledOnce(), { timeout: 2000 });
        expect(saveAt(0)[0].model_configuration_override?.llm?.settings?.model).toBe("model-a");
        expect(saveAt(0)[0].model_configuration_override?.llm_fallback?.rules?.[0].target.settings?.model).toBe("backup");
    });
});
