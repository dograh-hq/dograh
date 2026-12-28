import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { PublishWorkflowPopover } from "./PublishWorkflowPopover";

const { publish, success, versions, auth } = vi.hoisted(() => ({
    publish: vi.fn(), success: vi.fn(), versions: vi.fn(), auth: { user: { id: "user" }, loading: false },
}));
vi.mock("@/components/flow/renderer/useNodeSpecs", () => ({ useNodeSpecs: () => ({ bySpecName: new Map() }) }));
vi.mock("@/lib/auth", () => ({ useAuth: () => auth }));
vi.mock("@/client/sdk.gen", () => ({
    publishWorkflowApiV1WorkflowWorkflowIdPublishPost: publish,
    getWorkflowVersionsApiV1WorkflowWorkflowIdVersionsGet: versions,
}));
vi.mock("sonner", () => ({ toast: { success } }));

const graph = (greeting: string) => ({ nodes: [{ id: "1", data: { name: "Start", greeting } }], edges: [] });
const live = { status: "published", version_number: 6, workflow_json: graph("Welcome") };
const draft = { version_number: 7, draft_revision: "reviewed", workflow_json: graph("Hello") };

async function renderPopover(canPublish = true) {
    const onPublished = vi.fn();
    const view = await act(async () =>
        render(<PublishWorkflowPopover workflowId={42} draft={draft} canPublish={canPublish} onPublished={onPublished} />));
    fireEvent.click(screen.getByRole("button", { name: "Publish" }));
    return { onPublished, ...view };
}

function publishInDialog() {
    return within(screen.getByRole("dialog")).getByRole<HTMLButtonElement>("button", { name: "Publish" });
}

function enterNotes() {
    fireEvent.change(screen.getByLabelText("Version name (optional)"), { target: { value: "  Better appointments  " } });
    fireEvent.change(screen.getByLabelText("Change description (optional)"), { target: { value: "  Added appointment confirmation.  " } });
}

describe("PublishWorkflowPopover", () => {
    beforeEach(() => {
        vi.clearAllMocks();
        window.sessionStorage.clear();
        auth.loading = false;
        versions.mockResolvedValue({ data: [live] });
    });

    it("renders the saved draft CTA immediately but waits for a fresh comparison to pulse or publish", async () => {
        const pending = Promise.withResolvers<unknown>();
        versions.mockReturnValueOnce(pending.promise);
        const props = { workflowId: 42, draft, canPublish: true, onPublished: vi.fn() };
        const view = render(<PublishWorkflowPopover {...props} defaultsLoading />);
        const trigger = screen.getByRole("button", { name: "Publish" });
        expect(trigger.classList.contains("bg-cta")).toBe(true);
        expect(trigger.classList.contains("cta-pulse")).toBe(false);
        expect(trigger.title).toBe("");
        fireEvent.click(trigger);
        expect(publishInDialog().disabled).toBe(true);
        fireEvent.submit(publishInDialog().closest("form")!);
        expect(publish).not.toHaveBeenCalled();
        await act(async () => pending.resolve({ data: [live] }));
        expect(trigger.classList.contains("bg-cta")).toBe(true);
        expect(trigger.classList.contains("cta-pulse")).toBe(false);
        expect(publishInDialog().disabled).toBe(true);
        view.rerender(<PublishWorkflowPopover {...props} defaultsLoading={false} />);
        expect(trigger.classList.contains("bg-cta")).toBe(true);
        expect(trigger.classList.contains("cta-pulse")).toBe(true);
        expect(trigger.title).toBe("1 unpublished change");
        expect(publishInDialog().disabled).toBe(false);
    });

    it("keeps an unchanged draft neutral on refresh only for the same revision", async () => {
        const props = { workflowId: 42, draft, canPublish: true, onPublished: vi.fn() };
        versions.mockResolvedValueOnce({ data: [{ ...live, workflow_json: draft.workflow_json }] });
        const first = await act(async () => render(<PublishWorkflowPopover {...props} />));
        first.unmount();

        const pending = Promise.withResolvers<unknown>();
        versions.mockReturnValueOnce(pending.promise);
        const refreshed = render(<PublishWorkflowPopover {...props} />);
        const trigger = screen.getByRole("button", { name: "Publish" });
        expect(trigger.classList.contains("bg-cta")).toBe(false);
        refreshed.rerender(<PublishWorkflowPopover {...props} draft={{ ...draft, draft_revision: "updated" }} />);
        expect(trigger.classList.contains("bg-cta")).toBe(true);
        expect(trigger.classList.contains("cta-pulse")).toBe(false);
        await act(async () => pending.resolve({ data: [live] }));
        expect(trigger.classList.contains("cta-pulse")).toBe(true);
        expect(versions).toHaveBeenCalledTimes(2);
    });

    it("uses the live comparison even if the browser blocks tab storage", async () => {
        const storage = vi.spyOn(window, "sessionStorage", "get").mockImplementation(() => {
            throw new DOMException("Storage disabled", "SecurityError");
        });
        try {
            const { onPublished } = await renderPopover();
            expect(screen.getByText("Start · Greeting")).toBeDefined();
            expect(publishInDialog().disabled).toBe(false);
            expect(onPublished).not.toHaveBeenCalled();
        } finally {
            storage.mockRestore();
        }
    });

    it("pulses only for a ready draft and keeps the count out of the button label", async () => {
        const props = { workflowId: 42, draft, canPublish: true, onPublished: vi.fn() };
        const view = render(<PublishWorkflowPopover {...props} />);
        const trigger = await screen.findByRole("button", { name: "Publish", description: "1 unpublished change" });
        expect(trigger.textContent).toBe("Publish");
        expect(trigger.classList.contains("bg-cta")).toBe(true);
        expect(trigger.classList.contains("cta-pulse")).toBe(true);
        fireEvent.click(trigger);
        expect(screen.getByText(/1 unpublished change/)).toBeDefined();
        expect(publishInDialog().classList.contains("bg-cta")).toBe(true);
        expect(publishInDialog().classList.contains("cta-pulse")).toBe(false);
        fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
        view.rerender(<PublishWorkflowPopover {...props} canPublish={false} />);
        expect(trigger.classList.contains("bg-cta")).toBe(false);
        expect(trigger.classList.contains("cta-pulse")).toBe(false);
        view.rerender(<PublishWorkflowPopover {...props} draft={{ ...draft, draft_revision: null }} />);
        expect(trigger.classList.contains("bg-cta")).toBe(false);
        expect(trigger.classList.contains("cta-pulse")).toBe(false);
        expect(publish).not.toHaveBeenCalled();
    });

    it("shows the live and saved greeting before publish and updates on another save", async () => {
        const { rerender, onPublished } = await renderPopover();
        expect(versions).toHaveBeenCalledWith(expect.objectContaining({ query: { status: "published", limit: 1 } }));
        expect(screen.getByText("Start · Greeting")).toBeDefined();
        expect(screen.getByText("Welcome")).toBeDefined();
        expect(screen.getByText("Hello")).toBeDefined();
        expect(publish).not.toHaveBeenCalled();
        rerender(<PublishWorkflowPopover workflowId={42} draft={{ ...draft, workflow_json: graph("Hi"), draft_revision: "new" }} canPublish onPublished={onPublished} />);
        expect(screen.getByText("Hi")).toBeDefined();
        expect(screen.queryByText("Hello")).toBeNull();
        expect(versions).toHaveBeenCalledOnce();
    });

    it("expands a new fallback to show its trigger, provider account, model and delay", async () => {
        const saved = { ...draft, workflow_json: live.workflow_json, workflow_configurations: {
            model_configuration_override: { llm_fallback: { rules: [{
                condition: { type: "no_output", after_ms: 900 },
                target: { provider_connection_uuid: "account-id", settings: { model: "backup", api_key: "private-key" } },
            }] } },
        } };
        render(<PublishWorkflowPopover workflowId={42} draft={saved} canPublish onPublished={vi.fn()}
            modelConnections={{ loading: false, catalog: { services: {} }, connections: [
                { uuid: "account-id", name: "Sales", provider: "external" },
            ] }} />);
        fireEvent.click(await screen.findByRole("button", { name: "Publish", description: "1 unpublished change" }));
        fireEvent.click(screen.getByRole("button", { name: /Fallback model · Slow response/, expanded: false }));
        expect(screen.getByRole("definition").textContent).toBe("Sales · backup · After 900 ms");
        expect(screen.getByRole("dialog").textContent).not.toMatch(/account-id|private-key|api_key/);
    });

    it.each(["saved", "inherited"])("offers an embeddings fix for %s settings on a document-only edit without inventing a model change", async source => {
        const models = { model_configuration_override: { mode: "pipeline" as const, embeddings: null } };
        const settings = source === "saved" ? models : {};
        versions.mockResolvedValueOnce({ data: [{ ...live, workflow_configurations: settings }] });
        const saved = { ...draft, workflow_configurations: settings, workflow_json: {
            nodes: [{ id: "1", data: { name: "Start", greeting: "Welcome", document_uuids: ["document-id"] } }], edges: [],
        } };
        const onEditModels = vi.fn();
        render(<PublishWorkflowPopover workflowId={42} draft={saved} canPublish onPublished={vi.fn()} onEditModels={onEditModels}
            configurationDefaults={source === "inherited" ? models : undefined} />);
        fireEvent.click(await screen.findByRole("button", { name: "Publish", description: "1 unpublished change" }));
        expect(screen.getByText("Start · Documents")).toBeDefined();
        expect(screen.queryByRole("heading", { name: "Models" })).toBeNull();
        expect(screen.getByText(/Enable embeddings in Model/)).toBeDefined();
        fireEvent.click(screen.getByRole("button", { name: "Edit models" }));
        expect(onEditModels).toHaveBeenCalledOnce();
        expect(publish).not.toHaveBeenCalled();
    });

    it("summarizes a mode switch, surfaces the document impact while collapsed and lets editors return to Model", async () => {
        const managed = { provider_connection_uuid: "managed", settings: {} };
        const external = { provider_connection_uuid: "external", settings: { model: "text-model" } };
        const start = { id: "start", data: { name: "Start" } };
        versions.mockResolvedValueOnce({ data: [{ ...live, workflow_json: { nodes: [start], edges: [] },
            workflow_configurations: { model_configuration_override: {
                mode: "pipeline", llm: managed, stt: managed, tts: managed, embeddings: managed,
            } },
        }] });
        const saved = { ...draft, workflow_json: {
            nodes: [start, { id: "agent", data: { name: "Agent", document_uuids: ["document-id"] } }],
            edges: [{ id: "route", source: "start", target: "agent" }],
        }, workflow_configurations: { model_configuration_override: {
            mode: "realtime" as const, llm: external, embeddings: null,
            realtime: { ...external, settings: { model: "speech-model", voice: "Taylor" } },
        } } };
        const onEditModels = vi.fn();
        render(<PublishWorkflowPopover workflowId={42} draft={saved} canPublish onPublished={vi.fn()}
            onEditModels={onEditModels} modelConnections={{ loading: false, catalog: null, connections: [
                { uuid: "managed", provider: "dograh" }, { uuid: "external", name: "Support", provider: "external" },
            ] }} />);
        const trigger = await screen.findByRole("button", { name: "Publish", description: "3 unpublished changes" });
        fireEvent.click(trigger);
        expect(screen.getByText(/3 unpublished changes/)).toBeDefined();
        expect(screen.getByText("Agent")).toBeDefined();
        expect(screen.getByText("Start → Agent")).toBeDefined();
        const group = screen.getByRole("button", { name: /Dograh → Realtime/, expanded: false });
        expect(screen.getByText(/Enable embeddings in Model/)).toBeDefined();
        expect(screen.queryByText("Speech synthesis")).toBeNull();
        fireEvent.click(group);
        expect(group.getAttribute("aria-expanded")).toBe("true");
        expect(screen.getByText("Speech synthesis")).toBeDefined();
        expect(screen.getByText(/Support · speech-model · Taylor/)).toBeDefined();
        expect(screen.getByText("Off")).toBeDefined();
        fireEvent.click(group);
        expect(screen.queryByText("Speech synthesis")).toBeNull();
        enterNotes();
        fireEvent.click(screen.getByRole("button", { name: "Edit models" }));
        expect(screen.queryByRole("dialog")).toBeNull();
        expect(onEditModels).toHaveBeenCalledOnce();
        expect(publish).not.toHaveBeenCalled();
        fireEvent.click(trigger);
        expect((screen.getByLabelText("Version name (optional)") as HTMLInputElement).value.trim()).toBe("Better appointments");
    });

    it("keeps the action neutral when changes were reverted", async () => {
        versions.mockResolvedValueOnce({ data: [{ ...live, workflow_json: draft.workflow_json }] });
        await renderPopover();
        expect(screen.getByText(/No changes to how this agent works/)).toBeDefined();
        fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
        const trigger = screen.getByRole("button", { name: "Publish" });
        expect(trigger.classList.contains("bg-cta")).toBe(false);
        expect(trigger.classList.contains("cta-pulse")).toBe(false);
        expect(trigger.getAttribute("title")).toBeNull();
    });

    it.each(["live", "draft"])("waits for the catalog when only the %s version has model settings", async side => {
        const settings = { model_configuration_override: { tts: { provider_connection_uuid: "voice-account" } } };
        versions.mockResolvedValueOnce({ data: [{ ...live, workflow_configurations: side === "live" ? settings : {} }] });
        const props = {
            workflowId: 42, canPublish: true, onPublished: vi.fn(),
            draft: { ...draft, workflow_configurations: side === "draft" ? settings : {} },
        };
        const pending = { loading: true, catalog: null, connections: [], reload: vi.fn() };
        const view = await act(async () => render(<PublishWorkflowPopover {...props} modelConnections={pending} />));
        const trigger = screen.getByRole("button", { name: "Publish" });
        expect(trigger.title).toBe("");
        fireEvent.click(trigger);
        expect(publishInDialog().disabled).toBe(true);
        fireEvent.submit(publishInDialog().closest("form")!);
        expect(publish).not.toHaveBeenCalled();
        view.rerender(<PublishWorkflowPopover {...props} modelConnections={{ ...pending, loading: false, error: "Catalog unavailable" }} />);
        expect(screen.getByRole("alert").textContent).toBe("Catalog unavailable");
        expect(publishInDialog().disabled).toBe(true);
        fireEvent.click(screen.getByRole("button", { name: "Retry" }));
        expect(pending.reload).toHaveBeenCalledOnce();
        view.rerender(<PublishWorkflowPopover {...props} modelConnections={{
            loading: false, catalog: { services: {} }, connections: [{ uuid: "voice-account", provider: "test", name: "Voice team" }],
        }} />);
        expect(publishInDialog().disabled).toBe(false);
        fireEvent.click(screen.getByRole("button", { name: /Speech synthesis/ }));
        expect(screen.getByText(/Voice team/)).toBeDefined();
        expect(versions).toHaveBeenCalledOnce();
    });

    it("waits for the model catalog before showing a count and uses it for subsequent saves", async () => {
        const settings = (speed?: number) => ({ model_configuration_override: {
            mode: "pipeline", tts: { provider_connection_uuid: "voice-account", settings: speed == null ? {} : { speed } },
        } });
        versions.mockResolvedValueOnce({ data: [{ ...live, workflow_configurations: settings() }] });
        const props = { workflowId: 42, canPublish: true, onPublished: vi.fn() };
        const saved = { ...draft, workflow_json: live.workflow_json, workflow_configurations: settings(1) };
        const { rerender } = await act(async () => render(<PublishWorkflowPopover {...props} draft={saved}
            modelConnections={{ loading: true, catalog: null, connections: [] }} />));
        const trigger = screen.getByRole("button", { name: "Publish" });
        expect(trigger.classList.contains("bg-cta")).toBe(true);
        expect(trigger.classList.contains("cta-pulse")).toBe(false);
        fireEvent.click(trigger);
        expect(screen.getByText(/Comparing with the live version/)).toBeDefined();
        expect(publishInDialog().disabled).toBe(true);
        const models = {
            loading: false, connections: [{ uuid: "voice-account", provider: "voice-provider" }],
            catalog: { services: { tts: { "voice-provider": { credential_fields: {}, connection_fields: {},
                settings_schema: { properties: { speed: { default: 1 } } } } } } },
        };
        rerender(<PublishWorkflowPopover {...props} draft={saved} modelConnections={models} />);
        expect(trigger.classList.contains("bg-cta")).toBe(false);
        expect(screen.getByText(/No changes to how this agent works/)).toBeDefined();
        expect(screen.queryByText("Speech synthesis · Speed")).toBeNull();
        rerender(<PublishWorkflowPopover {...props} draft={{ ...saved, workflow_configurations: settings(1.25) }} modelConnections={models} />);
        expect(screen.getByText("Speech synthesis · Speed")).toBeDefined();
        expect(screen.getAllByRole("definition").map(value => value.textContent)).toEqual(["1", "1.25"]);
        expect(versions).toHaveBeenCalledOnce();
    });

    it("offers a read-only review to editors without publish access", async () => {
        render(<PublishWorkflowPopover workflowId={42} draft={draft} reviewOnly canPublish onPublished={vi.fn()} />);
        const review = await screen.findByRole("button", { name: "Review", description: "1 unpublished change" });
        expect(review.classList.contains("bg-cta")).toBe(false);
        expect(review.classList.contains("cta-pulse")).toBe(false);
        fireEvent.click(review);
        expect(screen.getByText("Start · Greeting")).toBeDefined();
        expect(screen.queryByRole("button", { name: "Publish" })).toBeNull();
        expect(screen.queryByLabelText("Version name (optional)")).toBeNull();
    });

    it("waits for authentication, then lets the user retry a failed comparison", async () => {
        auth.loading = true;
        versions.mockResolvedValueOnce({ error: { detail: "Could not load versions" } });
        const { rerender, onPublished } = await renderPopover();
        expect(versions).not.toHaveBeenCalled();
        const submit = publishInDialog();
        expect(submit.disabled).toBe(true);
        auth.loading = false;
        rerender(<PublishWorkflowPopover workflowId={42} draft={draft} canPublish onPublished={onPublished} />);
        expect((await screen.findByRole("alert")).textContent).toContain("Could not load versions");
        expect(submit.disabled).toBe(true);
        fireEvent.click(screen.getByRole("button", { name: "Retry" }));
        await screen.findByText("Welcome");
        expect(submit.disabled).toBe(false);
    });

    it("does not allow a stale review to be submitted twice", async () => {
        publish.mockResolvedValueOnce({ error: { detail: "Draft changed" }, response: { status: 409 } });
        const { onPublished } = await renderPopover();
        const submit = publishInDialog();
        fireEvent.click(submit);
        expect((await screen.findByRole("alert")).textContent).toContain("Reload the editor");
        expect(submit.disabled).toBe(true);
        fireEvent.submit(submit.closest("form")!);
        expect(publish).toHaveBeenCalledOnce();
        expect(onPublished).not.toHaveBeenCalled();
    });

    it("publishes with trimmed notes and closes the popover", async () => {
        publish.mockResolvedValue({ data: { id: 7 } });
        const { onPublished } = await renderPopover();
        const submit = publishInDialog();
        expect((submit as HTMLButtonElement).disabled).toBe(false);
        expect(publish).not.toHaveBeenCalled();
        enterNotes();
        fireEvent.click(submit);
        await waitFor(() => expect(onPublished).toHaveBeenCalledOnce());
        expect(publish).toHaveBeenCalledWith({
            path: { workflow_id: 42 },
            body: { expected_draft_revision: "reviewed", version_name: "Better appointments", change_description: "Added appointment confirmation." },
        });
        expect(screen.queryByRole("dialog")).toBeNull();
        expect(success).toHaveBeenCalledOnce();
    });

    it.each([
        { name: "", description: "", expected: { version_name: null, change_description: null } },
        { name: "   ", description: "   ", expected: { version_name: null, change_description: null } },
        { name: "  New greeting  ", description: "", expected: { version_name: "New greeting", change_description: null } },
        { name: "", description: "  Updated the greeting.  ", expected: { version_name: null, change_description: "Updated the greeting." } },
    ])("publishes with optional fields: %j", async ({ name, description, expected }) => {
        publish.mockResolvedValue({ data: { id: 7 } });
        const { onPublished } = await renderPopover();
        const nameInput = screen.getByLabelText("Version name (optional)") as HTMLInputElement;
        const descriptionInput = screen.getByLabelText("Change description (optional)") as HTMLTextAreaElement;
        expect(nameInput.required).toBe(false);
        expect(descriptionInput.required).toBe(false);
        fireEvent.change(nameInput, { target: { value: name } });
        fireEvent.change(descriptionInput, { target: { value: description } });
        fireEvent.click(publishInDialog());
        await waitFor(() => expect(onPublished).toHaveBeenCalledOnce());
        expect(publish).toHaveBeenCalledWith({
            path: { workflow_id: 42 },
            body: { ...expected, expected_draft_revision: "reviewed" },
        });
    });

    it("keeps the popover and notes after API validation fails, allowing retry", async () => {
        publish.mockResolvedValueOnce({ error: { detail: [{ msg: "A node is missing its prompt" }] } });
        const { onPublished } = await renderPopover();
        enterNotes();
        fireEvent.click(publishInDialog());
        expect((await screen.findByRole("alert")).textContent).toBe("A node is missing its prompt");
        expect((screen.getByLabelText("Version name (optional)") as HTMLInputElement).value).toBe("  Better appointments  ");
        expect(onPublished).not.toHaveBeenCalled();
        expect(screen.getByRole("dialog", { name: "Publish version" })).not.toBeNull();
        expect(success).not.toHaveBeenCalled();
        publish.mockResolvedValueOnce({ data: { id: 7 } });
        fireEvent.click(publishInDialog());
        await waitFor(() => expect(onPublished).toHaveBeenCalledOnce());
    });

    it("prevents repeated submission and closing while publish is in progress", async () => {
        let resolve!: (value: unknown) => void;
        publish.mockReturnValue(new Promise((done) => { resolve = done; }));
        const { onPublished } = await renderPopover();
        enterNotes();
        const form = publishInDialog().closest("form")!;
        fireEvent.submit(form);
        fireEvent.submit(form);
        fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
        fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
        expect(screen.getByRole("dialog", { name: "Publish version" })).not.toBeNull();
        expect(publish).toHaveBeenCalledOnce();
        resolve({ data: { id: 7 } });
        await waitFor(() => expect(onPublished).toHaveBeenCalledOnce());
    });

    it("does not publish when the draft is no longer ready", async () => {
        const { rerender, onPublished } = await renderPopover();
        enterNotes();
        rerender(<PublishWorkflowPopover workflowId={42} draft={draft} canPublish={false} onPublished={onPublished} />);
        const submit = publishInDialog();
        expect((submit as HTMLButtonElement).disabled).toBe(true);
        fireEvent.submit(submit.closest("form")!);
        expect(publish).not.toHaveBeenCalled();
    });

    it("disables the trigger when the draft cannot be published", async () => {
        await renderPopover(false);
        expect((screen.getByRole("button", { name: "Publish" }) as HTMLButtonElement).disabled).toBe(true);
        expect(screen.queryByRole("dialog")).toBeNull();
        expect(publish).not.toHaveBeenCalled();
    });

    it("dismisses with Escape and returns focus to Publish", async () => {
        await renderPopover();
        expect(document.activeElement).toBe(screen.getByRole("heading", { name: "Publish version" }));
        fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
        await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
        await waitFor(() => expect(document.activeElement).toBe(screen.getByRole("button", { name: "Publish" })));
        expect(publish).not.toHaveBeenCalled();
    });
});
