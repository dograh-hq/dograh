import { act, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';

import { DograhAccountProvider, useDograhAccount } from './DograhAccountContext';

const mocks = vi.hoisted(() => ({
    status: vi.fn(),
    auth: { user: { id: '1', organizationId: '7' } as { id: string; organizationId: string } | null, loading: false },
}));
vi.mock('@/client/sdk.gen', () => ({ getDograhAccountStatus: mocks.status }));
vi.mock('@/lib/auth', () => ({ useAuth: () => mocks.auth }));

function deferred() {
    let resolve!: (value: unknown) => void;
    const promise = new Promise(done => { resolve = done; });
    return { promise, resolve };
}

let refresh: () => Promise<void> = async () => {};

function Status({ enabled = true }: { enabled?: boolean }) {
    const dograh = useDograhAccount(enabled);
    refresh = dograh.refresh;
    return <><p>{dograh.status}</p><span>{dograh.isChecking ? 'checking' : 'settled'}</span></>;
}

beforeEach(() => {
    vi.clearAllMocks();
    mocks.auth = { user: { id: '1', organizationId: '7' }, loading: false };
    mocks.status.mockResolvedValue({ data: { status: 'missing' } });
});

it('reads the status only once a caller asks for it', async () => {
    const { rerender } = render(<DograhAccountProvider><Status enabled={false} /></DograhAccountProvider>);
    expect(screen.getByText('loading')).toBeDefined();
    expect(mocks.status).not.toHaveBeenCalled();
    rerender(<DograhAccountProvider><Status /></DograhAccountProvider>);
    expect(await screen.findByText('missing')).toBeDefined();
    expect(mocks.status).toHaveBeenCalledOnce();
});

it('shares one read between callers and reads again on refresh', async () => {
    render(<DograhAccountProvider><Status /><Status /></DograhAccountProvider>);
    await waitFor(() => expect(screen.getAllByText('missing')).toHaveLength(2));
    expect(mocks.status).toHaveBeenCalledOnce();
    mocks.status.mockResolvedValue({ data: { status: 'connected' } });
    await act(async () => { await refresh(); });
    expect(screen.getAllByText('connected')).toHaveLength(2);
});

it('reports an unreadable status as unknown', async () => {
    mocks.status.mockResolvedValue({ error: { detail: 'Server error' } });
    render(<DograhAccountProvider><Status /></DograhAccountProvider>);
    expect(await screen.findByText('unknown')).toBeDefined();
});

it('reports a failed read as unknown', async () => {
    mocks.status.mockRejectedValue(new Error('offline'));
    render(<DograhAccountProvider><Status /></DograhAccountProvider>);
    expect(await screen.findByText('unknown')).toBeDefined();
});

it('does not stay checking or make requests when signed out', async () => {
    mocks.auth.user = null;
    render(<DograhAccountProvider><Status /></DograhAccountProvider>);
    expect(screen.getByText('unknown')).toBeDefined();
    expect(screen.getByText('settled')).toBeDefined();
    await act(async () => { await refresh(); });
    expect(mocks.status).not.toHaveBeenCalled();
    expect(screen.getByText('settled')).toBeDefined();
});

it('waits for authentication and settles if no user is signed in', async () => {
    mocks.auth = { user: null, loading: true };
    const { rerender } = render(<DograhAccountProvider><Status /></DograhAccountProvider>);
    expect(screen.getByText('checking')).toBeDefined();
    await act(async () => { await refresh(); });
    expect(mocks.status).not.toHaveBeenCalled();
    mocks.auth.loading = false;
    rerender(<DograhAccountProvider><Status /></DograhAccountProvider>);
    expect(screen.getByText('settled')).toBeDefined();
    expect(screen.getByText('unknown')).toBeDefined();

    mocks.auth.user = { id: '1', organizationId: '7' };
    rerender(<DograhAccountProvider><Status /></DograhAccountProvider>);
    expect(await screen.findByText('missing')).toBeDefined();
    expect(screen.getByText('settled')).toBeDefined();
    expect(mocks.status).toHaveBeenCalledOnce();
});

it('discards an in-flight result and stops checking after sign-out', async () => {
    const pending = deferred();
    mocks.status.mockReturnValue(pending.promise);
    const { rerender } = render(<DograhAccountProvider><Status /></DograhAccountProvider>);
    expect(screen.getByText('checking')).toBeDefined();
    mocks.auth.user = null;
    rerender(<DograhAccountProvider><Status /></DograhAccountProvider>);
    expect(screen.getByText('settled')).toBeDefined();
    expect(screen.getByText('unknown')).toBeDefined();
    await act(async () => { pending.resolve({ data: { status: 'connected' } }); });
    expect(screen.getByText('unknown')).toBeDefined();
    expect(screen.getByText('settled')).toBeDefined();
});

it('keeps the last status on screen while refreshing', async () => {
    render(<DograhAccountProvider><Status /></DograhAccountProvider>);
    expect(await screen.findByText('missing')).toBeDefined();
    const next = deferred();
    mocks.status.mockReturnValue(next.promise);
    let done: Promise<void> = Promise.resolve();
    act(() => { done = refresh(); });
    expect(screen.getByText('missing')).toBeDefined();
    expect(screen.getByText('checking')).toBeDefined();
    await act(async () => { next.resolve({ data: { status: 'connected' } }); await done; });
    expect(screen.getByText('connected')).toBeDefined();
    expect(screen.getByText('settled')).toBeDefined();
});

it('reads again for a caller that mounts later, hiding a stale blocking status', async () => {
    const { rerender } = render(<DograhAccountProvider><Status /></DograhAccountProvider>);
    expect(await screen.findByText('missing')).toBeDefined();
    const next = deferred();
    mocks.status.mockReturnValue(next.promise);
    rerender(<DograhAccountProvider><Status /><Status /></DograhAccountProvider>);
    expect(screen.getAllByText('loading')).toHaveLength(2);
    await act(async () => { next.resolve({ data: { status: 'connected' } }); });
    expect(screen.getAllByText('connected')).toHaveLength(2);
    expect(mocks.status).toHaveBeenCalledTimes(2);
});

it('keeps a connected status visible while a new caller reads it again', async () => {
    mocks.status.mockResolvedValue({ data: { status: 'connected' } });
    const { rerender } = render(<DograhAccountProvider><Status /></DograhAccountProvider>);
    expect(await screen.findByText('connected')).toBeDefined();
    mocks.status.mockReturnValue(new Promise(() => {}));
    rerender(<DograhAccountProvider><Status /><Status /></DograhAccountProvider>);
    expect(screen.getAllByText('connected')).toHaveLength(2);
    expect(screen.getAllByText('checking')).toHaveLength(2);
});

it('marks a new caller as checking from its first render with a cached connection', async () => {
    mocks.status.mockResolvedValue({ data: { status: 'connected' } });
    const { rerender } = render(<DograhAccountProvider><Status /></DograhAccountProvider>);
    await screen.findByText('settled');
    const next = deferred();
    mocks.status.mockReturnValue(next.promise);
    const renders: boolean[] = [];
    function NewCaller() {
        const dograh = useDograhAccount();
        renders.push(dograh.isChecking);
        return <p>{dograh.isChecking ? 'verifying' : dograh.status}</p>;
    }
    rerender(<DograhAccountProvider><Status /><NewCaller /></DograhAccountProvider>);
    expect(renders.length).toBeGreaterThan(0);
    expect(renders.every(Boolean)).toBe(true);
    expect(screen.getByText('verifying')).toBeDefined();
    await act(async () => { next.resolve({ data: { status: 'invalid' } }); });
    expect(screen.getAllByText('invalid')).toHaveLength(2);
    expect(screen.queryByText('verifying')).toBeNull();
});

it('keeps checking until the latest refresh finishes', async () => {
    mocks.status.mockResolvedValue({ data: { status: 'connected' } });
    render(<DograhAccountProvider><Status /></DograhAccountProvider>);
    await screen.findByText('settled');
    const first = deferred();
    const second = deferred();
    mocks.status.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);
    act(() => { void refresh(); });
    act(() => { void refresh(); });
    await act(async () => { first.resolve({ data: { status: 'connected' } }); });
    expect(screen.getByText('checking')).toBeDefined();
    await act(async () => { second.resolve({ data: { status: 'invalid' } }); });
    expect(screen.getByText('settled')).toBeDefined();
    expect(screen.getByText('invalid')).toBeDefined();
});

it('ignores a read for an organization that is no longer selected', async () => {
    const first = deferred();
    mocks.status.mockReturnValueOnce(first.promise).mockResolvedValueOnce({ data: { status: 'connected' } });
    const { rerender } = render(<DograhAccountProvider><Status /></DograhAccountProvider>);
    mocks.auth = { user: { id: '1', organizationId: '8' }, loading: false };
    rerender(<DograhAccountProvider><Status /></DograhAccountProvider>);
    expect(await screen.findByText('connected')).toBeDefined();
    await act(async () => { first.resolve({ data: { status: 'missing' } }); });
    expect(screen.getByText('connected')).toBeDefined();
});
