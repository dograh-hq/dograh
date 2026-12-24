import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { createCaptions } from '../../../public/embed/card/captions.js';

const line = { textContent: '' };
let captions: { add: (text: string) => void; clear: () => void };

beforeEach(() => {
    vi.useFakeTimers();
    line.textContent = '';
    captions = createCaptions(line);
});
afterEach(() => vi.useRealTimers());

const say = (...texts: string[]) => {
    texts.forEach((text) => captions.add(text));
    return line.textContent;
};

it('shows each word at once and starts a new line after a sentence', () => {
    expect(say('We', 'have', 'a', 'slot', 'tomorrow', '.')).toBe('We have a slot tomorrow.');
    expect(say('Shall')).toBe('Shall');
});

it('keeps short openings, prices and joined pieces together', () => {
    expect(say('Dr.', 'Sharma')).toBe('Dr. Sharma');
    captions.clear();
    expect(say(' The', ' cost', ' is $4.50 today')).toBe('The cost is $4.50 today');
    captions.clear();
    expect(say('Mm', '-hmm.')).toBe('Mm-hmm.');
});

it('paces sentences sent together, but never holds back newer words', () => {
    expect(say('First one here. Second one here. Third.')).toBe('First one here.');
    vi.advanceTimersByTime(1500);
    expect(line.textContent).toBe('Second one here.');
    // "Third." was still waiting: it is shown with the newer words, not skipped.
    expect(say('Newer')).toBe('Second one here. Third. Newer');
    vi.advanceTimersByTime(10_000);
    expect(line.textContent).toBe('Second one here. Third. Newer');
});
