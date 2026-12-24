import { useMemo } from "react";

import type { ShareCardResponse } from "@/client/types.gen";
import { CARD_ROLE, qrPath, shareCardLine } from "@/lib/shareCard/card";

function QrCode({ url }: { url: string }) {
    const { size, path } = useMemo(() => qrPath(url), [url]);
    return (
        <svg viewBox={`0 0 ${size} ${size}`} role="img" aria-label="QR code" shapeRendering="crispEdges" className="w-full rounded-2xl bg-white">
            <path d={path} fill="#111" />
        </svg>
    );
}

interface ShareCardFaceProps {
    card: ShareCardResponse;
    url: string;
    title: string;
    sharer: string;
    onTitleChange: (title: string) => void;
    onTitleDone: () => void;
}

/** The card as people see it. Its title is edited in place. */
export function ShareCardFace({ card, url, title, sharer, onTitleChange, onTitleDone }: ShareCardFaceProps) {
    const live = card.status === "live";
    return (
        <div
            className={`mx-auto w-full max-w-72 rounded-3xl px-6 pb-4 pt-5 text-center text-white transition-[background-color,opacity] ${live ? "" : "opacity-40"}`}
            style={{ backgroundColor: card.color }}
        >
            <input
                value={title}
                onChange={(event) => onTitleChange(event.target.value)}
                onBlur={onTitleDone}
                onKeyDown={(event) => {
                    if (event.key === "Enter") event.currentTarget.blur();
                }}
                maxLength={60}
                disabled={!live}
                aria-label="Name on the card"
                className="w-full rounded-md bg-transparent px-1 text-center text-xl font-bold outline-none hover:bg-black/15 focus:bg-black/20"
            />
            <p className="mb-3 text-sm">{CARD_ROLE}</p>
            <QrCode url={url} />
            <p className="mt-3 font-semibold">Scan to talk to me</p>
            <p className="mt-1 text-balance break-words text-xs">{shareCardLine(sharer, card.talks_limit - card.talks_used)}</p>
        </div>
    );
}
