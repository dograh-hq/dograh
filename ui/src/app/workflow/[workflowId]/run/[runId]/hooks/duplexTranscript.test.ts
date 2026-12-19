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

it("closes the previous model turn when the next node reuses an ID", () => {
    let rows = updateDuplexTranscript([], "bot-text", { duplex_transcript_id: "first:1", text: "Hello" });
    rows = updateDuplexTranscript(rows, "user-transcription", { duplex_transcript_id: "first:2", text: "Wait" });
    rows = updateDuplexTranscript(rows, "bot-text", { duplex_transcript_id: "second:1", text: "Sure" });
    for (const id of ["first:1", "first:3"]) {
        expect(updateDuplexTranscript(rows, "bot-text", { duplex_transcript_id: id, text: "Late" })).toBe(rows);
    }
    expect(rows).toMatchObject([
        { text: "Hello", final: true },
        { text: "Wait", final: false },
        { text: "Sure", final: false },
    ]);
});

it("ignores old captions even when the new interaction starts with the caller", () => {
    const first = "00000000000000000001";
    const second = "00000000000000000002";
    let rows = updateDuplexTranscript([], "user-transcription", { duplex_transcript_id: `${second}:1`, text: "Wait" });
    const delayed = { duplex_transcript_id: `${first}:2`, text: "Late" };
    expect(updateDuplexTranscript(rows, "bot-text", delayed)).toBe(rows);
    rows = updateDuplexTranscript(rows, "bot-text", { duplex_transcript_id: `${second}:2`, text: "Sure" });
    expect(updateDuplexTranscript(rows, "bot-text", delayed)).toBe(rows);
    expect(updateDuplexTranscript(rows, "user-transcription", delayed)).toBe(rows);
    expect(rows[1]).toMatchObject({ text: "Sure", final: false });
});
