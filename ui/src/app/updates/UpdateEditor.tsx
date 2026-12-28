import { Eye, Loader2 } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";

import {
    editProductUpdateApiV1UpdatesPostIdPut,
    previewProductUpdateApiV1UpdatesPreviewPost,
    publishProductUpdateApiV1UpdatesPost,
    withdrawProductUpdateApiV1UpdatesPostIdDelete,
} from "@/client/sdk.gen";
import type { Feature, ProductUpdate, ProductUpdateContent, ProductUpdateDraft } from "@/client/types.gen";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { detailFromError } from "@/lib/apiError";

import { UpdateContent } from "./UpdateContent";

const featureLabels: Record<Feature, string> = {
    live_calls: "Live call monitoring",
    multi_workspace: "Multiple workspaces",
    member_invites: "Member invitations",
    role_assignment: "Member roles",
    sso_oidc: "Single sign-on",
    audit_log: "Audit log",
    custom_roles: "Custom roles",
};

export type EditorAction = { mode: "new"; post?: undefined } | { mode: "edit" | "withdraw"; post: ProductUpdate };

export function UpdateEditor({ action, close, onSaved }: {
    action: EditorAction;
    close: () => void;
    onSaved: () => void;
}) {
    const { mode, post } = action;
    const [draft, setDraft] = useState<ProductUpdateDraft>({
        title: post?.title ?? "",
        body: post?.body ?? "",
        category: post?.category ?? "Feature",
        video_url: post?.youtube_id ? `https://youtu.be/${post.youtube_id}` : null,
        docs_url: post?.docs_url ?? null,
        audience: post?.audience ?? "all",
        min_version: post?.min_version ?? null,
        required_feature: (post?.required_feature as Feature | undefined) ?? null,
        notify: post?.notify ?? true,
    });
    const [preview, setPreview] = useState<ProductUpdateContent>();
    const [playing, setPlaying] = useState(false);
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState("");
    const withdrawing = mode === "withdraw";
    const editing = mode === "edit";

    const submit = async (event: React.FormEvent) => {
        event.preventDefault();
        if (busy) return;
        setBusy(true);
        setError("");
        try {
            if (!withdrawing && !preview) {
                const result = await previewProductUpdateApiV1UpdatesPreviewPost({ body: draft });
                if (result.error || !result.data) {
                    setError(detailFromError(result.error, "Could not preview this update."));
                    return;
                }
                setPreview(result.data);
                return;
            }
            const result = withdrawing
                ? await withdrawProductUpdateApiV1UpdatesPostIdDelete({ path: { post_id: post.id } })
                : editing
                    ? await editProductUpdateApiV1UpdatesPostIdPut({ path: { post_id: post.id }, body: draft })
                    : await publishProductUpdateApiV1UpdatesPost({ body: draft });
            if (result.error) {
                setError(detailFromError(result.error, "Could not save this update."));
                return;
            }
            toast.success(withdrawing ? "Update withdrawn" : editing ? "Changes saved" : "Update published");
            onSaved();
        } catch {
            setError("Could not reach Dograh. Check your connection and try again.");
        } finally {
            setBusy(false);
        }
    };

    return (
        <Dialog open onOpenChange={open => { if (!open && !busy) close(); }}>
            <DialogContent className="max-h-[90dvh] overflow-y-auto sm:max-w-xl">
                <DialogHeader>
                    <DialogTitle>{withdrawing ? "Withdraw update?" : preview ? "Preview update" : editing ? "Edit update" : "New update"}</DialogTitle>
                    <DialogDescription className="[overflow-wrap:anywhere]">
                        {withdrawing ? `“${post.title}” will be removed from the public feed. Installations will remove it on their next sync.`
                            : editing ? "Edits update the public feed and keep existing read receipts."
                            : "This post and its video link will be public. Audience settings control where the post appears in Dograh."}
                    </DialogDescription>
                </DialogHeader>
                <form className="grid min-w-0 gap-5" onSubmit={submit}>
                    {preview ? <UpdateContent post={preview} playing={playing} onPlay={() => setPlaying(true)} /> : !withdrawing && (
                        <fieldset disabled={busy} className="grid min-w-0 gap-4">
                            <div className="grid gap-2">
                                <Label htmlFor="update-title">Title</Label>
                                <Input id="update-title" value={draft.title} maxLength={120} required placeholder="What did you launch?"
                                    onChange={e => setDraft({ ...draft, title: e.target.value })} />
                            </div>
                            <fieldset className="flex flex-wrap gap-2">
                                <legend className="mb-2 text-sm font-medium">Category</legend>
                                {(["Feature", "Improvement", "Fix"] as const).map(category => (
                                    <Button key={category} type="button" size="sm" variant={draft.category === category ? "default" : "outline"}
                                        aria-pressed={draft.category === category} onClick={() => setDraft({ ...draft, category })}>
                                        {category}
                                    </Button>
                                ))}
                            </fieldset>
                            <div className="grid gap-2">
                                <Label htmlFor="update-body">Description</Label>
                                <Textarea id="update-body" className="min-h-28 max-h-64" value={draft.body} maxLength={3000} required
                                    placeholder="Explain what changed, why it helps, and where to try it."
                                    onChange={e => setDraft({ ...draft, body: e.target.value })} />
                            </div>
                            <div className="grid gap-2">
                                <Label htmlFor="update-video">YouTube link (optional)</Label>
                                <Input id="update-video" type="url" maxLength={2048} placeholder="https://youtu.be/…" value={draft.video_url ?? ""}
                                    onChange={e => setDraft({ ...draft, video_url: e.target.value || null })} />
                                <p className="text-xs text-muted-foreground">Use a public or unlisted video with embedding enabled. Test playback in the preview.</p>
                            </div>
                            <div className="grid gap-2">
                                <Label htmlFor="update-docs">Dograh guide (optional)</Label>
                                <Input id="update-docs" type="url" maxLength={2048} placeholder="https://docs.dograh.com/…" value={draft.docs_url ?? ""}
                                    onChange={e => setDraft({ ...draft, docs_url: e.target.value || null })} />
                            </div>
                            <div className="grid gap-4 sm:grid-cols-2">
                                <div className="grid gap-2">
                                    <Label htmlFor="update-audience">Show in</Label>
                                    <select id="update-audience" className="h-9 rounded-md border bg-background px-2 text-sm" value={draft.audience}
                                        onChange={e => setDraft({ ...draft, audience: e.target.value as ProductUpdateDraft["audience"] })}>
                                        <option value="all">All deployments</option>
                                        <option value="cloud">Dograh Cloud</option>
                                        <option value="self_hosted">Self-hosted</option>
                                    </select>
                                </div>
                                <div className="grid gap-2">
                                    <Label htmlFor="update-version">Minimum version (optional)</Label>
                                    <Input id="update-version" placeholder="e.g. 1.55.0" maxLength={20} value={draft.min_version ?? ""}
                                        onChange={e => setDraft({ ...draft, min_version: e.target.value.trim() || null })} />
                                </div>
                            </div>
                            <div className="grid gap-2">
                                <Label htmlFor="update-feature">Required feature</Label>
                                <select id="update-feature" className="h-9 rounded-md border bg-background px-2 text-sm" value={draft.required_feature ?? ""}
                                    onChange={e => setDraft({ ...draft, required_feature: (e.target.value || null) as Feature | null })}>
                                    <option value="">Available to everyone</option>
                                    {Object.entries(featureLabels).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
                                </select>
                                {draft.required_feature && <p className="text-xs text-muted-foreground">People without this feature see an Enterprise label in the feed and receive no notice.</p>}
                            </div>
                            <Label className="flex items-center gap-2">
                                <input type="checkbox" checked={draft.notify}
                                    onChange={e => setDraft({ ...draft, notify: e.target.checked })} />
                                Show a pop-up and unread badge to eligible users
                            </Label>
                        </fieldset>
                    )}
                    {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
                    <DialogFooter>
                        <Button type="button" variant="outline" disabled={busy} onClick={() => {
                            if (!preview) return close();
                            setPreview(undefined);
                            setPlaying(false);
                            setError("");
                        }}>{preview ? "Back to editor" : "Cancel"}</Button>
                        <Button type="submit" disabled={busy} variant={withdrawing ? "destructive" : "default"}>
                            {busy ? <Loader2 className="animate-spin" /> : !withdrawing && !preview && <Eye />}
                            {withdrawing ? "Withdraw" : !preview ? "Preview" : editing ? "Save changes" : "Publish update"}
                        </Button>
                    </DialogFooter>
                </form>
            </DialogContent>
        </Dialog>
    );
}
