import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { toast } from 'sonner';
import { afterEach, expect, it, vi } from 'vitest';

import { MediaPreviewDialog } from './MediaPreviewDialog';

const workspaceSigner = vi.hoisted(() => vi.fn());
vi.mock('@/client/sdk.gen', () => ({ getSignedUrlApiV1S3SignedUrlGet: workspaceSigner }));
vi.mock('sonner', () => ({ toast: { error: vi.fn() } }));
vi.mock('posthog-js', () => ({ default: { capture: vi.fn() } }));

function Preview({ sign }: { sign?: Parameters<typeof MediaPreviewDialog>[0] }) {
    const preview = MediaPreviewDialog(sign);
    return (
        <>
            <button onClick={() => preview.openPreview('recording-key', 'transcript-key', 17)}>Preview</button>
            {preview.dialog}
        </>
    );
}

afterEach(() => {
    vi.useRealTimers();
    workspaceSigner.mockReset();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    vi.clearAllMocks();
});

it('uses the supplied run signer for preview and download without falling back to workspace keys', async () => {
    const sign = vi.fn().mockResolvedValueOnce('https://example.test/audio')
        .mockResolvedValueOnce('https://example.test/text').mockResolvedValueOnce(null)
        .mockResolvedValueOnce('https://example.test/download');
    const fetchText = vi.fn().mockResolvedValue(new Response('Preview text'));
    vi.stubGlobal('fetch', fetchText);
    const open = vi.spyOn(window, 'open').mockReturnValue(null);
    render(<Preview sign={sign} />);
    fireEvent.click(screen.getByText('Preview'));
    await screen.findByText('Preview text');
    const signal = sign.mock.calls[0][3];
    expect(signal).toBeInstanceOf(AbortSignal);
    expect(fetchText).toHaveBeenCalledWith('https://example.test/text', { signal });
    fireEvent.click(screen.getByText('Download Recording'));
    fireEvent.click(screen.getByText('Download Transcript'));
    await waitFor(() => expect(open).toHaveBeenCalledTimes(1));
    expect(open).toHaveBeenCalledWith('https://example.test/download', '_blank', 'noopener,noreferrer');
    expect(sign.mock.calls).toEqual([
        [17, 'recording', false, signal], [17, 'transcript', true, signal],
        [17, 'recording', false], [17, 'transcript', false],
    ]);
    expect(workspaceSigner).not.toHaveBeenCalled();
});

it('keeps the ordinary workspace signer when no override is provided', async () => {
    workspaceSigner.mockResolvedValue({ error: {} });
    render(<Preview />);
    fireEvent.click(screen.getByText('Preview'));
    await screen.findByText(/No recording or transcript/);
    expect(workspaceSigner).toHaveBeenCalledWith({
        query: { key: 'recording-key', inline: false }, signal: expect.any(AbortSignal),
    });
    expect(workspaceSigner).toHaveBeenCalledWith({
        query: { key: 'transcript-key', inline: true }, signal: expect.any(AbortSignal),
    });
    fireEvent.click(screen.getByText('Download Transcript'));
    expect(workspaceSigner).toHaveBeenLastCalledWith({ query: { key: 'transcript-key' } });
});

it('ends loading after signing fails and keeps the other media available', async () => {
    const sign = vi.fn().mockRejectedValueOnce(new Error('private'))
        .mockResolvedValueOnce('https://example.test/text').mockRejectedValueOnce(new Error('private'));
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('Available transcript')));
    const open = vi.spyOn(window, 'open').mockReturnValue(null);
    render(<Preview sign={sign} />);
    fireEvent.click(screen.getByText('Preview'));
    await screen.findByText('Available transcript');
    expect(screen.queryByText('Loading...')).toBeNull();
    expect(toast.error).toHaveBeenCalledWith('Could not load all requested media.');
    fireEvent.click(screen.getByText('Download Recording'));
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('Could not download this file.'));
    expect(open).not.toHaveBeenCalled();
    expect(workspaceSigner).not.toHaveBeenCalled();
});

it('finishes loading if a signer returns no URL or throws synchronously', async () => {
    const sign = vi.fn().mockResolvedValueOnce(null).mockImplementationOnce(() => { throw new Error('private'); });
    render(<Preview sign={sign} />);
    fireEvent.click(screen.getByText('Preview'));
    await screen.findByText(/No recording or transcript/);
    expect(screen.queryByText('Loading...')).toBeNull();
    expect(toast.error).toHaveBeenCalledWith('Could not load all requested media.');
    expect(workspaceSigner).not.toHaveBeenCalled();
});

it('keeps the recording available after a failed transcript fetch', async () => {
    const sign = vi.fn().mockResolvedValueOnce('https://example.test/audio')
        .mockResolvedValueOnce('https://example.test/text');
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('fetch failed')));
    render(<Preview sign={sign} />);
    fireEvent.click(screen.getByText('Preview'));
    await waitFor(() => expect(document.querySelector('audio')?.src).toBe('https://example.test/audio'));
    expect(screen.queryByText('Loading...')).toBeNull();
    expect(toast.error).toHaveBeenCalledWith('Could not load all requested media.');
});

it('stops waiting for a signer that ignores cancellation and preserves the completed transcript', async () => {
    vi.useFakeTimers();
    const sign = vi.fn().mockReturnValueOnce(new Promise(() => {}))
        .mockResolvedValueOnce('https://example.test/text');
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('Finished transcript')));
    render(<Preview sign={sign} />);
    fireEvent.click(screen.getByText('Preview'));
    const signal = sign.mock.calls[0][3];
    expect(screen.getByText('Loading...')).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    expect(signal.aborted).toBe(true);
    expect(screen.queryByText('Loading...')).toBeNull();
    expect(screen.getByText('Finished transcript')).toBeTruthy();
    expect(toast.error).toHaveBeenCalledWith('Media preview timed out. Please try again.');
    expect(workspaceSigner).not.toHaveBeenCalled();
});

it.each(['request', 'body'])('aborts a stalled transcript %s and keeps the recording', async stage => {
    vi.useFakeTimers();
    const stalled = new Promise(() => {});
    const fetchText = vi.fn().mockResolvedValue(stage === 'request' ? stalled : { ok: true, text: () => stalled });
    vi.stubGlobal('fetch', fetchText);
    workspaceSigner.mockResolvedValueOnce({ data: { url: 'https://example.test/audio' } })
        .mockResolvedValueOnce({ data: { url: 'https://example.test/text' } });
    render(<Preview />);
    fireEvent.click(screen.getByText('Preview'));
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    const signal = fetchText.mock.calls[0][1].signal;
    expect(signal).toBe(workspaceSigner.mock.calls[1][0].signal);
    expect(signal.aborted).toBe(true);
    expect(screen.queryByText('Loading...')).toBeNull();
    expect(document.querySelector('audio')?.src).toBe('https://example.test/audio');
    expect(toast.error).toHaveBeenCalledWith('Media preview timed out. Please try again.');
});

it('cancels a closed preview and ignores late results after reopening', async () => {
    let finish!: (url: string) => void;
    const pending = new Promise<string>(resolve => { finish = resolve; });
    const sign = vi.fn().mockReturnValueOnce(pending).mockReturnValueOnce(pending)
        .mockResolvedValueOnce('https://example.test/new-audio').mockResolvedValueOnce('https://example.test/text');
    const fetchText = vi.fn().mockResolvedValue(new Response('New transcript'));
    vi.stubGlobal('fetch', fetchText);
    render(<Preview sign={sign} />);
    fireEvent.click(screen.getByText('Preview'));
    fireEvent.click(screen.getByText('Close', { selector: 'button' }));
    expect(sign.mock.calls[0][3].aborted).toBe(true);
    fireEvent.click(screen.getByText('Preview'));
    await screen.findByText('New transcript');
    await act(async () => { finish('https://example.test/old'); });
    expect(fetchText).toHaveBeenCalledTimes(1);
    expect(document.querySelector('audio')?.src).toBe('https://example.test/new-audio');
    expect(toast.error).not.toHaveBeenCalled();
});
