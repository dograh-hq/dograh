"use client";

import {
    ArrowLeft,
    Check,
    ChevronDown,
    Copy,
    ExternalLink,
    Link2,
    LoaderCircle,
    MoreHorizontal,
    Pencil,
    Plus,
    Trash2,
    X,
} from "lucide-react";
import Link from "next/link";
import { notFound, useParams } from "next/navigation";
import { useEffect, useState } from "react";
import { toast } from "sonner";

import {
    createShareLinkApiV1WorkflowWorkflowIdShareLinksPost as createLink,
    deleteShareLinkApiV1WorkflowWorkflowIdShareLinksLinkIdDelete as deleteLink,
    listShareLinksApiV1WorkflowWorkflowIdShareLinksGet as listLinks,
    updateShareLinkApiV1WorkflowWorkflowIdShareLinksLinkIdPatch as updateLink,
    updateWorkflowApiV1WorkflowWorkflowIdPut as updateAgent,
} from "@/client/sdk.gen";
import type { ShareLink, ShareLinks, ShareLinkSettings } from "@/client/types.gen";
import { PageShell } from "@/components/layout/PageShell";
import SpinLoader from "@/components/SpinLoader";
import { Button } from "@/components/ui/button";
import {
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { useAccess } from "@/context/AccessContext";
import { Perm } from "@/lib/access/permissions";
import { detailFromError } from "@/lib/apiError";
import { useAuth } from "@/lib/auth";
import { copyTextToClipboard } from "@/lib/clipboard";

type Screen = { kind: "list" } | { kind: "new" } | { kind: "edit" | "duplicate" | "delete"; link: ShareLink };

function sharePath(link: ShareLink) {
    return `/share/${encodeURIComponent(link.token)}`;
}

function LinkRow({
    link,
    busy,
    navigate,
    toggle,
}: {
    link: ShareLink;
    busy: boolean;
    navigate: (screen: Screen) => void;
    toggle: (active: boolean) => void;
}) {
    const [copied, setCopied] = useState(false);
    const count = Object.keys(link.context ?? {}).length;
    const live = link.active && !link.unavailable;
    useEffect(() => {
        if (!copied) return;
        const timer = setTimeout(() => setCopied(false), 2200);
        return () => clearTimeout(timer);
    }, [copied]);

    async function copy() {
        try {
            await copyTextToClipboard(window.location.origin + sharePath(link));
            setCopied(true);
        } catch {
            toast.error("Couldn’t copy the link. Open Preview to copy the address.");
        }
    }

    return (
        <div className="flex items-center gap-2 py-4">
            <div className="min-w-0 flex-1">
                <p className="truncate text-sm font-medium" title={link.name}>
                    {link.name}
                </p>
                <p className="text-xs text-muted-foreground">
                    {link.unavailable ? (
                        "Unavailable · Duplicate to share again"
                    ) : (
                        <>
                            {!live && "Off · "}
                            {count ? `${count} variable${count === 1 ? "" : "s"} · ` : ""}
                            {link.calls} {link.calls === 1 ? "call" : "calls"}
                        </>
                    )}
                </p>
            </div>
            <Button
                variant="ghost"
                size="sm"
                aria-label={`Copy link for ${link.name}`}
                title="Copy link"
                disabled={!live}
                onClick={copy}
            >
                {copied ? <Check className="text-teal-600" /> : <Link2 />}
                <span className="hidden sm:inline" aria-live="polite">
                    {copied ? "Copied" : "Copy link"}
                </span>
            </Button>
            <Switch
                aria-label={`Enable ${link.name}`}
                checked={link.active}
                disabled={busy || (!link.active && link.unavailable)}
                onCheckedChange={toggle}
            />
            <DropdownMenu>
                <DropdownMenuTrigger asChild>
                    <Button variant="ghost" size="icon" disabled={busy} aria-label={`Options for ${link.name}`}>
                        <MoreHorizontal />
                    </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end">
                    <DropdownMenuItem asChild disabled={!live}>
                        <a href={live ? sharePath(link) : undefined} target="_blank" rel="noopener noreferrer">
                            <ExternalLink />
                            Preview
                        </a>
                    </DropdownMenuItem>
                    <DropdownMenuItem onSelect={() => navigate({ kind: "edit", link })}>
                        <Pencil />
                        Edit
                    </DropdownMenuItem>
                    <DropdownMenuItem onSelect={() => navigate({ kind: "duplicate", link })}>
                        <Copy />
                        Duplicate
                    </DropdownMenuItem>
                    <DropdownMenuSeparator />
                    <DropdownMenuItem variant="destructive" onSelect={() => navigate({ kind: "delete", link })}>
                        <Trash2 />
                        Delete
                    </DropdownMenuItem>
                </DropdownMenuContent>
            </DropdownMenu>
        </div>
    );
}

function LinkForm({
    screen,
    data,
    busy,
    cancel,
    save,
}: {
    screen: Exclude<Screen, { kind: "list" }>;
    data: ShareLinks;
    busy: boolean;
    cancel?: () => void;
    save: (settings: ShareLinkSettings) => void;
}) {
    const source = "link" in screen ? screen.link : undefined;
    let number = 1;
    while (data.links.some((link) => link.name === `Share link ${number}`)) number++;
    const fallback = `Share link ${number}`;
    const [name, setName] = useState(
        screen.kind === "duplicate" ? `${screen.link.name.slice(0, 73)} (copy)` : (source?.name ?? ""),
    );
    const [rows, setRows] = useState(() => {
        const saved = source?.context ?? {};
        return [...new Set([...Object.keys(saved), ...data.variables])].map((key) => ({
            key,
            value: saved[key] ?? "",
        }));
    });
    const [error, setError] = useState("");
    function submit(event: React.FormEvent) {
        event.preventDefault();
        const entries = rows.map((row) => [row.key.trim(), row.value.trim()]).filter(([, value]) => value);
        const keys = entries.map(([key]) => key);
        if (keys.some((key) => !key)) return setError("Give each value a variable name.");
        if (new Set(keys).size !== keys.length) return setError("Each variable needs a unique name.");
        setError("");
        save({ name: name.trim() || fallback, context: Object.fromEntries(entries) });
    }

    return (
        <form onSubmit={submit} className="space-y-5">
            <div className="space-y-2">
                <Label htmlFor="share-name">Internal link label</Label>
                <Input
                    id="share-name"
                    placeholder={fallback}
                    value={name}
                    maxLength={80}
                    onChange={(e) => setName(e.target.value)}
                />
                <p className="text-xs text-muted-foreground">
                    Helps your team identify this link in call history. Visitors won’t see it.
                </p>
            </div>
            <details
                className="group rounded-lg border px-3"
                open={!!Object.keys(source?.context ?? {}).length || undefined}
            >
                <summary className="flex cursor-pointer list-none items-center gap-2 py-3 text-sm font-medium">
                    <ChevronDown className="size-4 -rotate-90 group-open:rotate-0" />
                    Context variables <span className="font-normal text-muted-foreground">(optional)</span>
                </summary>
                <div className="space-y-2 pb-3">
                    <p className="text-xs text-muted-foreground">
                        These values apply to every call on this link. Leave values blank to omit them. The agent may
                        say them aloud, so avoid secrets and personal data.
                    </p>
                    {rows.map(({ key, value }, index) => (
                        <div key={index} className="flex items-center gap-1">
                            <Input
                                className="min-w-0 flex-1"
                                aria-label={`Variable ${index + 1}`}
                                placeholder="Variable"
                                value={key}
                                maxLength={64}
                                onChange={(e) =>
                                    setRows(rows.map((row, i) => (i === index ? { ...row, key: e.target.value } : row)))
                                }
                            />
                            <Input
                                className="min-w-0 flex-1"
                                aria-label={`Value for ${key || index + 1}`}
                                placeholder="Value"
                                value={value}
                                maxLength={2000}
                                onChange={(e) =>
                                    setRows(
                                        rows.map((row, i) => (i === index ? { ...row, value: e.target.value } : row)),
                                    )
                                }
                            />
                            <Button
                                type="button"
                                variant="ghost"
                                size="icon"
                                aria-label={`Remove variable ${index + 1}`}
                                onClick={() => setRows(rows.filter((_, i) => i !== index))}
                            >
                                <X />
                            </Button>
                        </div>
                    ))}
                    <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        onClick={() => setRows([...rows, { key: "", value: "" }])}
                    >
                        <Plus />
                        Add variable
                    </Button>
                </div>
            </details>
            {error && (
                <p role="alert" className="text-sm text-destructive">
                    {error}
                </p>
            )}
            <div className="flex justify-end gap-2">
                {cancel && (
                    <Button type="button" variant="outline" disabled={busy} onClick={cancel}>
                        Cancel
                    </Button>
                )}
                <Button type="submit" disabled={busy}>
                    {busy && <LoaderCircle className="animate-spin" />}
                    {screen.kind === "edit" ? "Save changes" : "Create link"}
                </Button>
            </div>
        </form>
    );
}

export default function ShareAgentPage() {
    const { workflowId } = useParams<{ workflowId: string }>();
    const { user, loading, redirectToLogin } = useAuth();
    const { can } = useAccess();

    useEffect(() => {
        if (!loading && !user) redirectToLogin();
    }, [loading, user, redirectToLogin]);

    if (!/^[1-9]\d*$/.test(workflowId) || !Number.isSafeInteger(Number(workflowId))) notFound();
    if (loading || !user) return <SpinLoader label="Opening Share Agent…" />;

    return (
        <PageShell width="narrow">
            {can(Perm.WORKFLOWS_PUBLISH) ? (
                <AgentLinks key={`${user.id}:${workflowId}`} workflowId={Number(workflowId)} />
            ) : (
                <>
                    <BackToAgent workflowId={Number(workflowId)} />
                    <p role="alert" className="mt-6">
                        You need permission to publish this agent to manage its share links.
                    </p>
                </>
            )}
        </PageShell>
    );
}

function BackToAgent({ workflowId }: { workflowId: number }) {
    return (
        <Link
            href={`/workflow/${workflowId}`}
            className="inline-flex max-w-full items-center gap-2 text-sm text-muted-foreground hover:text-foreground"
        >
            <ArrowLeft className="size-4 shrink-0" />
            Back to editor
        </Link>
    );
}

function AgentLinks({ workflowId }: { workflowId: number }) {
    const { can } = useAccess();
    const [nameDraft, setNameDraft] = useState<string | null>(null);
    const [screen, setScreen] = useState<Screen>({ kind: "list" });
    const [data, setData] = useState<ShareLinks>();
    const [error, setError] = useState("");
    const [retry, setRetry] = useState(0);
    const [busy, setBusy] = useState(false);
    const path = { workflow_id: workflowId };
    const navigate = (next: Screen) => {
        setError("");
        setScreen(next);
    };
    const back = () => navigate({ kind: "list" });
    useEffect(() => {
        const controller = new AbortController();
        listLinks({ path: { workflow_id: workflowId }, signal: controller.signal })
            .then((result) => {
                if (controller.signal.aborted) return;
                if (result.error || !result.data) setError(detailFromError(result.error, "Couldn’t load share links."));
                else setData(result.data);
            })
            .catch(() => {
                if (!controller.signal.aborted) setError("Couldn’t load share links.");
            });
        return () => controller.abort();
    }, [workflowId, retry]);

    async function renameAgent(event: React.FormEvent) {
        event.preventDefault();
        const name = nameDraft?.trim();
        if (!data || !name || busy) return;
        setBusy(true);
        try {
            const result = await updateAgent({ path, body: { name } });
            if (result.error || !result.data) {
                toast.error(detailFromError(result.error, "Couldn’t rename the agent."));
                return;
            }
            setData({ ...data, agent_name: result.data.name });
            setNameDraft(null);
        } catch {
            toast.error("Couldn’t rename the agent. Please try again.");
        } finally {
            setBusy(false);
        }
    }

    async function change(link?: ShareLink, settings?: ShareLinkSettings | { active: boolean }) {
        if (!data || busy) return;
        setBusy(true);
        setError("");
        try {
            if (link) {
                const target = { path: { ...path, link_id: link.id } };
                const result = settings ? await updateLink({ ...target, body: settings }) : await deleteLink(target);
                if (result.error || result.response?.ok === false)
                    return setError(detailFromError(result.error, "Couldn’t update this link."));
                const links = settings
                    ? data.links.map((row) => (row.id === link.id ? { ...row, ...settings } : row))
                    : data.links.filter((row) => row.id !== link.id);
                setData({ ...data, links });
            } else if (settings && "name" in settings) {
                const result = await createLink({ path, body: settings });
                if (result.error || !result.data)
                    return setError(detailFromError(result.error, "Couldn’t create a link."));
                setData({ ...data, links: [result.data, ...data.links] });
            }
            back();
        } catch {
            setError("Couldn’t save your changes. Please try again.");
        } finally {
            setBusy(false);
        }
    }

    const firstLink = data?.links.length === 0;
    const action: Screen = firstLink ? { kind: "new" } : screen;
    const editor = data && action.kind !== "list" && (
        <section className="space-y-4 py-5">
            {!firstLink && (
                <h2 className="break-words text-lg font-semibold">
                    {action.kind === "delete"
                        ? `Delete “${action.link.name}”?`
                        : action.kind === "edit"
                          ? "Edit link"
                          : action.kind === "duplicate"
                            ? "Duplicate link"
                            : "New share link"}
                </h2>
            )}
            {error && (
                <p role="alert" className="text-sm text-destructive">
                    {error}
                </p>
            )}
            {action.kind === "delete" ? (
                <>
                    <p className="text-sm text-muted-foreground">
                        This link will stop working permanently. Past calls will stay in your history.
                    </p>
                    <div className="flex justify-end gap-2">
                        <Button variant="outline" disabled={busy} onClick={back}>
                            Cancel
                        </Button>
                        <Button variant="destructive" disabled={busy} onClick={() => change(action.link)}>
                            Delete link
                        </Button>
                    </div>
                </>
            ) : (
                <>
                    {action.kind === "edit" && (
                        <p className="text-sm text-muted-foreground">
                            Changes apply to future calls. The URL stays the same.
                        </p>
                    )}
                    <LinkForm
                        screen={action}
                        data={data}
                        busy={busy}
                        cancel={firstLink ? undefined : back}
                        save={(settings) => change(action.kind === "edit" ? action.link : undefined, settings)}
                    />
                </>
            )}
        </section>
    );

    return (
        <>
            <BackToAgent workflowId={workflowId} />
            <header className="mt-6 space-y-2 border-b pb-6">
                <div className="flex flex-wrap items-center justify-between gap-3">
                    <h1 className="text-2xl font-semibold tracking-tight">Share Agent</h1>
                    {data && action.kind === "list" && (
                        <Button size="sm" disabled={busy} onClick={() => navigate({ kind: "new" })}>
                            <Plus /> New share link
                        </Button>
                    )}
                </div>
                <p className="text-sm text-muted-foreground">
                    Anyone with a link can call the latest published version. Calls use workspace credits.
                </p>
                {data &&
                    (nameDraft !== null && can(Perm.WORKFLOWS_WRITE) ? (
                        <form onSubmit={renameAgent} className="space-y-2 pt-2">
                            <Label htmlFor="agent-name">Agent name</Label>
                            <div className="flex flex-wrap gap-2">
                                <Input
                                    id="agent-name"
                                    className="min-w-40 flex-1"
                                    autoFocus
                                    disabled={busy}
                                    value={nameDraft}
                                    onChange={(event) => setNameDraft(event.target.value)}
                                    onKeyDown={(event) => {
                                        if (event.key === "Escape") setNameDraft(null);
                                    }}
                                />
                                <Button
                                    type="button"
                                    variant="outline"
                                    disabled={busy}
                                    onClick={() => setNameDraft(null)}
                                >
                                    Cancel
                                </Button>
                                <Button
                                    type="submit"
                                    disabled={busy || !nameDraft.trim() || nameDraft.trim() === data.agent_name}
                                >
                                    Save name
                                </Button>
                            </div>
                            <p className="text-xs text-muted-foreground">
                                This changes the agent name in your workspace and on all its share links.
                            </p>
                        </form>
                    ) : (
                        <div className="flex items-center gap-2 text-sm">
                            <p className="min-w-0 break-words">
                                Visitors see <strong dir="auto">{data.agent_name}</strong>
                            </p>
                            {can(Perm.WORKFLOWS_WRITE) && (
                                <Button
                                    variant="ghost"
                                    size="sm"
                                    disabled={busy}
                                    onClick={() => setNameDraft(data.agent_name)}
                                >
                                    <Pencil /> Rename agent
                                </Button>
                            )}
                        </div>
                    ))}
            </header>

            {error && action.kind === "list" && (
                <div className="space-y-3 pt-5">
                    <p role="alert" className="text-sm text-destructive">
                        {error}
                    </p>
                    {!data && (
                        <Button
                            variant="outline"
                            onClick={() => {
                                setError("");
                                setRetry(retry + 1);
                            }}
                        >
                            Try again
                        </Button>
                    )}
                </div>
            )}
            {!data && !error && <SpinLoader label="Loading links" inline />}
            {action.kind === "new" && editor}
            {data && !firstLink && (
                <ul aria-label="Share links" className="divide-y border-b">
                    {data.links.map((link) => (
                        <li key={link.id}>
                            {"link" in action && action.link.id === link.id ? (
                                editor
                            ) : (
                                <LinkRow
                                    link={link}
                                    busy={busy || action.kind !== "list"}
                                    navigate={navigate}
                                    toggle={(active) => change(link, { active })}
                                />
                            )}
                        </li>
                    ))}
                </ul>
            )}
        </>
    );
}
