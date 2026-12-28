import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { toast } from 'sonner';
import { afterEach, expect, it, vi } from 'vitest';

import { downloadFile, getSignedUrl } from '@/lib/files';

import { MediaPreviewDialog } from './MediaPreviewDialog';

vi.mock('@/lib/files', () => ({ downloadFile: vi.fn(), getSignedUrl: vi.fn() }));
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
    expect(fetchText).toHaveBeenCalledWith('https://example.test/text');
    fireEvent.click(screen.getByText('Download Recording'));
    fireEvent.click(screen.getByText('Download Transcript'));
    await waitFor(() => expect(open).toHaveBeenCalledTimes(1));
    expect(open).toHaveBeenCalledWith('https://example.test/download', '_blank', 'noopener,noreferrer');
    expect(sign.mock.calls).toEqual([
        [17, 'recording', false], [17, 'transcript', true], [17, 'recording', false], [17, 'transcript', false],
    ]);
    expect(downloadFile).not.toHaveBeenCalled();
    expect(getSignedUrl).not.toHaveBeenCalled();
});

it('keeps the ordinary workspace signer when no override is provided', async () => {
    vi.mocked(getSignedUrl).mockResolvedValue(null);
    render(<Preview />);
    fireEvent.click(screen.getByText('Preview'));
    await screen.findByText(/No recording or transcript/);
    expect(getSignedUrl).toHaveBeenCalledWith('recording-key', false);
    expect(getSignedUrl).toHaveBeenCalledWith('transcript-key', true);
    fireEvent.click(screen.getByText('Download Transcript'));
    expect(downloadFile).toHaveBeenCalledWith('transcript-key');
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
    expect(downloadFile).not.toHaveBeenCalled();
    expect(getSignedUrl).not.toHaveBeenCalled();
});

it('finishes loading if a signer returns no URL or throws synchronously', async () => {
    const sign = vi.fn().mockResolvedValueOnce(null).mockImplementationOnce(() => { throw new Error('private'); });
    render(<Preview sign={sign} />);
    fireEvent.click(screen.getByText('Preview'));
    await screen.findByText(/No recording or transcript/);
    expect(screen.queryByText('Loading...')).toBeNull();
    expect(toast.error).toHaveBeenCalledWith('Could not load all requested media.');
    expect(getSignedUrl).not.toHaveBeenCalled();
});

it('keeps the recording available after a failed transcript fetch', async () => {
    const sign = vi.fn().mockResolvedValueOnce('https://example.test/audio')
        .mockResolvedValueOnce('https://example.test/text');
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('fetch failed')));
    render(<Preview sign={sign} />);
    fireEvent.click(screen.getByText('Preview'));
    await waitFor(() => expect(document.querySelector('audio')?.src).toBe('https://example.test/audio'));
    expect(screen.queryByText('Loading...')).toBeNull();
    expect(toast.error).toHaveBeenCalledWith('Could not load media preview.');
});
