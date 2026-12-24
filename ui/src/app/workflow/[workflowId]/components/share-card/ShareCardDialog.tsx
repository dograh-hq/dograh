"use client";

import { AlertTriangle, Check, Copy, Download, LoaderCircle, Share2 } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import type { ShareCardResponse, ShareCardUpdate } from "@/client/types.gen";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { copyTextToClipboard } from "@/lib/clipboard";
import { isLocalAddress, phonesCanUse, shareCardUrl, talksText } from "@/lib/shareCard/card";
import { shareCardPicture } from "@/lib/shareCard/picture";

import { ShareCardFace } from "./ShareCardFace";
import { useShareCard } from "./useShareCard";

interface ShareCardDialogProps {
    open: boolean;
    onOpenChange: (open: boolean) => void;
    workflowId: number;
    /** The agent has changes that people who scan the card won't get yet. */
    hasDraft: boolean;
}

const COPIED_MS = 4000;
const DAY_MS = 24 * 60 * 60 * 1000;

const ENDED: Record<Exclude<ShareCardResponse["status"], "live">, string> = {
    off: "This card is off. Nobody can use it.",
    expired: "This card has expired.",
    used_up: "This card has used all its talks.",
};

function timeLeft(expiresAt: string): string {
    const days = Math.ceil((new Date(expiresAt).getTime() - Date.now()) / DAY_MS);
    return days <= 1 ? "Ends within a day" : `Ends in ${days} days`;
}

export function ShareCardDialog({ open, onOpenChange, workflowId, hasDraft }: ShareCardDialogProps) {
    // What is being typed, until it is saved.
    const [draft, setDraft] = useState<{ title?: string; sharer?: string; talks?: string }>({});
    const [busy, setBusy] = useState(false);
    const [copied, setCopied] = useState(false);

    const origin = typeof window === "undefined" ? "" : window.location.origin;

    const copyLink = useCallback(
        async (token: string) => {
            await copyTextToClipboard(shareCardUrl(origin, token));
            setCopied(true);
        },
        [origin],
    );

    useEffect(() => {
        if (!copied) return;
        const timer = setTimeout(() => setCopied(false), COPIED_MS);
        return () => clearTimeout(timer);
    }, [copied]);

    // Opening the card is asking to share it. Browsers that only copy straight
    // after a click leave it to the button.
    const copyIfLive = useCallback(
        (loaded: ShareCardResponse) => {
            setDraft({});
            if (loaded.status === "live") copyLink(loaded.token).catch(() => {});
        },
        [copyLink],
    );
    const { card, failed, load, save, turnOn, turnOff } = useShareCard({ workflowId, active: open, onLoad: copyIfLive });

    const live = card?.status === "live";
    const url = card ? shareCardUrl(origin, card.token) : "";
    const title = draft.title ?? card?.title ?? "";
    const sharer = draft.sharer ?? card?.sharer ?? "";
    const saving = useRef<typeof draft>(null);

    /** Saves whatever was typed. An empty title or number goes back to the old one. */
    const saveText = async () => {
        if (!card || saving.current === draft) return;
        saving.current = draft;
        const talks = Number(draft.talks) || card.talks;
        const changes: ShareCardUpdate = {
            ...(title.trim() && title.trim() !== card.title && { title: title.trim() }),
            ...(sharer.trim() !== card.sharer && { sharer: sharer.trim() }),
            // Saving a number starts a fresh count, so only when it was changed.
            ...(talks !== card.talks && { talks }),
        };
        const saved = Object.keys(changes).length ? await save(changes) : card;
        saving.current = null;
        // Keep what was typed if it wasn't saved, or changed while it was saving.
        if (saved) setDraft((current) => (current === draft ? {} : current));
    };

    /**
     * The picture of the card as it looks now. It doesn't wait for the save: browsers only open
     * sharing right after a click, and a slow request would use that up.
     */
    const picture = (card: ShareCardResponse) => {
        void saveText();
        const talks = Number(draft.talks) || card.talks;
        return shareCardPicture(
            {
                ...card,
                title: title.trim() || card.title,
                sharer: sharer.trim(),
                talks_limit: talks === card.talks ? card.talks_limit : card.talks_used + talks,
            },
            url,
        );
    };

    const run = async (action: () => Promise<unknown>) => {
        setBusy(true);
        try {
            await action();
        } finally {
            setBusy(false);
        }
    };

    const download = (card: ShareCardResponse) =>
        run(async () => {
            try {
                const file = await picture(card);
                const link = document.createElement("a");
                link.href = URL.createObjectURL(file);
                link.download = file.name;
                link.click();
                setTimeout(() => URL.revokeObjectURL(link.href), 10_000);
            } catch {
                toast.error("Couldn’t create the image");
            }
        });

    const share = (card: ShareCardResponse) =>
        run(async () => {
            try {
                const files = [await picture(card)];
                const text = `Talk to ${title.trim() || card.title}: ${url}`;
                await navigator.share(navigator.canShare?.({ files }) ? { files, text } : { text });
            } catch (error) {
                if ((error as Error)?.name !== "AbortError") toast.error("Couldn’t open sharing. Copy the link instead.");
            }
        });

    const canShare = typeof navigator !== "undefined" && typeof navigator.share === "function";

    return (
        <Dialog
            open={open}
            onOpenChange={(next) => {
                // Closing with Escape skips the field's blur, so save here too.
                if (!next && live) void saveText();
                onOpenChange(next);
            }}
        >
            <DialogContent className="max-h-[calc(100dvh-2rem)] overflow-y-auto sm:max-w-md">
                <DialogHeader>
                    <DialogTitle>Share as card</DialogTitle>
                    <DialogDescription>Paste it in any chat. People tap it and talk to your agent, with no app or login.</DialogDescription>
                </DialogHeader>

                {!card && (
                    <div className="flex min-h-96 flex-col items-center justify-center gap-3 text-sm text-muted-foreground">
                        {failed ? (
                            <>
                                <p>Couldn’t make the card.</p>
                                <Button variant="outline" onClick={() => void load()}>Try again</Button>
                            </>
                        ) : (
                            <LoaderCircle className="h-6 w-6 animate-spin" aria-label="Making your card" />
                        )}
                    </div>
                )}

                {card && (
                    <>
                        <ShareCardFace
                            card={card}
                            url={url}
                            title={title}
                            sharer={sharer.trim()}
                            onTitleChange={(title) => setDraft((typed) => ({ ...typed, title }))}
                            onTitleDone={() => void saveText()}
                        />

                        {live ? (
                            <>
                                <div className="flex justify-center gap-2" role="group" aria-label="Card color">
                                    {card.colors.map((color) => (
                                        <button
                                            key={color}
                                            type="button"
                                            aria-label={`Use color ${color}`}
                                            aria-pressed={color === card.color}
                                            onClick={() => {
                                                if (color !== card.color) void save({ color: color as ShareCardUpdate["color"] });
                                            }}
                                            className="h-7 w-7 cursor-pointer rounded-full ring-offset-2 ring-offset-background focus-visible:ring-2 aria-pressed:ring-2 aria-pressed:ring-foreground"
                                            style={{ backgroundColor: color }}
                                        />
                                    ))}
                                </div>

                                <div className="flex items-center gap-3">
                                    <Input
                                        value={sharer}
                                        onChange={(event) => setDraft((typed) => ({ ...typed, sharer: event.target.value }))}
                                        onBlur={() => void saveText()}
                                        onKeyDown={(event) => {
                                            if (event.key === "Enter") event.currentTarget.blur();
                                        }}
                                        maxLength={40}
                                        placeholder="Your name"
                                        aria-label="Your name"
                                    />
                                    <label className="flex shrink-0 items-center gap-2 text-sm text-muted-foreground">
                                        <Input
                                            value={draft.talks ?? card.talks}
                                            onChange={(event) =>
                                                setDraft((typed) => ({ ...typed, talks: event.target.value.replace(/\D/g, "") }))
                                            }
                                            onBlur={() => void saveText()}
                                            onKeyDown={(event) => {
                                                if (event.key === "Enter") event.currentTarget.blur();
                                            }}
                                            inputMode="numeric"
                                            maxLength={4}
                                            aria-label="Number of talks"
                                            className="w-16 text-center text-foreground"
                                        />
                                        talks
                                    </label>
                                </div>

                                <Button
                                    size="lg"
                                    className="w-full"
                                    onClick={() => void copyLink(card.token).catch(() => toast.error("Couldn’t copy the link"))}
                                >
                                    {copied ? <Check /> : <Copy />}
                                    <span aria-live="polite">{copied ? "Link copied. Paste it in any chat" : "Copy link"}</span>
                                </Button>
                                <div className="flex gap-2">
                                    {canShare && (
                                        <Button variant="outline" className="flex-1" disabled={busy} onClick={() => void share(card)}>
                                            <Share2 />
                                            Share
                                        </Button>
                                    )}
                                    <Button variant="outline" className="flex-1" disabled={busy} onClick={() => void download(card)}>
                                        <Download />
                                        Download picture
                                    </Button>
                                </div>

                                {!phonesCanUse(origin) && (
                                    <p role="note" className="flex gap-2 rounded-md border border-amber-500/40 bg-amber-500/10 p-3 text-sm">
                                        <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-500" />
                                        {isLocalAddress(origin)
                                            ? "This Dograh runs on your computer only, so phones can’t open the card. Open Dograh at a public https address to share it."
                                            : "Phones only allow the microphone on https addresses. Open Dograh at an https address to share this card."}
                                    </p>
                                )}
                                {hasDraft && (
                                    <p className="text-center text-sm text-muted-foreground">
                                        People will hear your last published version, not your draft.
                                    </p>
                                )}

                                <div className="flex items-center justify-between text-sm text-muted-foreground">
                                    <span>
                                        {talksText(card.talks_limit - card.talks_used)} left · {timeLeft(card.expires_at)}
                                    </span>
                                    <Button variant="ghost" size="sm" disabled={busy} onClick={() => void run(turnOff)}>
                                        Turn off
                                    </Button>
                                </div>
                            </>
                        ) : (
                            <div className="space-y-3 text-center text-sm">
                                <p>{ENDED[card.status as keyof typeof ENDED]}</p>
                                <Button className="w-full" disabled={busy} onClick={() => void run(turnOn)}>
                                    {busy && <LoaderCircle className="animate-spin" />}
                                    {card.status === "off" ? "Turn on" : "Renew"} for {talksText(card.talks)}, 7 days
                                </Button>
                                {/* A card a teammate turned off gets a new link, so don't promise this there. */}
                                {card.status !== "off" && (
                                    <p className="text-muted-foreground">The QR code stays the same.</p>
                                )}
                            </div>
                        )}
                    </>
                )}
            </DialogContent>
        </Dialog>
    );
}
