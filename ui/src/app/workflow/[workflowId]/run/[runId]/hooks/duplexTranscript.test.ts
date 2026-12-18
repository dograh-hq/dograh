import { expect, it } from "vitest";

import { updateDuplexTranscript } from "./duplexTranscript";

it("keeps overlapping captions in place and preserves model punctuation", () => {
    const caller = { duplex_transcript_id: "1", text: " What" };
    const agent = { duplex_transcript_id: "2", text: " Mm" };
    let rows = updateDuplexTranscript([], "user-transcription", caller);
    rows = updateDuplexTranscript(rows, "bot-text", agent);
    rows = updateDuplexTranscript(rows, "user-transcription", { ...caller, text: " What if", final: true });
    rows = updateDuplexTranscript(rows, "bot-text", { ...agent, text: "-hmm." });
    expect(rows).toMatchObject([
        { type: "user-transcription", text: "What if", final: true },
        { type: "bot-text", text: "Mm-hmm.", final: false },
    ]);
});
