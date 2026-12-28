import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { FlowNode } from "@/components/flow/types";
import { UnsavedChangesProvider, useUnsavedChanges } from "@/context/UnsavedChangesContext";
import { resolveWorkflowConfigurations } from "@/types/workflow-configurations";

import { describeVariables, EditorSetup, type EditorView, isEditorView, referencedVariables } from "./EditorSetup";

const model = { summary: "model-a / Alice", dirty: false, pendingSave: false };
const sections = { dirty: false };
vi.mock("@/components/workflow-builder/WorkflowBuilder", () => ({ WorkflowBuilder: ({ workflowId }: { workflowId: number }) => <input aria-label="Builder message" data-workflow={workflowId} /> }));
vi.mock("@/components/model-connections/useWorkflowModelOverride", () => ({ useWorkflowModelOverride: () => model }));
vi.mock("@/components/flow/renderer", () => ({ useNodeSpecs: () => ({ platformVariables: ["workflow_run_id"], preCallFetchVariables: ["agent_id", "workflow_run_id", "caller_number", "called_number"], loading: false, error: null }) }));
vi.mock("@/components/model-connections/WorkflowModelPicker", () => ({ WorkflowModelPicker: () => <div>Model picker</div> }));
vi.mock("../settings/WorkflowSettingsSections", async () => {
    const { useUnsavedChanges } = await import("@/context/UnsavedChangesContext");
    return {
        TemplateVariablesSection: () => <div>Variables form</div>,
        WorkflowSettingsSections: ({ hide }: { hide: string[] }) => {
            useUnsavedChanges("general", sections.dirty);
            return <div>Sections without {hide.join(", ")}</div>;
        },
    };
});

const nodes = [{ id: "start", type: "start", position: { x: 0, y: 0 }, data: { prompt: "Greet {{ customer_name }} about {{order_id}}" } }] as FlowNode[];

function DirtyCanvas() {
    useUnsavedChanges("canvas", true);
    return null;
}

function renderSetup(view: EditorView, overrides: Partial<Parameters<typeof EditorSetup>[0]> = {}, dirtyCanvas = false) {
    const onViewChange = vi.fn();
    const onSavingChange = vi.fn();
    const element = (activeView: EditorView) => <UnsavedChangesProvider>{dirtyCanvas && <DirtyCanvas />}<EditorSetup
        modelConnections={{ catalog: null, connections: [], configurations: [], defaultUuid: null, loading: true, error: null, reload: vi.fn(), addConnection: vi.fn() }}
        view={activeView} onViewChange={onViewChange} onSavingChange={onSavingChange} workflowId={12} workflowName="Agent" workflowUuid="agent-uuid" nodes={nodes}
        workflowConfigurations={resolveWorkflowConfigurations(null)} templateContextVariables={{ customer_name: "Ada" }} dictionary=""
        defaultCallDispositions={[]} defaultAnswerClassifierPrompt="" textChatInactivityTimeoutConstraints={null} widgetTextDefaults={null}
        saveWorkflowConfigurations={vi.fn(async () => undefined)} saveTemplateContextVariables={vi.fn(async () => undefined)} saveDictionary={vi.fn(async () => undefined)}
        {...overrides}
    /></UnsavedChangesProvider>;
    const result = render(element(view));
    return { onViewChange, onSavingChange, setView: (next: EditorView) => result.rerender(element(next)) };
}

const tab = (name: RegExp) => within(screen.getByRole("toolbar", { name: "Editor" })).getByRole("tab", { name });

beforeEach(() => {
    model.dirty = false;
    model.pendingSave = false;
    sections.dirty = false;
});

describe("editor setup", () => {
    it("offers Builder before Canvas and keeps its input mounted across tabs", () => {
        const { onViewChange, setView } = renderSetup("builder");
        expect(within(screen.getByRole("toolbar", { name: "Editor" })).getAllByRole("tab").map(item => item.textContent)).toEqual(["Builder", "Canvas", "Model", "Variables", "Settings"]);
        expect(screen.getByRole("textbox", { name: "Builder message" }).getAttribute("data-workflow")).toBe("12");
        fireEvent.mouseDown(tab(/^Canvas/));
        expect(onViewChange).toHaveBeenCalledWith("canvas");
        fireEvent.change(screen.getByRole("textbox", { name: "Builder message" }), { target: { value: "Keep this edit" } });
        setView("canvas");
        expect(screen.queryByRole("textbox", { name: "Builder message" })).toBeNull();
        setView("builder");
        expect((screen.getByRole("textbox", { name: "Builder message" }) as HTMLInputElement).value).toBe("Keep this edit");
    });
    it("recognises the views a URL may name", () => {
        expect(isEditorView("model")).toBe(true);
        expect(isEditorView("recordings")).toBe(false);
        expect(isEditorView(null)).toBe(false);
    });

    it("finds the variables prompts reference and which have no value", () => {
        expect(referencedVariables(nodes)).toEqual(["customer_name", "order_id"]);
        expect(describeVariables({ customer_name: "Ada", order_id: " " }, nodes)).toEqual({ text: "1 set, 1 missing", missing: ["order_id"] });
        expect(describeVariables({}, [])).toEqual({ text: "No variables", missing: [] });
        // Only the agent's own variables count, not what every object inherits.
        expect(describeVariables({}, [{ ...nodes[0], data: { prompt: "{{toString}}" } }] as FlowNode[])).toEqual({ text: "0 set, 1 missing", missing: ["toString"] });

        // Jinja conditional and loop variables
        const jinjaNodes = [
            {
                id: "step1",
                type: "agent",
                position: { x: 0, y: 0 },
                data: {
                    prompt: "{% if loan_amount > 500000 and is_vip %}VIP{% endif %}\n{% for item in cart_items %}{{ item }}{% endfor %}",
                },
            },
        ] as FlowNode[];
        expect(referencedVariables(jinjaNodes)).toEqual(["cart_items", "is_vip", "loan_amount"]);
        expect(describeVariables({ loan_amount: "600000" }, jinjaNodes)).toEqual({
            text: "1 set, 2 missing",
            missing: ["cart_items", "is_vip"],
        });

        // Jinja {% set %} variables are recognized as local and don't trigger missing warnings
        const setNodes = [
            {
                id: "step2",
                type: "agent",
                position: { x: 0, y: 0 },
                data: {
                    prompt: '{% set interest_rate = "8.5%" %}\nRate is {{ interest_rate }} for {{ custom_customer.id }}.\n{% set total = base_amount + fee %}',
                },
            },
        ] as FlowNode[];
        expect(referencedVariables(setNodes)).toEqual(["base_amount", "custom_customer", "fee"]);

        // Advanced Jinja: tuple loops, string comparisons, attribute access, filter access, and field isolation
        const complexNodes = [
            {
                id: "step3",
                type: "agent",
                position: { x: 0, y: 0 },
                data: {
                    prompt: '{% for (k, v) in pairs %}{{ k }}: {{ v }}{% endfor %}\n{% if plan == "pro" and user.is_active and items|length > 0 %}Yes{% endif %}\n{% set local_token = "abc" %}',
                    greeting: "Hello {{ local_token }}",
                },
            },
        ] as FlowNode[];
        // "pro" (string literal), "is_active" (attribute), "length" (filter), "k" and "v" (loop vars) are NOT candidate variables
        // "local_token" in prompt does not suppress "local_token" in greeting
        expect(referencedVariables(complexNodes)).toEqual(["items", "local_token", "pairs", "plan", "user"]);

        // Loop filters with 'if' and built-in 'range' do not get extracted as variables
        const loopFilterNodes = [
            {
                id: "step4",
                type: "agent",
                position: { x: 0, y: 0 },
                data: {
                    prompt: "{% for item in inventory if item.in_stock %}{{ item.name }}{% endfor %}\n{% for i in range(5) %}{{ i }}{% endfor %}",
                },
            },
        ] as FlowNode[];
        expect(referencedVariables(loopFilterNodes)).toEqual(["inventory"]);

        // Direct input references like {{ range }} and {{ length }} are preserved as variables
        const directRangeNodes = [
            {
                id: "step5",
                type: "agent",
                position: { x: 0, y: 0 },
                data: {
                    prompt: "Budget: {{ range }} for {{ customer }}",
                },
            },
        ] as FlowNode[];
        expect(referencedVariables(directRangeNodes)).toEqual(["customer", "range"]);
    });

    it("skips Dograh-supplied variables only where Dograh fills them in", () => {
        const startNode = {
            ...nodes[0],
            data: {
                name: "Start",
                prompt: "Call {{caller_number}} about {{id_zona}} (run {{workflow_run_id}})",
                pre_call_fetch_body: { event: "call_inbound", call_inbound: { agent_id: "{{agent_id}}", workflow_run_id: "{{workflow_run_id}}", from_number: "{{caller_number}}", to_number: "{{called_number}}", zone: "{{id_zona}}" } },
            },
        } as FlowNode;
        const supplied = { everywhere: ["workflow_run_id"], preCallFetch: ["agent_id", "workflow_run_id", "caller_number", "called_number"] };
        // The prompt's {{caller_number}} still needs a value in a test call;
        // the default pre-call body's numbers and ids do not.
        expect(referencedVariables([startNode], supplied)).toEqual(["caller_number", "id_zona"]);
        expect(describeVariables({ caller_number: "+15550001111" }, [startNode], supplied)).toEqual({ text: "1 set, 1 missing", missing: ["id_zona"] });
        // Until the catalog loads nothing is reported missing.
        expect(describeVariables({}, [startNode], null)).toEqual({ text: "No variables", missing: [] });
        // Without the lists every placeholder counts.
        expect(referencedVariables([startNode])).toEqual(["agent_id", "called_number", "caller_number", "id_zona", "workflow_run_id"]);
    });

    it("offers all five views for every workflow and switches on click", () => {
        const { onViewChange } = renderSetup("canvas");
        expect(within(screen.getByRole("toolbar", { name: "Editor" })).getAllByRole("tab").map(item => item.textContent)).toEqual(["Builder", "Canvas", "Model", "Variables", "Settings"]);
        expect(tab(/^Canvas/).getAttribute("aria-selected")).toBe("true");
        expect(screen.queryByRole("region")).toBeNull();
        fireEvent.mouseDown(tab(/^Model/));
        expect(onViewChange).toHaveBeenCalledWith("model");
    });

    it("switches tabs without discarding or prompting for canvas edits", () => {
        const { onViewChange } = renderSetup("canvas", {}, true);
        fireEvent.mouseDown(tab(/^Settings/));
        expect(onViewChange).toHaveBeenCalledWith("settings");
    });

    it("shows the model configuration in place of the canvas", () => {
        renderSetup("model");
        const region = screen.getByRole("region", { name: "Model configuration" });
        expect(region.textContent).toContain("Model picker");
        expect(within(region).queryByRole("link", { name: "model configuration" })).toBeNull();
    });

    it("flags referenced variables that have no value", () => {
        renderSetup("variables");
        const region = screen.getByRole("region", { name: "Template variables" });
        expect(within(region).getByRole("status").textContent).toBe("Prompts reference {{order_id}} but no value is set. Set them here to use during test calls.");
        expect(region.textContent).toContain("Variables form");
    });

    it("shows the remaining settings without the sections that have views of their own", () => {
        renderSetup("settings");
        expect(screen.getByRole("region", { name: "Settings" }).textContent).toBe("Sections without models, variables");
    });

    it("waits for the configurations before offering the views that edit them", () => {
        renderSetup("variables", { workflowConfigurations: null });
        expect(tab(/^Model/).hasAttribute("disabled")).toBe(true);
        expect(tab(/^Variables/).hasAttribute("disabled")).toBe(true);
        expect(tab(/^Settings/).hasAttribute("disabled")).toBe(true);
        expect(screen.queryByRole("region")).toBeNull();
    });

    it("asks before leaving a view with unsaved settings", async () => {
        sections.dirty = true;
        const { onViewChange } = renderSetup("settings");
        fireEvent.mouseDown(tab(/^Canvas/));
        const dialog = await screen.findByRole("alertdialog");
        expect(onViewChange).not.toHaveBeenCalled();
        fireEvent.click(within(dialog).getByRole("button", { name: "Discard changes" }));
        expect(onViewChange).toHaveBeenCalledWith("canvas");
    });

    it("tells the editor while a model edit is still saving", () => {
        model.pendingSave = true;
        const { onSavingChange } = renderSetup("model");
        expect(onSavingChange).toHaveBeenLastCalledWith(true);
    });

    it("switches views freely while only the model editor has unsaved edits, since it stays mounted", () => {
        model.dirty = true;
        const { onViewChange } = renderSetup("model");
        fireEvent.mouseDown(tab(/^Settings/));
        expect(onViewChange).toHaveBeenCalledWith("settings");
        expect(screen.queryByRole("alertdialog")).toBeNull();
    });
});

it('keeps editing tabs disabled while the builder owns the update', () => {
    const { onViewChange } = renderSetup('builder', { builderBusy: true });
    for (const name of [/^Canvas/, /^Model/, /^Variables/, /^Settings/]) {
        expect((tab(name) as HTMLButtonElement).disabled).toBe(true);
        fireEvent.mouseDown(tab(name));
    }
    expect(onViewChange).not.toHaveBeenCalled();
});

it("tracks hyphenated field names and the root of numeric subtraction", () => {
    const node = { ...nodes[0], data: {
        greeting: "{{ customer-name }}",
        prompt: "{% if vip %}{{ plan-name }} {{ total-1*2 }}{% endif %}",
    } } as FlowNode;
    expect(referencedVariables([node])).toEqual(["customer-name", "plan-name", "total", "vip"]);
});

it("lists operands and filter arguments in inline expressions", () => {
    const node = { ...nodes[0], data: {
        prompt: '{{ total - fee }} {{ customer.balance | round(precision=digits) }} {{ "literal" }}',
    } } as FlowNode;
    expect(referencedVariables([node])).toEqual(["customer", "digits", "fee", "total"]);
});

it("recognizes Unicode identifiers in legacy and Jinja expressions", () => {
    const node = { ...nodes[0], data: {
        greeting: "{{ café }}",
        prompt: "{% if 名字 %}{{ 数量 - 税 }}{% endif %}",
    } } as FlowNode;
    expect(referencedVariables([node])).toEqual(["café", "名字", "数量", "税"]);
});
