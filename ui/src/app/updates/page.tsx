"use client";

import { Ellipsis, Loader2, Newspaper, Pencil, Plus, Trash2 } from "lucide-react";
import { useEffect, useState } from "react";
import { toast } from "sonner";

import { listProductUpdatesApiV1UpdatesGet } from "@/client/sdk.gen";
import type { ProductUpdateFeed } from "@/client/types.gen";
import { PageShell } from "@/components/layout/PageShell";
import { Button } from "@/components/ui/button";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { Skeleton } from "@/components/ui/skeleton";
import { useOnboarding } from "@/context/OnboardingContext";
import { detailFromError } from "@/lib/apiError";
import { useAuth } from "@/lib/auth";
import { cn } from "@/lib/utils";

import { UpdateContent } from "./UpdateContent";
import { type EditorAction, UpdateEditor } from "./UpdateEditor";

const dateFormat = new Intl.DateTimeFormat("en", { day: "numeric", month: "short", year: "numeric" });

export default function UpdatesPage() {
    const { user, loading, redirectToLogin } = useAuth();
    if (loading) return null;
    if (!user) return (
        <PageShell width="narrow" className="text-center">
            <Button onClick={() => redirectToLogin({ returnToCurrentPage: true })}>Sign in to see product updates</Button>
        </PageShell>
    );
    return <UpdatesFeed key={user.id} />;
}

function UpdatesFeed() {
    const { recordProductUpdates } = useOnboarding();
    const [feed, setFeed] = useState<ProductUpdateFeed>();
    const [beforeId, setBeforeId] = useState<number>();
    const [reload, setReload] = useState(0);
    const [error, setError] = useState("");
    const [loading, setLoading] = useState(true);
    const [playingId, setPlayingId] = useState<number>();
    const [editor, setEditor] = useState<EditorAction>();

    useEffect(() => {
        const controller = new AbortController();
        const { signal } = controller;
        async function load() {
            setLoading(true);
            setError("");
            try {
                const { data, error } = await listProductUpdatesApiV1UpdatesGet({ query: { before_id: beforeId }, signal });
                if (signal.aborted) return;
                if (error || !data) {
                    setError(detailFromError(error, "Could not load updates."));
                    return;
                }
                setFeed(current => beforeId && current ? {
                    ...current, items: [...current.items, ...data.items], has_more: data.has_more,
                } : data);
            } catch {
                if (!signal.aborted) setError("Could not load updates. Check your connection.");
            } finally {
                if (!signal.aborted) setLoading(false);
            }
        }
        void load();
        return () => controller.abort();
    }, [beforeId, reload]);

    // A visit counts only after the feed renders in a visible tab. Keep the
    // original boundary for the "New" labels throughout this visit.
    // The descending list can start with locked, silent or editor-only posts.
    const newest = feed?.items.find(post => post.is_new)?.id;
    useEffect(() => {
        if (!newest) return;
        let saving = false;
        let active = true;
        const markSeen = async () => {
            if (document.hidden || saving) return;
            saving = true;
            try {
                await recordProductUpdates({ action: "seen", through_id: newest });
                document.removeEventListener("visibilitychange", markSeen);
            } catch {
                // A failed save should retry when the user returns to this tab.
                if (active) toast.error("Could not clear the updates badge.");
            } finally {
                saving = false;
            }
        };
        document.addEventListener("visibilitychange", markSeen);
        void markSeen();
        return () => {
            active = false;
            document.removeEventListener("visibilitychange", markSeen);
        };
    }, [newest, recordProductUpdates]);

    function openEditor(action: EditorAction) {
        setPlayingId(undefined);
        setEditor(action);
    }

    return (
        <PageShell className="max-w-[58rem] px-5 pb-20 pt-7 sm:px-8 sm:pt-14">
            <div className="mb-7 flex flex-wrap items-center justify-between gap-4 border-b pb-6 sm:mb-9 sm:pb-8">
                <div>
                    <h1 className="text-3xl font-semibold tracking-tight sm:text-4xl">What’s new<span className="hidden sm:inline"> in Dograh</span></h1>
                    <p className="mt-2 text-sm text-muted-foreground sm:text-base">Product launches, improvements, and fixes.</p>
                </div>
                {feed?.can_publish && <Button onClick={() => openEditor({ mode: "new" })}><Plus /> New update</Button>}
            </div>
            {!feed && loading && <div role="status" className="space-y-4 sm:ml-44">
                <span className="sr-only">Loading updates</span>
                <Skeleton className="h-5 w-24" /><Skeleton className="h-8 w-4/5" />
                <Skeleton className="h-20 w-full" /><Skeleton className="aspect-video w-full" />
            </div>}
            {feed?.items.length === 0 && <div className="py-16 text-center">
                <Newspaper className="mx-auto mb-3 size-7 text-muted-foreground" />
                <h2 className="font-semibold">No updates yet</h2>
                <p className="mt-1 text-sm text-muted-foreground">New releases will appear here.</p>
            </div>}
            {feed?.items.map((post, index) => (
                <article key={post.id} className="group/post relative grid gap-3 sm:grid-cols-[9.5rem_1fr] sm:gap-0">
                    <time dateTime={post.published_at} className="text-sm font-medium text-muted-foreground sm:pt-1">
                        {dateFormat.format(new Date(post.published_at))}
                    </time>
                    <div className="relative min-w-0 pb-12 sm:border-l sm:pl-9 sm:group-last-of-type/post:border-transparent">
                        <span aria-hidden className={cn("absolute -left-[5px] top-2 hidden size-[9px] rounded-full sm:block",
                            index === 0 ? "bg-cta ring-4 ring-cta/15" : "bg-neutral-400 dark:bg-neutral-600")} />
                        <UpdateContent post={post} isNew={!!post.is_new}
                            playing={playingId === post.id} onPlay={() => setPlayingId(post.id)}
                            actions={feed.can_publish && (
                                <DropdownMenu modal={false}>
                                    <DropdownMenuTrigger asChild>
                                        <Button variant="ghost" size="icon" className="size-7" aria-label={`Manage ${post.title}`}><Ellipsis /></Button>
                                    </DropdownMenuTrigger>
                                    <DropdownMenuContent align="end">
                                        <DropdownMenuItem onSelect={() => openEditor({ mode: "edit", post })}><Pencil /> Edit</DropdownMenuItem>
                                        <DropdownMenuItem variant="destructive" onSelect={() => openEditor({ mode: "withdraw", post })}><Trash2 /> Withdraw</DropdownMenuItem>
                                    </DropdownMenuContent>
                                </DropdownMenu>
                            )}
                        />
                    </div>
                </article>
            ))}
            {error ? <div role="alert" className="flex flex-wrap items-center justify-center gap-3 text-sm">
                {error} <Button variant="outline" onClick={() => setReload(value => value + 1)}>Try again</Button>
            </div> : feed?.has_more && <div className="text-center">
                <Button variant="outline" disabled={loading} onClick={() => setBeforeId(feed.items.at(-1)?.id)}>
                    {loading && <Loader2 className="animate-spin" />} Load older updates
                </Button>
            </div>}
            {editor && <UpdateEditor action={editor} close={() => setEditor(undefined)} onSaved={() => {
                setEditor(undefined);
                setFeed(undefined);
                setBeforeId(undefined);
                setReload(value => value + 1);
                window.scrollTo({ top: 0 });
            }} />}
        </PageShell>
    );
}
