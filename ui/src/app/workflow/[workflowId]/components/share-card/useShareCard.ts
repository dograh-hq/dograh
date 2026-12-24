import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";

import {
    createShareCardApiV1WorkflowWorkflowIdShareCardPost,
    getShareCardApiV1WorkflowWorkflowIdShareCardGet,
    turnOffShareCardApiV1WorkflowWorkflowIdShareCardDelete,
    updateShareCardApiV1WorkflowWorkflowIdShareCardPatch,
} from "@/client/sdk.gen";
import type { ShareCardResponse, ShareCardUpdate } from "@/client/types.gen";

const REFRESH_MS = 5000;

interface UseShareCardOptions {
    workflowId: number;
    /** The card is loaded, and kept current, only while this is true. */
    active: boolean;
    onLoad: (card: ShareCardResponse) => void;
}

type CardResult = { data?: ShareCardResponse | null; error?: unknown };

/** A workflow's share card on the server. Failed changes are reported here and return null. */
export function useShareCard({ workflowId, active, onLoad }: UseShareCardOptions) {
    // The card on screen. Empty while it loads, even when a change is still being saved.
    const [card, setCard] = useState<ShareCardResponse | null>(null);
    const [failed, setFailed] = useState(false);
    const loadId = useRef(0);
    const path = useMemo(() => ({ workflow_id: workflowId }), [workflowId]);

    // The card as last saved, whatever is on screen. Requests that waited their turn build on it.
    const latest = useRef<ShareCardResponse | null>(null);
    // Requests run one at a time, so an older answer can never replace a newer one.
    const queue = useRef<Promise<unknown>>(Promise.resolve());
    const changes = useRef(0);
    const inTurn = useCallback((request: () => Promise<CardResult>): Promise<CardResult> => {
        const result = queue.current.then(request).then((answer) => {
            if (!answer.error && answer.data) latest.current = answer.data;
            return answer;
        });
        queue.current = result.catch(() => {});
        return result;
    }, []);

    const load = useCallback(async () => {
        const id = ++loadId.current;
        setCard(null);
        setFailed(false);
        // A card that was turned off stays off until its owner turns it back on.
        const { data, error } = await inTurn(async () => {
            const existing = await getShareCardApiV1WorkflowWorkflowIdShareCardGet({ path });
            return existing.error || existing.data
                ? existing
                : createShareCardApiV1WorkflowWorkflowIdShareCardPost({ path });
        });
        if (id !== loadId.current) return;
        if (error || !data) return setFailed(true);
        setCard(data);
        onLoad(data);
    }, [path, onLoad, inTurn]);

    // Before paint, so reopening never shows the card as it was last time.
    useLayoutEffect(() => {
        if (active) void load();
        else loadId.current++;
    }, [active, load]);

    // Keeps "talks left" current while people are using the card. Only the
    // counters are taken, and none if a change was made meanwhile.
    const token = card?.token;
    useEffect(() => {
        if (!active || !token) return;
        const timer = setInterval(async () => {
            if (document.hidden) return;
            const before = changes.current;
            const { data, error } = await getShareCardApiV1WorkflowWorkflowIdShareCardGet({ path });
            if (error || !data || before !== changes.current) return;
            const { status, talks_used, talks_limit, expires_at } = data;
            if (latest.current?.token !== data.token) return;
            latest.current = { ...latest.current, status, talks_used, talks_limit, expires_at };
            setCard(latest.current);
        }, REFRESH_MS);
        return () => clearInterval(timer);
    }, [active, token, path]);

    const apply = async (request: () => Promise<CardResult>, problem: string) => {
        changes.current++;
        const { data, error } = await inTurn(request);
        changes.current++;
        if (error || !data) {
            toast.error(`${problem} Please try again.`);
            return null;
        }
        // After reopening, the load that follows shows the card.
        setCard((current) => current && data);
        return data;
    };

    return {
        card,
        failed,
        load,
        /** Saves what `changesTo` makes of the card once earlier changes are done, if anything. */
        save: (changesTo: (card: ShareCardResponse) => ShareCardUpdate) =>
            apply(async () => {
                const body = latest.current ? changesTo(latest.current) : {};
                return Object.keys(body).length
                    ? updateShareCardApiV1WorkflowWorkflowIdShareCardPatch({ path, body })
                    : { data: latest.current };
            }, "Couldn’t save that change."),
        turnOn: () =>
            apply(() => createShareCardApiV1WorkflowWorkflowIdShareCardPost({ path }), "Couldn’t turn the card on."),
        turnOff: () =>
            apply(() => turnOffShareCardApiV1WorkflowWorkflowIdShareCardDelete({ path }), "Couldn’t turn the card off."),
    };
}
