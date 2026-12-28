import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';

import { downloadFile, getSignedUrl } from '@/lib/files';

import { MediaPreviewDialog } from './MediaPreviewDialog';

vi.mock('@/lib/files', () => ({ downloadFile: vi.fn(), getSignedUrl: vi.fn() }));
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
    expect(getSignedUrl).toHaveBeenCalledWith('recording-key');
    expect(getSignedUrl).toHaveBeenCalledWith('transcript-key', true);
    fireEvent.click(screen.getByText('Download Transcript'));
    expect(downloadFile).toHaveBeenCalledWith('transcript-key');
});
