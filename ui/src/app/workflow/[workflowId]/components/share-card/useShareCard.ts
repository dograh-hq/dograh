import { useCallback, useEffect, useMemo, useRef, useState } from "react";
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

/** A workflow's share card on the server. Failed changes are reported here and return null. */
export function useShareCard({ workflowId, active, onLoad }: UseShareCardOptions) {
    const [card, setCard] = useState<ShareCardResponse | null>(null);
    const [failed, setFailed] = useState(false);
    const loadId = useRef(0);
    const path = useMemo(() => ({ workflow_id: workflowId }), [workflowId]);

    const load = useCallback(async () => {
        const id = ++loadId.current;
        setFailed(false);
        // A card that was turned off stays off until its owner turns it back on.
        const existing = await getShareCardApiV1WorkflowWorkflowIdShareCardGet({ path });
        const { data } =
            existing.error || existing.data
                ? existing
                : await createShareCardApiV1WorkflowWorkflowIdShareCardPost({ path });
        if (id !== loadId.current) return;
        if (!data) return setFailed(true);
        setCard(data);
        onLoad(data);
    }, [path, onLoad]);

    useEffect(() => {
        if (active) void load();
        else loadId.current++;
    }, [active, load]);

    // Keeps "talks left" current while people are using the card. Only the
    // counters are taken, so it can't undo a change that is being saved.
    const token = card?.token;
    useEffect(() => {
        if (!active || !token) return;
        const timer = setInterval(async () => {
            if (document.hidden) return;
            const { data } = await getShareCardApiV1WorkflowWorkflowIdShareCardGet({ path });
            if (!data) return;
            const { status, talks_used, talks_limit, expires_at } = data;
            setCard((current) =>
                current?.token === data.token ? { ...current, status, talks_used, talks_limit, expires_at } : current,
            );
        }, REFRESH_MS);
        return () => clearInterval(timer);
    }, [active, token, path]);

    const apply = async (request: Promise<{ data?: ShareCardResponse }>, problem: string) => {
        const { data } = await request;
        if (data) setCard(data);
        else toast.error(`${problem} Please try again.`);
        return data ?? null;
    };

    return {
        card,
        failed,
        load,
        save: (changes: ShareCardUpdate) =>
            apply(
                updateShareCardApiV1WorkflowWorkflowIdShareCardPatch({ path, body: changes }),
                "Couldn’t save that change.",
            ),
        turnOn: () =>
            apply(createShareCardApiV1WorkflowWorkflowIdShareCardPost({ path }), "Couldn’t turn the card on."),
        turnOff: () =>
            apply(turnOffShareCardApiV1WorkflowWorkflowIdShareCardDelete({ path }), "Couldn’t turn the card off."),
    };
}
