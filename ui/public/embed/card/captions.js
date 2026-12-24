/**
 * Shows the agent's words as they arrive. Dograh sends them in time with the voice, a word or a
 * sentence at a time, so they are never held back: only several sentences sent at once are paced.
 * Newer words join any that are still waiting, so none are skipped.
 */
export function createCaptions(line) {
  return {
    said: "", queue: [], timer: 0,
    add(text) {
      const [first, ...rest] = text.match(/.+?(?:[.!?।]+(?=\s|$)|$)\s*/gs) || [];
      if (!first?.trim()) return;
      const waiting = this.queue.join("");
      this.stop();
      this.said += waiting;
      // A new line starts after a full sentence. Short ones ("Dr.", "Yes.") keep the next words with them.
      const full = /[.!?।]["'”’)]*\s*$/.test(this.said) && this.said.trim().length > 20;
      const mark = /^[\s,.!?;:)…।’'-]/.test(first);
      if (!waiting && (full || this.said.length > 110) && !/^[,.!?;:)…।]/.test(first)) this.said = "";
      this.said += (this.said && !mark && !/\s$/.test(this.said) ? " " : "") + first;
      line.textContent = this.said.trim();
      this.queue = rest;
      this.pace();
    },
    pace() {
      if (this.queue.length) this.timer = setTimeout(() => {
        this.said = this.queue.shift();
        line.textContent = this.said.trim();
        this.pace();
      }, 300 + this.said.length * 58);
    },
    stop() { clearTimeout(this.timer); this.queue = []; },
    /** The next words start a new line. */
    clear() { this.stop(); this.said = ""; },
  };
}
