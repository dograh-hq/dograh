import { fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { LLMFallbackEditor } from "./LLMFallbackEditor";
import { selectOption } from "./test-helpers";
import type { ModelConnectionCatalog, NamedModelConfiguration, ProviderConnection } from "./types";

vi.mock("@/client/sdk.gen", () => ({ getVoicesApiV1UserConfigurationsVoicesProviderGet: vi.fn() }));
vi.mock("@/lib/auth", () => ({ useAuth: () => ({ user: { id: "user" }, loading: false }) }));

const entry = (model: string) => ({ credential_fields: {}, connection_fields: {}, settings_schema: { properties: {
    model: { type: "string", title: "Model", default: model }, temperature: { type: "number", title: "Temperature", default: 0.1 },
} } });
const catalog: ModelConnectionCatalog = { services: { llm: { google: entry("gemini-3.5-flash"), openai: entry("gpt-4.1"), dograh: entry("default") } } };
const connections: ProviderConnection[] = ["google", "openai", "dograh"].map(provider => ({ uuid: provider, name: provider, provider, is_active: true, revision: 1, configured_credentials: ["api_key"], connection_settings: {} }));
connections.push({ ...connections[0], uuid: "google-backup", name: "Google backup" });
const saved: NamedModelConfiguration = { uuid: "sales", name: "Sales", is_active: true, revision: 7, configuration: { version: 3, mode: "pipeline", llm: { provider_connection_uuid: "google", settings: { model: "gemini-3.5-flash" } }, stt: { provider_connection_uuid: "stt", settings: { model: "existing-transcriber" } }, tts: { provider_connection_uuid: "tts", settings: {} } } };
const onChange = vi.fn();

function renderEditor(initial = saved, available = connections) {
    function Editor() {
        const [configuration, setConfiguration] = useState(initial.configuration);
        return <LLMFallbackEditor configuration={configuration} catalog={catalog} connections={available}
            onChange={next => { setConfiguration(next); onChange(next); }} />;
    }
    render(<Editor />);
    fireEvent.click(screen.getByText("LLM fallbacks", { exact: false }));
}

beforeEach(() => vi.clearAllMocks());

describe("LLM fallback editor", () => {
    it("requires a different model when the primary is the only connection", () => {
        renderEditor(saved, [connections[0]]);
        fireEvent.click(screen.getByRole("switch", { name: "Request error" }));
        expect(screen.getByRole("alert").textContent).toContain("different connection or model");
        fireEvent.change(screen.getByLabelText("Model"), { target: { value: "another-model" } });
        expect(screen.queryByRole("alert")).toBeNull();
    });
    it("edits two independent conditions and provider targets in the agent draft", async () => {
        renderEditor();
        fireEvent.click(screen.getByRole("switch", { name: "Slow response" }));
        fireEvent.change(screen.getByLabelText("Wait before starting fallback (ms)"), { target: { value: "750" } });
        fireEvent.change(screen.getByLabelText("Model"), { target: { value: "gpt-4.1-mini" } });
        fireEvent.click(screen.getByRole("switch", { name: "Request error" }));
        // Give each rule its own external target; Dograh manages its own fallbacks.
        const selectors = screen.getAllByLabelText("Provider connection");
        fireEvent.keyDown(selectors[1], { key: "ArrowDown" });
        expect(screen.queryByRole("option", { name: /dograh/i })).toBeNull();
        fireEvent.click(screen.getByRole("option", { name: "Google backup · google" }));
        const body = onChange.mock.calls.at(-1)?.[0];
        expect(body?.llm_fallback).toEqual({ version: 1, rules: [
            { condition: { type: "no_output", after_ms: 750 }, target: { provider_connection_uuid: "openai", settings: { model: "gpt-4.1-mini", temperature: 0.1 } } },
            { condition: { type: "error" }, target: { provider_connection_uuid: "google-backup", settings: { model: "gemini-3.5-flash", temperature: 0.1 } } },
        ] });
        expect(body?.llm).toEqual(saved.configuration.llm);
        expect(body?.stt).toEqual(saved.configuration.stt);
    });

    it.each([99, 10001, 750.5])("rejects delay %s with browser validity", value => {
        renderEditor();
        fireEvent.click(screen.getByRole("switch", { name: "Slow response" }));
        const delay = screen.getByLabelText("Wait before starting fallback (ms)") as HTMLInputElement;
        fireEvent.change(delay, { target: { value: String(value) } });
        expect(delay.checkValidity()).toBe(false);
    });

    it("can remove a saved rule and explicitly disable fallback", async () => {
        const enabled: NamedModelConfiguration = { ...saved, configuration: { ...saved.configuration, llm_fallback: { version: 1, rules: [{ condition: { type: "error" }, target: { provider_connection_uuid: "openai", settings: {} } }] } } };
        renderEditor(enabled);
        fireEvent.click(screen.getByRole("switch", { name: "Request error" }));
        expect(onChange.mock.calls.at(-1)?.[0].llm_fallback).toEqual({ version: 1, rules: [] });
    });

    it("resets provider settings when the target provider changes", () => {
        renderEditor();
        fireEvent.click(screen.getByRole("switch", { name: "Request error" }));
        selectOption("Provider connection", "google · google");
        expect((screen.getByLabelText("Model") as HTMLInputElement).value).toBe("gemini-3.5-flash");
    });
});
