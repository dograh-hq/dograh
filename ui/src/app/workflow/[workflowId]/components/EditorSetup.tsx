"use client";

import { Braces, Brain, MessageSquare, Settings, Workflow } from "lucide-react";
import { useEffect, useMemo, useState } from "react";

import { useNodeSpecs } from "@/components/flow/renderer";
import type { FlowNode } from "@/components/flow/types";
import { type useWorkflowModelConnections, useWorkflowModelOverride } from "@/components/model-connections/useWorkflowModelOverride";
import { WorkflowModelPicker } from "@/components/model-connections/WorkflowModelPicker";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { WorkflowBuilder } from "@/components/workflow-builder/WorkflowBuilder";
import { useUnsavedChanges, useUnsavedChangesContext } from "@/context/UnsavedChangesContext";
import { usesJinja } from "@/lib/jinjaValidator";
import { uiText } from "@/lib/uiText";
import { resolveWorkflowConfigurations } from "@/types/workflow-configurations";

import { TemplateVariablesSection, WorkflowSettingsSections, type WorkflowSettingsState } from "../settings/WorkflowSettingsSections";

export const EDITOR_VIEWS = ["builder", "canvas", "model", "variables", "settings"] as const;
export type EditorView = (typeof EDITOR_VIEWS)[number];

export function isEditorView(value: string | null | undefined): value is EditorView {
    return (EDITOR_VIEWS as readonly string[]).includes(value ?? "");
}

// Keywords and built-in identifiers that should not be treated as user template variables
const JINJA_KEYWORDS = new Set([
    "and", "or", "not", "in", "is", "defined", "undefined",
    "none", "null", "true", "false", "loop", "int", "float",
    "str", "string", "lower", "upper", "default", "fallback",
    "initial_context", "gathered_context", "call",
    "if", "elif", "else",
]);

// Keep quoted delimiters inside their output tag.
const OUTPUT_PATTERN = /\{\{-?((?:[^"'{}]|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|\{(?!\{)|\}(?!\}))*?)-?\}\}/g;
const IDENT = String.raw`[\p{ID_Start}_]\p{ID_Continue}*`;
const WORD_START = String.raw`(?<!\p{ID_Continue})`;
const IDENT_PATTERN = new RegExp(`${WORD_START}(${IDENT})`, "gu");
const LOCAL_NAME = new RegExp(`^${IDENT}$`, "u");
const LEGACY_OUTPUT = new RegExp(String.raw`\{\{\s*(${IDENT}(?:-[\p{ID_Continue}-]*)?)\s*\}\}`, "gu");
const ATTRIBUTE_OR_FILTER = new RegExp(String.raw`[.|]\s*${IDENT}`, "gu");
const FILTER_ATTRIBUTE_OR_TEST = new RegExp(String.raw`(?:[.|]|\bis\s+(?:not\s+)?)\s*${IDENT}`, "gu");
const FUNCTION_OR_KEYWORD_ARG = new RegExp(String.raw`${WORD_START}${IDENT}\s*(?=\(|=(?!=))`, "gu");
const COMPOUND_NAME = new RegExp(`${WORD_START}${IDENT}(?:-${IDENT})*`, "gu");
const FIELD_NAME = new RegExp(String.raw`${WORD_START}${IDENT}(?:-\p{ID_Continue}+)*`, "gu");

function isCandidateVariable(name: string, localVars: Set<string>): boolean {
    return (
        !name.startsWith("current_time") &&
        !name.startsWith("current_weekday") &&
        !JINJA_KEYWORDS.has(name) &&
        !localVars.has(name)
    );
}

function* templateStrings(value: unknown): Generator<string> {
    if (typeof value === "string") yield value;
    else if (value && typeof value === "object") {
        for (const [key, entry] of Object.entries(value)) {
            yield key;
            yield* templateStrings(entry);
        }
    }
}

/** Variables Dograh fills in itself, as served by the node-types API. */
export interface SuppliedVariables {
    /** Set in every run, so never missing anywhere. */
    everywhere: readonly string[];
    /** Filled in only when rendering the Start-node pre-call request. */
    preCallFetch: readonly string[];
}

const NOTHING_SUPPLIED: SuppliedVariables = { everywhere: [], preCallFetch: [] };
const PRE_CALL_FETCH_FIELD = "pre_call_fetch_";

/**
 * Template variable names referenced anywhere in the node definitions,
 * except the ones Dograh fills in where they are used: `everywhere` in any
 * field, `preCallFetch` only in the pre-call request fields.
 */
export function referencedVariables(nodes: FlowNode[], supplied: SuppliedVariables = NOTHING_SUPPLIED): string[] {
    const everywhere = new Set(supplied.everywhere);
    const inPreCallFetch = new Set([...supplied.everywhere, ...supplied.preCallFetch]);
    const names = new Set<string>();

    for (const node of nodes) {
        const entries = Object.entries(node.data ?? {});
        for (const [field, value] of entries) {
            const skip = field.startsWith(PRE_CALL_FETCH_FIELD) ? inPreCallFetch : everywhere;
            for (const text of templateStrings(value)) {
                if (!usesJinja(text)) {
                    for (const match of text.matchAll(LEGACY_OUTPUT)) {
                        if (!skip.has(match[1])) names.add(match[1]);
                    }
                    continue;
                }
                const localVars = new Set<string>(skip);

                // 1. Register loop iteration variables first: {% for (k, v) in items %}
                for (const match of text.matchAll(/\{%-?\s*for\s+([^%]+?)\s+in\s+([^%]+?)-?%\}/g)) {
                    const rawTargets = match[1].replace(/[()]/g, "");
                    for (const t of rawTargets.split(",")) {
                        const cleaned = t.trim();
                        if (LOCAL_NAME.test(cleaned)) {
                            localVars.add(cleaned);
                        }
                    }
                    const iterExpr = match[2]
                        .replace(/\bif\b/g, "")
                        .replace(/\b(?:range|len|length|int|float|str)\s*\(/g, "(")
                        .replace(/"(?:[^"\\]|\\.)*"/g, "")
                        .replace(/'(?:[^'\\]|\\.)*'/g, "")
                        .replace(ATTRIBUTE_OR_FILTER, " ");
                    for (const idMatch of iterExpr.matchAll(IDENT_PATTERN)) {
                        if (isCandidateVariable(idMatch[1], localVars)) names.add(idMatch[1]);
                    }
                }

                // 2. Locally defined variables in {% set var = expr %}
                for (const match of text.matchAll(/\{%-?\s*set\s+([^%=]+?)(?:\s*=\s*([\s\S]+?))?-?%\}/g)) {
                    const varTarget = match[1].trim().split(".")[0];
                    const expr = match[2];
                    if (expr) {
                        const strippedExpr = expr
                            .replace(/\b(?:range|len|length|int|float|str)\s*\(/g, "(")
                            .replace(/"(?:[^"\\]|\\.)*"/g, "")
                            .replace(/'(?:[^'\\]|\\.)*'/g, "")
                            .replace(ATTRIBUTE_OR_FILTER, " ");
                        for (const idMatch of strippedExpr.matchAll(IDENT_PATTERN)) {
                            if (isCandidateVariable(idMatch[1], localVars)) names.add(idMatch[1]);
                        }
                    }
                    if (LOCAL_NAME.test(varTarget)) {
                        localVars.add(varTarget);
                    }
                }

                // 3. {{ var }} references
                for (const match of text.matchAll(OUTPUT_PATTERN)) {
                    const expression = match[1]
                        .replace(/"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'/g, " ")
                        .replace(/\|\s*fallback\s*:[^|]*/g, " ")
                        .replace(FUNCTION_OR_KEYWORD_ARG, " ")
                        .replace(FILTER_ATTRIBUTE_OR_TEST, " ");
                    const beforeFilter = expression.split("|", 1)[0];
                    const compound = /[+*/%]|-\s*\d+\s*-\s*\d+/.test(beforeFilter);
                    const identifiers = compound ? COMPOUND_NAME : FIELD_NAME;
                    for (const token of expression.matchAll(identifiers)) {
                        if (isCandidateVariable(token[0], localVars)) names.add(token[0]);
                    }
                }

                // 4. Jinja condition references {% if expr %} and {% elif expr %}
                for (const match of text.matchAll(/\{%-?\s*(?:if|elif)\s+([\s\S]+?)-?%\}/g)) {
                    const strippedCond = match[1]
                        .replace(/\b(?:range|len|length|int|float|str)\s*\(/g, "(")
                        .replace(/"(?:[^"\\]|\\.)*"/g, "")
                        .replace(/'(?:[^'\\]|\\.)*'/g, "")
                        .replace(ATTRIBUTE_OR_FILTER, " ");
                    for (const idMatch of strippedCond.matchAll(IDENT_PATTERN)) {
                        if (isCandidateVariable(idMatch[1], localVars)) names.add(idMatch[1]);
                    }
                }
            }
        }
    }
    return [...names].sort();
}

/**
 * `supplied` is null until the node-types catalog has loaded; no variable is
 * reported missing before then, so Dograh's own variables are never flagged.
 */
export function describeVariables(variables: Record<string, string>, nodes: FlowNode[], supplied: SuppliedVariables | null = NOTHING_SUPPLIED): { text: string; missing: string[] } {
    // Values written through the API may not be strings.
    const hasValue = (value: unknown) => String(value ?? "").trim() !== "";
    const set = Object.values(variables).filter(hasValue).length;
    const missing = supplied === null ? [] : referencedVariables(nodes, supplied).filter(name => !Object.hasOwn(variables, name) || !hasValue(variables[name]));
    if (set === 0 && missing.length === 0) return { text: "No variables", missing };
    return { text: missing.length ? `${set} set, ${missing.length} missing` : `${set} set`, missing };
}

const TAB = "h-7 gap-1.5 px-2.5 text-sm";
const MODEL_SECTION = "models";

/**
 * The editor's view switcher and the views it switches between.
 *
 * The bar floats at the top of the editor body. "Canvas" shows the flow; the
 * other views cover it with the agent's model configuration, its
 * template variables, or the rest of its settings. The tester rail is
 * outside this area, so a voice can be changed and heard without leaving
 * the Model view. The active view is part of the URL, so a refresh keeps it.
 *
 * Must render inside an UnsavedChangesProvider: the settings sections
 * register their unsaved edits there, so leaving a view with a half-edited
 * form asks first, and so does leaving the editor altogether.
 */
type EditorSetupProps = WorkflowSettingsState & {
    modelConnections: ReturnType<typeof useWorkflowModelConnections>;
    view: EditorView;
    onViewChange: (view: EditorView) => void;
    /** A model edit is waiting to save or saving; the editor holds publishing and test calls until it lands. */
    onSavingChange?: (saving: boolean) => void;
    workflowId: number;
    workflowName: string;
    workflowUuid?: string | null;
    nodes: FlowNode[];
    builderDisabled?: boolean;
    builderBusy?: boolean;
    onBuilderSaved?: () => Promise<void>;
    onBuilderBusyChange?: (busy: boolean) => void;
};

export function EditorSetup({ view, onViewChange, onSavingChange, modelConnections, workflowId, workflowName, workflowUuid, nodes, builderDisabled, builderBusy, onBuilderSaved, onBuilderBusyChange, ...state }: EditorSetupProps) {
    // Keep the conversation and any in-flight turn mounted when changing tabs.
    const [builderOpened, setBuilderOpened] = useState(view === "builder");
    useEffect(() => { if (view === "builder") setBuilderOpened(true); }, [view]);
    const { confirmNavigate, dirtySections } = useUnsavedChangesContext();
    const { workflowConfigurations, templateContextVariables, saveWorkflowConfigurations, saveTemplateContextVariables } = state;
    // The configurations and variables arrive together; until then the
    // views that edit them would start from empty forms.
    const ready = workflowConfigurations != null;
    // Hooks cannot be conditional; until the real configurations arrive the
    // views that need them are disabled, so this placeholder is never saved.
    const placeholder = useMemo(() => resolveWorkflowConfigurations(null), []);
    const model = useWorkflowModelOverride({ workflowName, connections: modelConnections, workflowConfigurations: workflowConfigurations ?? placeholder, onSave: saveWorkflowConfigurations });
    // Model edits the autosave cannot finish on its own would be lost on leaving the editor.
    useUnsavedChanges(MODEL_SECTION, model.dirty);
    const { pendingSave } = model;
    useEffect(() => {
        onSavingChange?.(pendingSave);
        return () => onSavingChange?.(false);
    }, [pendingSave, onSavingChange]);
    const { platformVariables, preCallFetchVariables, loading: specsLoading, error: specsError } = useNodeSpecs();
    const supplied = useMemo(
        () => (specsLoading || specsError ? null : { everywhere: platformVariables, preCallFetch: preCallFetchVariables }),
        [specsLoading, specsError, platformVariables, preCallFetchVariables],
    );
    const variables = useMemo(() => describeVariables(templateContextVariables, nodes, supplied), [templateContextVariables, nodes, supplied]);

    const switchView = (next: EditorView) => {
        if (builderBusy && next !== "builder") return;
        // The model editor and canvas keep their state across tabs.
        const othersDirty = [...dirtySections].some(id => id !== MODEL_SECTION && id !== "canvas");
        if (othersDirty) confirmNavigate(() => onViewChange(next));
        else onViewChange(next);
    };

    return <>
        <div className="pointer-events-none absolute inset-x-0 top-4 z-30 flex justify-center">
            <div role="toolbar" aria-label={uiText("Editor")} className="nodrag nopan pointer-events-auto rounded-xl border bg-card p-1 shadow-md">
                <Tabs value={view} onValueChange={next => switchView(next as EditorView)}>
                    <TabsList className="h-8" aria-label={uiText("Editor view")}>
                        <TabsTrigger value="builder" className={TAB}><MessageSquare className="h-4 w-4" aria-hidden />{uiText("Builder")}</TabsTrigger>
                        <TabsTrigger value="canvas" className={TAB} disabled={builderBusy}><Workflow className="h-4 w-4" aria-hidden />{uiText("Canvas")}</TabsTrigger>
                        <TabsTrigger value="model" className={TAB} disabled={!ready || builderBusy} title={ready ? model.summary : uiText("Loading…")}>
                            <Brain className="h-4 w-4" aria-hidden />{uiText("Model")}
                        </TabsTrigger>
                        <TabsTrigger value="variables" className={TAB} disabled={!ready || builderBusy} title={ready ? variables.text : uiText("Loading…")}>
                            <Braces className="h-4 w-4" aria-hidden />{uiText("Variables")}
                        </TabsTrigger>
                        <TabsTrigger value="settings" className={TAB} disabled={!ready || builderBusy}><Settings className="h-4 w-4" aria-hidden />{uiText("Settings")}</TabsTrigger>
                    </TabsList>
                </Tabs>
            </div>
        </div>

        {builderOpened && <section aria-label={uiText("Agent builder")} hidden={view !== "builder"} className="absolute inset-0 z-20 overflow-y-auto bg-background">
            <div className="mx-auto w-full max-w-[1500px] px-6 pb-10 pt-20">
                <WorkflowBuilder workflowId={workflowId} disabled={builderDisabled} onSaved={onBuilderSaved} onBusyChange={onBuilderBusyChange} />
            </div>
        </section>}

        {view === "model" && ready && <section aria-label={uiText("Model configuration")} className="absolute inset-0 z-20 overflow-y-auto bg-background">
            <div className="mx-auto w-full max-w-3xl px-6 pb-16 pt-20">
                <h2 className="text-lg font-semibold">{uiText("Model configuration")}</h2>
                <p className="mb-6 text-sm text-muted-foreground">
                    {uiText("Changes save to this agent’s draft and apply to test calls immediately. Publish to use them on live calls.")}
                </p>
                <WorkflowModelPicker model={model} density="compact" />
            </div>
        </section>}

        {view === "variables" && ready && <section aria-label={uiText("Template variables")} className="absolute inset-0 z-20 overflow-y-auto bg-background">
            <div className="mx-auto w-full max-w-3xl px-6 pb-16 pt-20">
                {variables.missing.length > 0 && <p className="mb-4 rounded-md border border-amber-500/50 bg-amber-500/10 px-3 py-2 text-xs text-amber-700 dark:text-amber-300" role="status">
                    {uiText("Prompts reference")} {variables.missing.map(name => `{{${name}}}`).join(", ")} {uiText("but no value is set. Set them here to use during test calls.")}
                </p>}
                <TemplateVariablesSection templateContextVariables={templateContextVariables} onSave={saveTemplateContextVariables} />
            </div>
        </section>}

        {view === "settings" && ready && <section aria-label={uiText("Settings")} className="absolute inset-0 z-20 overflow-y-auto bg-background">
            <div className="mx-auto w-full max-w-5xl px-6 pb-16 pt-20">
                <WorkflowSettingsSections workflowId={workflowId} workflowName={workflowName} workflowUuid={workflowUuid} hide={["models", "variables"]} {...state} />
            </div>
        </section>}
    </>;
}
