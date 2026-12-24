import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { toast } from "sonner";

import {
    createShareCardApiV1WorkflowWorkflowIdShareCardPost,
    getShareCardApiV1WorkflowWorkflowIdShareCardGet,
    turnOffShareCardApiV1WorkflowWorkflowIdShareCardDelete,
    updateShareCardApiV1WorkflowWorkflowIdShareCardPatch,
} from "@/client/sdk.gen";
import type { ShareCardResponse, ShareCardUpdate } from "@/client/types.gen";

const REFRESH_MS = 5000;
// Requests wait for each other, so one on a dead connection must not hold up the rest.
const TIMEOUT_MS = 15_000;

interface UseShareCardOptions {
    workflowId: number;
    /** The card is loaded, and kept current, only while this is true. */
    active: boolean;
    onLoad: (card: ShareCardResponse) => void;
}

type CardResult = { data?: ShareCardResponse | null; error?: unknown };

/** A workflow's share card on the server. Failed changes are reported here and return null. */
export function useShareCard({ workflowId, active, onLoad }: UseShareCardOptions) {
    // The card on screen. Only loading makes it appear: any other answer that arrives while it is
    // empty must leave it empty, or people could type into a card that is about to be replaced.
    const [card, setCard] = useState<ShareCardResponse | null>(null);
    const [failed, setFailed] = useState(false);
    const loadId = useRef(0);
    const target = useCallback(
        () => ({ path: { workflow_id: workflowId }, signal: AbortSignal.timeout(TIMEOUT_MS) }),
        [workflowId],
    );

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
        const before = latest.current;
        setCard(null);
        setFailed(false);
        // A card that was turned off stays off until its owner turns it back on.
        const { data, error } = await inTurn(async () => {
            const existing = await getShareCardApiV1WorkflowWorkflowIdShareCardGet(target());
            return existing.error || existing.data
                ? existing
                : createShareCardApiV1WorkflowWorkflowIdShareCardPost(target());
        });
        if (id !== loadId.current) return;
        // A change saved just before a failed load has already returned the card.
        const loaded = error || !data ? latest.current : data;
        if (!loaded || (loaded !== data && loaded === before)) return setFailed(true);
        setCard(loaded);
        onLoad(loaded);
    }, [target, onLoad, inTurn]);

    // Before paint, so reopening never shows the card as it was last time.
    useLayoutEffect(() => {
        if (active) void load();
        else loadId.current++;
    }, [active, load]);

    // Keeps "talks left" current while people are using the card. An answer is
    // dropped if a change was made meanwhile.
    const token = card?.token;
    useEffect(() => {
        if (!active || !token) return;
        let stopped = false;
        let asking = false;
        const timer = setInterval(async () => {
            if (document.hidden || asking) return;
            asking = true;
            const before = changes.current;
            const { data, error } = await getShareCardApiV1WorkflowWorkflowIdShareCardGet(target());
            asking = false;
            if (stopped || error || !data || before !== changes.current) return;
            latest.current = data;
            setCard((current) => current && data);
        }, REFRESH_MS);
        return () => {
            stopped = true;
            clearInterval(timer);
        };
    }, [active, token, target]);

    const apply = async (request: () => Promise<CardResult>, problem: string) => {
        changes.current++;
        const { data, error } = await inTurn(request);
        changes.current++;
        if (error || !data) {
            toast.error(`${problem} Please try again.`);
            return null;
        }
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
                    ? updateShareCardApiV1WorkflowWorkflowIdShareCardPatch({ ...target(), body })
                    : { data: latest.current };
            }, "Couldn’t save that change."),
        turnOn: () =>
            apply(() => createShareCardApiV1WorkflowWorkflowIdShareCardPost(target()), "Couldn’t turn the card on."),
        turnOff: () =>
            apply(() => turnOffShareCardApiV1WorkflowWorkflowIdShareCardDelete(target()), "Couldn’t turn the card off."),
    };
}
