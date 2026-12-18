import type { RealtimeFeedbackMessage } from "@/components/workflow/conversation";

// User events contain a running transcript. Model events are deltas with
// their own whitespace. Both can arrive while the other speaker is active.
export function updateDuplexTranscript(
    messages: RealtimeFeedbackMessage[],
    type: "user-transcription" | "bot-text",
    payload: { duplex_transcript_id: string; text: string; final?: boolean },
): RealtimeFeedbackMessage[] {
    const id = `duplex-${type}-${payload.duplex_transcript_id}`;
    const index = messages.findIndex(message => message.id === id);
    const final = payload.final ?? false;
    if (index < 0) {
        return [...messages, { id, type, text: payload.text.trimStart(), final, timestamp: new Date().toISOString() }];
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
