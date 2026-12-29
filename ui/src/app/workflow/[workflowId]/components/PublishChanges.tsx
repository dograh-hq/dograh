import { ChevronDown, Pencil, TriangleAlert } from "lucide-react";
import { useMemo, useState } from "react";

import { Button } from "@/components/ui/button";
import { uiText } from "@/lib/uiText";

import type { PublishChange } from "../utils/publishReview";
import { buildInlineDiff, type DiffSegment } from "../utils/workflowVersionDiff";

const actionColors = {
    Added: "text-emerald-800 dark:text-emerald-400",
    Removed: "text-red-700 dark:text-red-400",
    Updated: "text-amber-800 dark:text-amber-400",
};

function Value({ label, segments }: { label: string; segments: DiffSegment[] }) {
    return <div className="min-w-0">
        <dt className="mb-1 text-xs font-medium text-muted-foreground">{label}</dt>
        <dd className="whitespace-pre-wrap text-sm leading-relaxed text-foreground [overflow-wrap:anywhere]">
            {segments.map(({ kind, text }, index) => <span key={index}
                className={kind === "added" ? "bg-emerald-500/20 text-emerald-950 dark:text-emerald-100" : kind === "removed" ? "bg-red-500/20 text-red-950 dark:text-red-100" : undefined}>
                {text}
            </span>)}
        </dd>
    </div>;
}

function ChangedValues({ before, after }: PublishChange) {
    const diff = useMemo(() => buildInlineDiff(before ?? "", after ?? ""), [before, after]);
    return <dl className="grid gap-3 pb-3 sm:grid-cols-2">
        {before != null && <Value label={uiText("Live")} segments={diff.left} />}
        {after != null && <Value label={uiText("Draft")} segments={diff.right} />}
    </dl>;
}

function ModelDetails({ fields }: { fields: PublishChange[] }) {
    const row = "grid grid-cols-2 gap-x-3 gap-y-1 px-3 py-2 sm:grid-cols-[1.2fr_1fr_1fr] [overflow-wrap:anywhere]";
    return <div className="mb-3 overflow-hidden rounded-lg border text-xs">
        <div className={`${row} bg-muted font-medium text-foreground`} aria-hidden>
            <span className="hidden sm:block">{uiText("Setting")}</span>
            <span>{uiText("Live")}</span>
            <span>{uiText("Draft")}</span>
        </div>
        <ul className="divide-y divide-border">
            {fields.map(({ title, before, after, action }, index) => <li key={index} className={row}>
                <span className="col-span-2 font-medium text-foreground sm:col-span-1">{title}</span>
                {before == null && after == null
                    ? <span className={`col-span-2 ${actionColors[action]}`}>{action}</span>
                    : <>
                        <span className="text-muted-foreground"><span className="sr-only">{uiText("Live")} </span>{before ?? "—"}</span>
                        <span className="text-foreground"><span className="sr-only">{uiText("Draft")} </span>{after ?? "—"}</span>
                    </>}
            </li>)}
        </ul>
    </div>;
}

function ChangeRow({ change, expanded }: { change: PublishChange; expanded: boolean }) {
    const [open, setOpen] = useState(expanded && !change.details && change.action === "Updated");
    const expandable = Boolean(change.details?.length) || change.before != null || change.after != null;
    const label = <>
        <span className={`w-16 shrink-0 text-xs font-medium ${actionColors[change.action]}`}>{change.action}</span>
        <span className="min-w-0 flex-1 text-sm [overflow-wrap:anywhere]">{change.title}</span>
    </>;
    return <li>
        {expandable ? <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}
            className="flex w-full items-center gap-2 rounded-sm py-2.5 text-left hover:bg-accent hover:text-accent-foreground focus-visible:outline-cta">
            {label}
            {change.details && <span className="text-xs text-muted-foreground">{open ? uiText("Hide details") : uiText("Details")}</span>}
            <ChevronDown aria-hidden className={`size-4 shrink-0 text-muted-foreground ${open ? "rotate-180" : ""}`} />
        </button> : <div className="flex items-center gap-2 py-2.5">{label}</div>}
        {open && (change.details ? <ModelDetails fields={change.details} /> : <ChangedValues {...change} />)}
    </li>;
}

export function PublishChanges({ changes, modelWarning, onEditModels }: {
    changes: PublishChange[]; modelWarning?: string; onEditModels?: () => void;
}) {
    const sections = new Set(changes.map(change => change.section));
    const editModels = onEditModels && <Button type="button" variant="ghost" size="sm"
        onClick={onEditModels} className="h-7 text-xs">
        <Pencil aria-hidden className="size-3" />{uiText("Edit models")}
    </Button>;
    return <div className="space-y-4">
        {modelWarning && <div className="flex flex-wrap items-center justify-between gap-2 rounded-md bg-amber-400/10 p-2 text-xs leading-relaxed text-amber-900 dark:text-amber-200">
            <p className="flex min-w-40 flex-1 items-start gap-2">
                <TriangleAlert aria-hidden className="mt-0.5 size-4 shrink-0" />{modelWarning}
            </p>
            {editModels}
        </div>}
        {!changes.length && <p className="text-sm text-foreground">{uiText("No changes to how this agent works. Publishing will still create a new version.")}</p>}
        {Array.from(sections, section => <section key={section}>
            <div className="flex items-center justify-between">
                <h3 className="text-xs font-medium uppercase tracking-wide text-muted-foreground">{section}</h3>
                {section === "Models" && !modelWarning && editModels}
            </div>
            <ul className="divide-y divide-border">
                {changes.filter(change => change.section === section).map((item, index) => <ChangeRow key={index} change={item} expanded={changes.length <= 3} />)}
            </ul>
        </section>)}
    </div>;
}
