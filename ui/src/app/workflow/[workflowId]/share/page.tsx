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
    uploadShareLogoApiV1WorkflowWorkflowIdShareLinksLogosPost as uploadLogo,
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
import { Textarea } from "@/components/ui/textarea";
import { useAccess } from "@/context/AccessContext";
import { Perm } from "@/lib/access/permissions";
import { detailFromError } from "@/lib/apiError";
import { useAuth } from "@/lib/auth";
import { copyTextToClipboard } from "@/lib/clipboard";
import { uiText } from "@/lib/uiText";

import { type Logo, LogoPicker } from "./LogoPicker";

const DEFAULT_DISPLAY_NAME = uiText("AI voice agent");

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
    const displayName = link.display_name || DEFAULT_DISPLAY_NAME;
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
            toast.error(uiText("Couldn’t copy the link. Open Preview to copy the address."));
        }
    }

    return (
        <div className="flex items-center gap-2 py-4">
            <div className="min-w-0 flex-1">
                <p className="truncate text-sm font-medium" title={displayName} dir="auto">
                    {displayName}
                </p>
                <p className="truncate text-xs text-muted-foreground" title={link.name}>
                    <span>{link.name}</span> ·{" "}
                    {link.unavailable ? (
                        uiText("Unavailable · Duplicate to share again")
                    ) : (
                        <>
                            {!live && "Off · "}
                            {count ? `${count} variable${count === 1 ? "" : "s"} · ` : ""}
                            {link.calls} {link.calls === 1 ? uiText("call") : uiText("calls")}
                        </>
                    )}
                </p>
            </div>
            <Button
                variant="ghost"
                size="sm"
                aria-label={`Copy link for ${link.name}`}
                title={uiText("Copy link")}
                disabled={!live}
                onClick={copy}
            >
                {copied ? <Check className="text-teal-600" /> : <Link2 />}
                <span className="hidden sm:inline" aria-live="polite">
                    {copied ? uiText("Copied") : uiText("Copy link")}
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
                            {uiText("Preview")}
                        </a>
                    </DropdownMenuItem>
                    <DropdownMenuItem onSelect={() => navigate({ kind: "edit", link })}>
                        <Pencil />
                        {uiText("Edit")}
                    </DropdownMenuItem>
                    <DropdownMenuItem onSelect={() => navigate({ kind: "duplicate", link })}>
                        <Copy />
                        {uiText("Duplicate")}
                    </DropdownMenuItem>
                    <DropdownMenuSeparator />
                    <DropdownMenuItem variant="destructive" onSelect={() => navigate({ kind: "delete", link })}>
                        <Trash2 />
                        {uiText("Delete")}
                    </DropdownMenuItem>
                </DropdownMenuContent>
            </DropdownMenu>
        </div>
    );
}

function LinkForm({
    workflowId,
    screen,
    data,
    busy,
    cancel,
    save,
}: {
    workflowId: number;
    screen: Exclude<Screen, { kind: "list" }>;
    data: ShareLinks;
    busy: boolean;
    cancel?: () => void;
    save: (settings: ShareLinkSettings, file?: File) => void;
}) {
    const source = "link" in screen ? screen.link : undefined;
    let number = 1;
    while (data.links.some((link) => link.name === `Share link ${number}`)) number++;
    const fallback = `Share link ${number}`;
    const [logo, setLogo] = useState<Logo>(source?.logo_id ?? null);
    const [displayName, setDisplayName] = useState(source?.display_name ?? "");
    const [description, setDescription] = useState(source?.description ?? "");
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
        if (keys.some((key) => !key)) return setError(uiText("Give each value a variable name."));
        if (new Set(keys).size !== keys.length) return setError(uiText("Each variable needs a unique name."));
        setError("");
        const settings: ShareLinkSettings = {
            name: name.trim() || fallback,
            display_name: displayName.trim(),
            description: description.trim(),
            context: Object.fromEntries(entries),
        };
        // An unrelated edit should neither revalidate nor overwrite a saved logo.
        if (screen.kind === "duplicate" && typeof logo === "string") settings.logo_id = logo;
        if (screen.kind === "edit" && source?.logo_id && logo === null) settings.logo_id = null;
        save(settings, logo instanceof File ? logo : undefined);
    }

    return (
        <form onSubmit={submit} className="space-y-5">
            <LogoPicker workflowId={workflowId} logo={logo} onChange={setLogo} busy={busy} />
            <div className="space-y-2">
                <Label htmlFor="display-name">{uiText("Public name")}</Label>
                <Input
                    id="display-name"
                    disabled={busy}
                    placeholder={DEFAULT_DISPLAY_NAME}
                    value={displayName}
                    maxLength={80}
                    onChange={(e) => setDisplayName(e.target.value)}
                />
            </div>
            <div className="space-y-2">
                <Label htmlFor="share-description">
                    {uiText("Description")} <span className="font-normal text-muted-foreground">{uiText("(optional)")}</span>
                </Label>
                <Textarea
                    id="share-description"
                    disabled={busy}
                    placeholder={uiText("What can visitors ask about?")}
                    value={description}
                    maxLength={240}
                    rows={2}
                    onChange={(e) => setDescription(e.target.value)}
                />
                <p className="text-xs text-muted-foreground">
                    {uiText("This name and description appear on the call page and in link previews. Your agent’s workspace name stays private.")}
                </p>
            </div>
            <details
                className="group rounded-lg border px-3"
                open={!!Object.keys(source?.context ?? {}).length || undefined}
            >
                <summary className="flex cursor-pointer list-none items-center gap-2 py-3 text-sm font-medium">
                    <ChevronDown className="size-4 -rotate-90 group-open:rotate-0" />
                    {uiText("Context and internal label")}
                </summary>
                <div className="space-y-2 pb-3">
                    <Label htmlFor="share-name">{uiText("Internal link label")}</Label>
                    <Input
                        id="share-name"
                        disabled={busy}
                        placeholder={fallback}
                        value={name}
                        maxLength={80}
                        onChange={(e) => setName(e.target.value)}
                    />
                    <p className="text-xs text-muted-foreground">
                        {uiText("Helps your team identify this link in call history. Visitors won’t see it.")}
                    </p>
                    <h3 className="pt-3 text-sm font-medium">{uiText("Context variables")}</h3>
                    <p className="text-xs text-muted-foreground">
                        {uiText("These values apply to every call on this link. Leave values blank to omit them. The agent may say them aloud, so avoid secrets and personal data.")}
                    </p>
                    {rows.map(({ key, value }, index) => (
                        <div key={index} className="flex items-center gap-1">
                            <Input
                                disabled={busy}
                                className="min-w-0 flex-1"
                                aria-label={`Variable ${index + 1}`}
                                placeholder={uiText("Variable")}
                                value={key}
                                maxLength={64}
                                onChange={(e) =>
                                    setRows(rows.map((row, i) => (i === index ? { ...row, key: e.target.value } : row)))
                                }
                            />
                            <Input
                                disabled={busy}
                                className="min-w-0 flex-1"
                                aria-label={`Value for ${key || index + 1}`}
                                placeholder={uiText("Value")}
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
                                disabled={busy}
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
                        disabled={busy}
                        variant="ghost"
                        size="sm"
                        onClick={() => setRows([...rows, { key: "", value: "" }])}
                    >
                        <Plus />
                        {uiText("Add variable")}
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
                        {uiText("Cancel")}
                    </Button>
                )}
                <Button type="submit" disabled={busy}>
                    {busy && <LoaderCircle className="animate-spin" />}
                    {screen.kind === "edit" ? uiText("Save changes") : uiText("Create link")}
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
    if (loading || !user) return <SpinLoader label={uiText("Opening Share Agent…")} />;

    return (
        <PageShell width="narrow">
            {can(Perm.WORKFLOWS_PUBLISH) ? (
                <AgentLinks key={`${user.id}:${workflowId}`} workflowId={Number(workflowId)} />
            ) : (
                <>
                    <BackToAgent workflowId={Number(workflowId)} />
                    <p role="alert" className="mt-6">
                        {uiText("You need permission to publish this agent to manage its share links.")}
                    </p>
                </>
            )}
        </PageShell>
    );
}

function BackToAgent({ workflowId, name }: { workflowId: number; name?: string }) {
    return (
        <Link
            href={`/workflow/${workflowId}`}
            className="inline-flex max-w-full items-center gap-2 text-sm text-muted-foreground hover:text-foreground"
        >
            <ArrowLeft className="size-4 shrink-0" />
            <span className="truncate">{uiText("Back to")} {name || uiText("editor")}</span>
        </Link>
    );
}

function AgentLinks({ workflowId }: { workflowId: number }) {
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
                if (result.error || !result.data) setError(detailFromError(result.error, uiText("Couldn’t load share links.")));
                else setData(result.data);
            })
            .catch(() => {
                if (!controller.signal.aborted) setError(uiText("Couldn’t load share links."));
            });
        return () => controller.abort();
    }, [workflowId, retry]);

    async function change(link?: ShareLink, settings?: ShareLinkSettings | { active: boolean }, file?: File) {
        if (!data || busy) return;
        setBusy(true);
        setError("");
        try {
            if (file && settings && "name" in settings) {
                const upload = await uploadLogo({ path, body: { file } });
                if (upload.error || !upload.data)
                    return setError(detailFromError(upload.error, "Couldn’t upload this logo."));
                settings = { ...settings, logo_id: upload.data };
            }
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
            setError(uiText("Couldn’t save your changes. Please try again."));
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
                          ? uiText("Edit link")
                          : action.kind === "duplicate"
                            ? uiText("Duplicate link")
                            : uiText("New share link")}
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
                        {uiText("This link will stop working permanently. Past calls will stay in your history.")}
                    </p>
                    <div className="flex justify-end gap-2">
                        <Button variant="outline" disabled={busy} onClick={back}>
                            {uiText("Cancel")}
                        </Button>
                        <Button variant="destructive" disabled={busy} onClick={() => change(action.link)}>
                            {uiText("Delete link")}
                        </Button>
                    </div>
                </>
            ) : (
                <>
                    {action.kind === "edit" && (
                        <p className="text-sm text-muted-foreground">{uiText("Your changes will appear at the same URL.")}</p>
                    )}
                    <LinkForm
                        workflowId={workflowId}
                        screen={action}
                        data={data}
                        busy={busy}
                        cancel={firstLink ? undefined : back}
                        save={(settings, file) => change(action.kind === "edit" ? action.link : undefined, settings, file)}
                    />
                </>
            )}
        </section>
    );

    return (
        <>
            <BackToAgent workflowId={workflowId} name={data?.agent_name} />
            <header className="mt-6 space-y-2 border-b pb-6">
                <div className="flex flex-wrap items-center justify-between gap-3">
                    <h1 className="text-2xl font-semibold tracking-tight">{uiText("Share Agent")}</h1>
                    {data && action.kind === "list" && (
                        <Button size="sm" disabled={busy} onClick={() => navigate({ kind: "new" })}>
                            <Plus /> {uiText("New share link")}
                        </Button>
                    )}
                </div>
                <p className="text-sm text-muted-foreground">
                    {uiText("Anyone with a link can call the latest published version. Calls use workspace credits.")}
                </p>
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
                            {uiText("Try again")}
                        </Button>
                    )}
                </div>
            )}
            {!data && !error && <SpinLoader label={uiText("Loading links")} inline />}
            {action.kind === "new" && editor}
            {data && !firstLink && (
                <ul aria-label={uiText("Share links")} className="divide-y border-b">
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
