import { describe, expect, it } from "vitest";

import type { ModelConfigurationOverride, NodeSpec, WorkflowResponse } from "@/client/types.gen";
import { resolveWorkflowConfigurations } from "@/types/workflow-configurations";

import { buildPublishChanges, draftForReview, type PublishDraft, publishModelWarning, type ReviewModelConnections } from "./publishReview";

const start = { id: "start", type: "startCall", data: { name: "Welcome", greeting: "Hi" } };
const help = { id: "agent", type: "agentNode", data: { name: "Support", prompt: "Help the caller" } };
const route = { id: "e1", source: "start", target: "agent", data: { condition: "Always" } };
const live: PublishDraft = { version_number: 2, workflow_json: { nodes: [start, help], edges: [route] } };

const defaults = {
    llm: { model: "default" },
    stt: { model: "default", language: "multi" },
    tts: { model: "default", voice: "default", speed: 1 },
    embeddings: { model: "dograh_embedding_v1" },
};
const models: ReviewModelConnections = {
    loading: false,
    connections: [{ uuid: "account", provider: "dograh" }],
    catalog: { services: Object.fromEntries(Object.entries(defaults).map(([role, fields]) => [role, {
        dograh: { credential_fields: {}, connection_fields: {}, settings_schema: {
            properties: Object.fromEntries(Object.entries(fields).map(([name, value]) => [name, { default: value }])),
        } },
    }])) },
};
const external = { credential_fields: {}, connection_fields: {}, title: "Example", settings_schema: {
    properties: { model: { default: "text-model" }, temperature: { default: 0.2 } },
} };
const allProviders: ReviewModelConnections = {
    ...models,
    connections: [
        ...models.connections,
        { uuid: "external-id", name: "Support", provider: "external" },
        { uuid: "second-id", name: "Sales", provider: "external" },
    ],
    catalog: { services: {
        ...models.catalog!.services,
        llm: { ...models.catalog!.services.llm, external },
        realtime: { external },
    } },
};
const realtime = {
    mode: "realtime" as const, embeddings: null, llm_fallback: { rules: [] },
    llm: { provider_connection_uuid: "external-id", settings: { model: "text-model", temperature: 0.2 } },
    realtime: { provider_connection_uuid: "external-id", settings: { model: "speech-model", voice: "Taylor", api_key: "private-value" } },
};
function modelSnapshot(explicit: boolean, speech: Record<string, unknown> = {}, overrides: ModelConfigurationOverride = {}): PublishDraft {
    const services = Object.fromEntries(Object.entries(defaults).map(([role, fields]) => [role, {
        provider_connection_uuid: "account",
        settings: { ...(explicit && fields), ...(role === "tts" && speech) },
    }]));
    return { ...live, version_number: explicit ? 3 : 2, workflow_configurations: {
        model_configuration_override: { mode: "pipeline", llm_fallback: { rules: [] }, ...services, ...overrides },
    } };
}

describe("publish review", () => {
    it("counts a mode switch once, keeping the service differences and defaults available for review", () => {
        const previous = { ...modelSnapshot(false), workflow_json: { nodes: [start], edges: [] } };
        const draft = { ...live, version_number: 3, workflow_configurations: { model_configuration_override: realtime } };
        const changes = buildPublishChanges(previous, draft, null, undefined, allProviders);
        expect(changes).toMatchObject([
            { section: "Steps", title: "Support", action: "Added" },
            { section: "Connections", title: "Welcome → Support", action: "Added" },
            { section: "Models", title: "Dograh → Realtime", action: "Updated" },
        ]);
        const mode = changes[2];
        expect(publishModelWarning(draft)).toBeUndefined();
        expect(mode.details).toHaveLength(7);
        expect(mode.details).toEqual(expect.arrayContaining([
            expect.objectContaining({ title: "Language model · Provider account", before: "Dograh", after: "Support" }),
            expect.objectContaining({ title: "Language model · Model", before: "Provider default", after: "text-model (default)" }),
            expect.objectContaining({ title: "Language model · Temperature", after: "0.2 (default)" }),
            expect.objectContaining({ title: "Transcription", action: "Removed", after: "Handled by Realtime" }),
            expect.objectContaining({ title: "Speech synthesis", action: "Removed", after: "Handled by Realtime" }),
            expect.objectContaining({ title: "Realtime", after: "Support · speech-model · Taylor" }),
            expect.objectContaining({ title: "Embeddings", after: "Off" }),
        ]));
        expect(JSON.stringify(changes)).not.toMatch(/external-id|private-value/);
        expect(buildPublishChanges(draft, previous, null, undefined, allProviders).at(-1)?.title).toBe("Realtime → Dograh");
        expect(buildPublishChanges(previous, { ...draft, workflow_configurations: previous.workflow_configurations },
            null, undefined, allProviders)).toEqual(changes.slice(0, 2));
    });

    it("keeps changed fallbacks visible alongside a mode switch and skips unchanged rules", () => {
        const target = { provider_connection_uuid: "second-id", settings: { model: "backup" } };
        const fallback = (after_ms: number) => ({ rules: [{ condition: { type: "no_output" as const, after_ms }, target }] });
        const previous = modelSnapshot(false, {}, { llm: realtime.llm, llm_fallback: fallback(1500) });
        const review = (delay: number) => buildPublishChanges(previous, { ...live, workflow_configurations: {
            model_configuration_override: { ...realtime, llm_fallback: fallback(delay) },
        } }, null, undefined, allProviders);
        const changes = review(800);
        expect(changes).toMatchObject([
            { title: "BYOK → Realtime", action: "Updated" },
            { title: "Fallback model · Slow response", action: "Updated",
                before: "Sales · backup · After 1500 ms · Temperature 0.2", after: "Sales · backup · After 800 ms · Temperature 0.2" },
        ]);
        expect(changes[0].details?.some(row => row.title.includes("Fallback"))).toBe(false);
        expect(review(1500)).toEqual([changes[0]]);
    });

    it("compares fallbacks by condition with account names, model defaults and delay, without raw connection data", () => {
        const slow = { condition: { type: "no_output" as const }, target: { provider_connection_uuid: "external-id" } };
        const error = { condition: { type: "error" as const }, target: { provider_connection_uuid: "second-id" } };
        const previous = modelSnapshot(false, {}, { llm_fallback: { rules: [slow, error] } });
        const reordered = modelSnapshot(false, {}, { llm_fallback: { version: 1, rules: [error, {
            condition: { ...slow.condition, after_ms: 1500 }, target: { ...slow.target, settings: { model: "text-model", temperature: 0.2 } },
        }] } });
        expect(buildPublishChanges(previous, reordered, null, undefined, allProviders)).toEqual([]);

        const next = modelSnapshot(false, {}, { llm_fallback: { rules: [{
            condition: { ...slow.condition, after_ms: 800 }, target: { ...error.target, settings: {
                model: "backup", temperature: 0.4, api_key: "private-value", credentials: { token: "private-token" },
            } },
        }] } });
        const changes = buildPublishChanges(previous, next, null, undefined, allProviders);
        expect(changes).toEqual([
            { section: "Models", action: "Updated", title: "Fallback model · Slow response",
                before: "Support · text-model · After 1500 ms · Temperature 0.2", after: "Sales · backup · After 800 ms · Temperature 0.4" },
            { section: "Models", action: "Removed", title: "Fallback model · Request error",
                before: "Sales · text-model · Temperature 0.2" },
        ]);
        expect(JSON.stringify(changes)).not.toMatch(/private|api_key|credentials|external-id|second-id/);
        expect(buildPublishChanges(next, previous, null, undefined, allProviders).at(-1)).toMatchObject({
            title: "Fallback model · Request error", action: "Added", after: "Sales · text-model · Temperature 0.2",
        });
    });

    it("checks the final draft for documents with embeddings explicitly off, independent of the diff", () => {
        const graph = { nodes: [{ ...help, data: { ...help.data, document_uuids: ["indexed"] } }], edges: [] };
        const draft = { ...modelSnapshot(false, {}, { embeddings: null }), workflow_json: graph };
        expect(publishModelWarning(draft)).toMatch(/Enable embeddings/);
        expect(buildPublishChanges(draft, draft)).toEqual([]);
        expect(publishModelWarning({ ...modelSnapshot(false), workflow_json: graph })).toBeUndefined();
        expect(publishModelWarning({ ...live, workflow_json: graph })).toBeUndefined();
        const disabled = { model_configuration_override: { embeddings: null } };
        expect(publishModelWarning({ ...live, workflow_json: graph }, disabled)).toMatch(/Enable embeddings/);
        expect(publishModelWarning({ ...modelSnapshot(false), workflow_json: graph }, disabled)).toBeUndefined();
        expect(publishModelWarning({ ...draft, workflow_json: live.workflow_json })).toBeUndefined();
    });

    it("treats an inferred voice family and its explicit model as the same selection", () => {
        const speech: ReviewModelConnections = {
            loading: false, connections: [{ uuid: "speech", provider: "deepgram" }],
            catalog: { services: { tts: { deepgram: {
                credential_fields: {}, connection_fields: {}, settings_schema: { properties: {
                    model: { default: "aura-2", default_by_voice_prefix: [["flux-", "flux"]] },
                } },
            } } } },
        };
        const version = (settings: Record<string, unknown>) => modelSnapshot(false, {}, {
            tts: { provider_connection_uuid: "speech", settings: { voice: "flux-maeve-en", ...settings } },
        });
        expect(buildPublishChanges(version({}), version({ model: "flux" }), null, undefined, speech)).toEqual([]);
    });

    it("distinguishes Dograh and BYOK even when both use the pipeline format", () => {
        const previous = modelSnapshot(false);
        const byok = modelSnapshot(false, {}, { llm: realtime.llm });
        const changes = buildPublishChanges(previous, byok, null, undefined, allProviders);
        expect(changes).toMatchObject([{ title: "Dograh → BYOK", action: "Updated" }]);
        expect(changes[0].details).toHaveLength(3);
    });

    it("keeps an account-only switch to one row even if the new account writes out identical defaults", () => {
        const saved = (uuid: string, settings: Record<string, unknown>) => ({ ...live, workflow_configurations: {
            model_configuration_override: { ...realtime, llm: { provider_connection_uuid: uuid, settings } },
        } });
        const previous = saved("external-id", {});
        const next = saved("second-id", realtime.llm.settings);
        expect(buildPublishChanges(previous, next, null, undefined, allProviders)).toEqual([{
            section: "Models", title: "Language model · Provider account", action: "Updated", before: "Support", after: "Sales",
        }]);
        const change = buildPublishChanges(previous, saved("second-id", { temperature: 0.8 }), null, undefined, allProviders);
        expect(change).toMatchObject([{ title: "Language model · Support → Sales", details: [
            { before: "Support", after: "Sales" }, { before: "0.2 (default)", after: "0.8" },
        ] }]);
    });

    it("keeps independent model changes separate and previews language hints", () => {
        const previous = modelSnapshot(false);
        const next = modelSnapshot(false, { voice: "Taylor" }, {
            stt: { provider_connection_uuid: "account", settings: { language_hints: ["en", "es"] } },
        });
        expect(buildPublishChanges(previous, next, null, undefined, models)).toMatchObject([
            { title: "Transcription · Language hints", after: "en, es" }, { title: "Speech synthesis · Voice", after: "Taylor" },
        ]);
    });

    it("ignores all seven Dograh defaults written out on save, in either direction", () => {
        const implicit = modelSnapshot(false), explicit = modelSnapshot(true);
        expect(buildPublishChanges(implicit, explicit, null, undefined, models)).toEqual([]);
        expect(buildPublishChanges(explicit, implicit, null, undefined, models)).toEqual([]);
        // Without the account we cannot verify the defaults. Keep the saved differences visible.
        expect(buildPublishChanges(implicit, explicit, null, undefined, { ...models, connections: [] })).toHaveLength(7);
    });

    it("compares a real edit or reset against the implicit provider value", () => {
        expect(buildPublishChanges(modelSnapshot(false), modelSnapshot(true, { voice: "Taylor" }), null, undefined, models)).toEqual([
            { section: "Models", action: "Updated", title: "Speech synthesis · Voice", before: "default", after: "Taylor" },
        ]);
        expect(buildPublishChanges(modelSnapshot(true, { speed: 1.25 }), modelSnapshot(false), null, undefined, models)).toEqual([
            { section: "Models", action: "Updated", title: "Speech synthesis · Speed", before: "1.25", after: "1" },
        ]);
    });

    it("keeps account changes and legacy overrides visible", () => {
        const snapshot = (uuid: string, settings: Record<string, unknown>, mode?: string) => ({ ...live, workflow_configurations: {
            model_configuration_override: { mode, tts: { provider_connection_uuid: uuid, settings } },
        } });
        expect(buildPublishChanges(snapshot("account", {}, "pipeline"), snapshot("other", {}, "pipeline"), null, undefined, models))
            .toMatchObject([{ title: "Speech synthesis · Provider account", action: "Updated" }]);
        expect(buildPublishChanges(snapshot("account", {}), snapshot("account", { speed: 1 }), null, undefined, models))
            .toMatchObject([{ title: "Speech synthesis · Speed", action: "Added" }]);
    });

    it("ignores canvas movement, selection, ordering and editor defaults", () => {
        const specs = new Map([["agentNode", { properties: [{ name: "allow_interrupt", default: true }] } as NodeSpec]]);
        expect(buildPublishChanges(live, {
            version_number: 3,
            workflow_json: {
                viewport: { zoom: 2 },
                nodes: [
                    { ...help, data: { ...help.data, allow_interrupt: true, invalid: false }, position: { x: 1, y: 2 } },
                    { ...start, selected: true, data: { ...start.data, allow_interrupt: false } },
                ],
                edges: [{ ...route, type: "custom", animated: true }],
            },
            workflow_configurations: resolveWorkflowConfigurations(null),
        }, null, specs)).toEqual([]);
    });

    it("ignores legacy start-step selection and drag flags while keeping real draft edits", () => {
        const oldStart = { ...start, data: { ...start.data, selected: false, dragging: false } };
        const savedStart = { ...start, selected: true, dragging: false };
        const settings = (voice: string, hints: string[]) => ({ model_configuration_override: {
            stt: { settings: { language_hints: hints } },
            tts: { settings: { voice } },
        } });
        const previous = { version_number: 2, workflow_json: { nodes: [oldStart], edges: [] }, workflow_configurations: settings("Alex", ["en"]) };
        const draft = { ...previous, version_number: 3, workflow_json: { nodes: [savedStart], edges: [] } };
        expect(buildPublishChanges(previous, draft)).toEqual([]);
        expect(buildPublishChanges(draft, previous)).toEqual([]);
        expect(buildPublishChanges(previous, {
            ...draft, workflow_json: { nodes: [savedStart, help], edges: [route] }, workflow_configurations: settings("Taylor", ["en", "es"]),
        })).toMatchObject([
            { section: "Steps", action: "Added", title: "Support" },
            { section: "Connections", action: "Added", title: "Welcome → Support" },
            { section: "Models", action: "Updated", title: "Transcription · Language hints" },
            { section: "Models", action: "Updated", title: "Speech synthesis · Voice" },
        ]);
    });

    it("uses step names and distinguishes updated prompts, new steps and rerouted calls", () => {
        const end = { id: "end", type: "endCall", data: { name: "Goodbye", prompt: "Say goodbye" } };
        const changes = buildPublishChanges(live, { version_number: 3, workflow_json: {
            nodes: [start, { ...help, data: { ...help.data, prompt: "Ask for the order number" } }, end],
            edges: [{ ...route, target: "end" }],
        } });
        expect(changes).toHaveLength(3);
        expect(changes).toContainEqual(expect.objectContaining({ title: "Support · Prompt", before: "Help the caller", after: "Ask for the order number" }));
        expect(changes).toContainEqual(expect.objectContaining({ title: "Goodbye", action: "Added", after: "Say goodbye" }));
        expect(changes).toContainEqual(expect.objectContaining({ title: "Route", before: "Welcome → Support", after: "Welcome → Goodbye" }));
    });

    it("shows removed steps, connections and variables without sample values", () => {
        const changes = buildPublishChanges({ ...live, template_context_variables: { customer: "Private data" } },
            { version_number: 3, workflow_json: { nodes: [start], edges: [] } });
        expect(changes.map(change => change.title)).toEqual(["Support", "Welcome → Support", "customer"]);
        expect(changes.every(change => change.action === "Removed")).toBe(true);
        expect(JSON.stringify(changes)).not.toContain("Private data");
    });

    it("shows the actual model, voice and timeout edits without unrelated settings", () => {
        const models = (model: string, voice: string) => ({ llm: { settings: { model } }, tts: { settings: { voice } } });
        const changes = buildPublishChanges({
            ...live, workflow_configurations: { model_configuration_override: models("old", "Alex") },
        }, {
            ...live, workflow_configurations: {
                ...resolveWorkflowConfigurations(null), max_call_duration: 600,
                model_configuration_override: models("new", "Taylor"),
            },
        });
        expect(changes).toEqual([
            { section: "Models", action: "Updated", title: "Language model · Model", before: "old", after: "new" },
            { section: "Models", action: "Updated", title: "Speech synthesis · Voice", before: "Alex", after: "Taylor" },
            { section: "Settings", action: "Updated", title: "Maximum call duration", before: "300 s", after: "600 s" },
        ]);
    });

    it("keeps private fields out of the before-and-after text", () => {
        const snapshot = (secret: string) => ({
            ...live,
            workflow_json: { nodes: [{ ...start, data: { ...start.data, qa_api_key: secret, custom_headers: [{ value: secret }], endpoint_url: secret } }] },
            workflow_configurations: { voicemail_detection: { api_key: secret } },
            template_context_variables: { customer: secret },
        });
        const changes = buildPublishChanges(snapshot("old-private"), snapshot("new-private"));
        expect(changes).toHaveLength(5);
        expect(JSON.stringify(changes)).not.toContain("private");
    });

    it("uses only the persisted draft and its revision", () => {
        const workflow = { workflow_definition: live.workflow_json, version_status: "draft", version_number: 3, draft_revision: "rev" } as WorkflowResponse;
        expect(draftForReview(workflow)).toMatchObject({ workflow_json: live.workflow_json, draft_revision: "rev" });
        expect(draftForReview({ ...workflow, version_status: "published" })).toBeUndefined();
    });
});
