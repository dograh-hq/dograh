import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { createSessions } from '../../../public/embed/card/call.js';

beforeEach(() => {
    vi.useFakeTimers();
});
afterEach(() => vi.useRealTimers());

it('spends one talk however often a visitor cancels before the call starts', async () => {
    const open = vi.fn(async () => ({}));
    const sessions = createSessions(open);
    const first = await sessions.get();
    expect(await sessions.get()).toBe(first);
    expect(open).toHaveBeenCalledOnce();

    sessions.drop(); // the agent started, so the next call is a new talk
    await sessions.get();
    expect(open).toHaveBeenCalledTimes(2);
});

it('replaces a session that is about to expire', async () => {
    const open = vi.fn(async () => ({}));
    const sessions = createSessions(open);
    await sessions.get();
    vi.advanceTimersByTime(51 * 60 * 1000);
    await sessions.get();
    expect(open).toHaveBeenCalledTimes(2);
});

it('asks again after a session could not be opened', async () => {
    const open = vi.fn().mockRejectedValueOnce(new Error('offline')).mockResolvedValue({});
    const sessions = createSessions(open);
    await expect(sessions.get()).rejects.toThrow('offline');
    await expect(sessions.get()).resolves.toEqual({});
});
