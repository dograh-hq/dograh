"use client";

import {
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
import { useEffect, useState } from "react";
import { toast } from "sonner";

import {
    createShareLinkApiV1WorkflowWorkflowIdShareLinksPost as createLink,
    deleteShareLinkApiV1WorkflowWorkflowIdShareLinksLinkIdDelete as deleteLink,
    listShareLinksApiV1WorkflowWorkflowIdShareLinksGet as listLinks,
    updateShareLinkApiV1WorkflowWorkflowIdShareLinksLinkIdPatch as updateLink,
} from "@/client/sdk.gen";
import type { ShareLink, ShareLinks, ShareLinkSettings } from "@/client/types.gen";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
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
import { detailFromError } from "@/lib/apiError";
import { useAuth } from "@/lib/auth";
import { copyTextToClipboard } from "@/lib/clipboard";

type Screen = { kind: "list" } | { kind: "new" } | { kind: "edit" | "duplicate" | "delete"; link: ShareLink };
type Props = { workflowId: number; hasDraft: boolean; onClose: () => void };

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
        <li className="flex items-center gap-2 py-3">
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
        </li>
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
    cancel: () => void;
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
                <Label htmlFor="share-name">Link name</Label>
                <Input
                    id="share-name"
                    placeholder={fallback}
                    value={name}
                    maxLength={80}
                    onChange={(e) => setName(e.target.value)}
                />
                <p className="text-xs text-muted-foreground">Only visible in your workspace.</p>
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
                <Button type="button" variant="outline" disabled={busy} onClick={cancel}>
                    Cancel
                </Button>
                <Button type="submit" disabled={busy}>
                    {busy && <LoaderCircle className="animate-spin" />}
                    {screen.kind === "edit" ? "Save changes" : "Create link"}
                </Button>
            </div>
        </form>
    );
}

export function ShareAgentDialog({ workflowId, hasDraft, onClose }: Props) {
    const { user, loading } = useAuth();
    const userId = user?.id;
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
        if (loading || !userId) return;
        const controller = new AbortController();
        listLinks({ path: { workflow_id: workflowId }, signal: controller.signal })
            .then((result) => {
                if (controller.signal.aborted) return;
                if (result.error || !result.data) setError(detailFromError(result.error, "Couldn’t load share links."));
                else {
                    setData(result.data);
                    if (!result.data.links.length) setScreen({ kind: "new" });
                }
            })
            .catch(() => {
                if (!controller.signal.aborted) setError("Couldn’t load share links.");
            });
        return () => controller.abort();
    }, [loading, userId, workflowId, retry]);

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

    const firstLink = screen.kind === "new" && !data?.links.length;
    const title = {
        list: "Share Agent",
        new: firstLink ? "Share Agent" : "New share link",
        edit: "Edit link",
        duplicate: "Duplicate link",
        delete: "Delete link?",
    }[screen.kind];
    return (
        <Dialog
            open
            onOpenChange={(open) => {
                if (!open && !busy) onClose();
            }}
        >
            <DialogContent className="max-h-[90dvh] overflow-y-auto sm:max-w-lg">
                <DialogHeader>
                    <DialogTitle>{title}</DialogTitle>
                    <DialogDescription className="break-words">
                        {screen.kind === "delete"
                            ? `“${screen.link.name}” will stop working permanently. Past calls will stay in your history.`
                            : screen.kind === "edit"
                              ? "Changes apply to future calls. The URL stays the same."
                              : "Anyone with an active link can call your latest published agent. Calls use workspace credits."}
                    </DialogDescription>
                </DialogHeader>
                {hasDraft && (screen.kind === "list" || firstLink) && (
                    <p className="text-xs text-muted-foreground">Unpublished changes won’t be shared.</p>
                )}
                {error && (
                    <p role="alert" className="text-sm text-destructive">
                        {error}
                    </p>
                )}
                {!data ? (
                    error ? (
                        <Button
                            variant="outline"
                            onClick={() => {
                                setError("");
                                setRetry(retry + 1);
                            }}
                        >
                            Try again
                        </Button>
                    ) : (
                        <LoaderCircle aria-label="Loading links" className="mx-auto animate-spin" />
                    )
                ) : screen.kind === "list" ? (
                    <>
                        {data.links.length > 0 && (
                            <ul className="divide-y border-y">
                                {data.links.map((link) => (
                                    <LinkRow
                                        key={link.id}
                                        link={link}
                                        busy={busy}
                                        navigate={navigate}
                                        toggle={(active) => change(link, { active })}
                                    />
                                ))}
                            </ul>
                        )}
                        <Button disabled={busy} onClick={() => navigate({ kind: "new" })}>
                            <Plus />
                            New share link
                        </Button>
                    </>
                ) : screen.kind === "delete" ? (
                    <div className="flex justify-end gap-2">
                        <Button variant="outline" disabled={busy} onClick={back}>
                            Cancel
                        </Button>
                        <Button variant="destructive" disabled={busy} onClick={() => change(screen.link)}>
                            Delete link
                        </Button>
                    </div>
                ) : (
                    <LinkForm
                        screen={screen}
                        data={data}
                        busy={busy}
                        cancel={firstLink ? onClose : back}
                        save={(settings) => change(screen.kind === "edit" ? screen.link : undefined, settings)}
                    />
                )}
            </DialogContent>
        </Dialog>
    );
}
