import type { RealtimeFeedbackMessage } from "@/components/workflow/conversation";

// User events contain a running transcript. Model events are deltas with
// their own whitespace. Both can arrive while the other speaker is active.
export function updateDuplexTranscript(
    messages: RealtimeFeedbackMessage[],
    type: "user-transcription" | "bot-text",
    payload: { duplex_transcript_id: string; text: string; final?: boolean },
): RealtimeFeedbackMessage[] {
    const id = `duplex-${type}-${payload.duplex_transcript_id}`;
    const separator = payload.duplex_transcript_id.indexOf(":");
    const duplexSession = separator > 0 ? payload.duplex_transcript_id.slice(0, separator) : undefined;
    const active = messages.findLast(row => row.duplexSession)?.duplexSession;
    if (duplexSession && active && duplexSession !== active) {
        // New interactions use fixed-width monotonic prefixes. Older servers
        // use opaque IDs, so only reject those once we have seen them.
        const ordered = /^\d{20}$/;
        const stale = ordered.test(duplexSession) && ordered.test(active)
            ? duplexSession < active
            : messages.some(row => row.duplexSession === duplexSession);
        if (stale) return messages;
    }
    const index = messages.findIndex(message => message.id === id);
    const final = payload.final ?? false;
    if (index < 0) {
        // Duplex has one model turn at a time, but continuous audio can
        // bridge two turns without a bot-stopped-speaking event.
        const previousRows = type === "bot-text"
            ? messages.map(row => row.type === "bot-text" && !row.final ? { ...row, final: true } : row)
            : messages;
        return [...previousRows, { id, type, duplexSession, text: payload.text.trimStart(), final, timestamp: new Date().toISOString() }];
    }
    const updated = [...messages];
    const previous = messages[index];
    updated[index] = {
        ...previous,
        text: type === "bot-text" ? previous.text + payload.text : payload.text.trimStart(),
        final,
    };
    return updated;
}
