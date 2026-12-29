'use client';

import { Copy, Headphones, Loader2 } from 'lucide-react';
import posthog from 'posthog-js';
import { useCallback, useEffect, useRef, useState } from 'react';
import { toast } from 'sonner';

import { Button } from '@/components/ui/button';
import {
    Dialog,
    DialogClose,
    DialogContent,
    DialogFooter,
    DialogHeader,
    DialogTitle,
} from '@/components/ui/dialog';
import { PostHogEvent } from '@/constants/posthog-events';
import { copyTextToClipboard } from '@/lib/clipboard';
import { downloadFile, getSignedUrl } from '@/lib/files';
import { uiText } from "@/lib/uiText";

type MediaKind = 'recording' | 'transcript';
type MediaSigner = (runId: number, kind: MediaKind, inline: boolean, signal?: AbortSignal) => Promise<string | null>;

const PREVIEW_TIMEOUT_MS = 15_000;

export function MediaPreviewDialog(signMedia?: MediaSigner) {
    const [isOpen, setIsOpen] = useState(false);
    const [audioSignedUrl, setAudioSignedUrl] = useState<string | null>(null);
    const [transcriptContent, setTranscriptContent] = useState<string | null>(null);
    const [selectedRunId, setSelectedRunId] = useState<number | null>(null);
    const [recordingKey, setRecordingKey] = useState<string | null>(null);
    const [transcriptKey, setTranscriptKey] = useState<string | null>(null);
    const [mediaLoading, setMediaLoading] = useState(false);
    const pendingPreview = useRef<AbortController | null>(null);

    const cancelPreview = useCallback(() => {
        pendingPreview.current?.abort();
        pendingPreview.current = null;
    }, []);
    useEffect(() => cancelPreview, [cancelPreview]);

    const openPreview = useCallback(
        async (recordingUrl: string | null, transcriptUrl: string | null, runId: number) => {
            if (!recordingUrl && !transcriptUrl) return;
            cancelPreview();
            const controller = new AbortController();
            pendingPreview.current = controller;
            const { signal } = controller;
            const timer = setTimeout(() => controller.abort(), PREVIEW_TIMEOUT_MS);
            // Enforce the same deadline even if a custom signer ignores cancellation.
            const aborted = new Promise<never>((_, reject) => {
                signal.addEventListener('abort', () => reject(signal.reason), { once: true });
            });
            setMediaLoading(true);
            setAudioSignedUrl(null);
            setTranscriptContent(null);
            setRecordingKey(recordingUrl);
            setTranscriptKey(transcriptUrl);
            setSelectedRunId(runId);
            setIsOpen(true);

            async function loadMedia(kind: MediaKind, key: string | null) {
                if (!key) return null;
                const inline = kind === 'transcript';
                const url = await (signMedia
                    ? signMedia(runId, kind, inline, signal)
                    : getSignedUrl(key, inline, signal));
                if (!url || signal.aborted) throw new Error(uiText("Media unavailable"));
                if (kind === 'recording') return url;
                const response = await fetch(url, { signal });
                if (!response.ok) throw new Error(uiText("Transcript unavailable"));
                return response.text();
            }

            try {
                const [audio, transcript] = await Promise.allSettled([
                    Promise.race([loadMedia('recording', recordingUrl), aborted]),
                    Promise.race([loadMedia('transcript', transcriptUrl), aborted]),
                ]);
                if (pendingPreview.current !== controller) return;
                if (signal.aborted) {
                    toast.error(uiText("Media preview timed out. Please try again."));
                } else if (audio.status === 'rejected' || transcript.status === 'rejected') {
                    toast.error(uiText("Could not load all requested media."));
                }
                if (audio.status === 'fulfilled') setAudioSignedUrl(audio.value);
                if (transcript.status === 'fulfilled' && transcript.value) {
                    setTranscriptContent(transcript.value);
                    posthog.capture(PostHogEvent.TRANSCRIPT_VIEWED, {
                        source: 'media_preview_dialog',
                        transcript_length: transcript.value.length,
                    });
                }
            } finally {
                clearTimeout(timer);
                if (pendingPreview.current === controller) {
                    pendingPreview.current = null;
                    setMediaLoading(false);
                }
            }
        },
        [cancelPreview, signMedia],
    );

    const download = async (kind: MediaKind, key: string) => {
        if (!signMedia) return downloadFile(key);
        if (selectedRunId === null) return;
        try {
            const url = await signMedia(selectedRunId, kind, false);
            if (!url) throw new Error(uiText("Media unavailable"));
            window.open(url, '_blank', 'noopener,noreferrer');
        } catch {
            toast.error(uiText("Could not download this file."));
        }
    };

    const copyTranscript = async () => {
        if (mediaLoading || !transcriptContent) return;

        try {
            await copyTextToClipboard(transcriptContent);
            toast.success(uiText("Transcript copied to clipboard"));
        } catch {
            toast.error(uiText("Failed to copy transcript"));
        }
    };

    return {
        openPreview,
        dialog: (
            <Dialog open={isOpen} onOpenChange={open => {
                if (!open) cancelPreview();
                setIsOpen(open);
            }}>
                <DialogContent className="sm:max-w-2xl">
                    <DialogHeader>
                        <DialogTitle>
                            {uiText("Run Preview")}
                            {selectedRunId && ` - Run #${selectedRunId}`}
                        </DialogTitle>
                    </DialogHeader>

                    {mediaLoading && (
                        <div className="flex items-center justify-center py-8 space-x-2">
                            <Loader2 className="h-6 w-6 animate-spin" />
                            <span>{uiText("Loading...")}</span>
                        </div>
                    )}

                    {!mediaLoading && audioSignedUrl && (
                        <audio
                            src={audioSignedUrl}
                            controls
                            autoPlay
                            className="w-full mt-4"
                            onPlay={() => posthog.capture(PostHogEvent.RECORDING_PLAYED, {
                                source: 'media_preview_dialog',
                            })}
                        />
                    )}

                    {!mediaLoading && transcriptContent && (
                        <div className="mt-4 space-y-2">
                            <div className="flex items-center justify-between gap-2">
                                <span className="text-sm font-medium">{uiText("Transcript")}</span>
                                <Button variant="outline" size="sm" onClick={copyTranscript}>
                                    <Copy className="h-4 w-4" />
                                    {uiText("Copy transcript")}
                                </Button>
                            </div>
                            <pre className="w-full h-[60vh] overflow-auto border rounded-md p-4 bg-muted text-sm whitespace-pre-wrap font-mono">
                                {transcriptContent}
                            </pre>
                        </div>
                    )}

                    {!mediaLoading && !audioSignedUrl && !transcriptContent && (
                        <div className="flex items-center justify-center py-8 text-muted-foreground">
                            {uiText("No recording or transcript available.")}
                        </div>
                    )}

                    <DialogFooter className="pt-4">
                        <DialogClose asChild>
                            <Button variant="secondary">{uiText("Close")}</Button>
                        </DialogClose>
                        <div className="flex gap-2">
                            {recordingKey && (
                                <Button variant="outline" onClick={() => download('recording', recordingKey)}>
                                    {uiText("Download Recording")}
                                </Button>
                            )}
                            {transcriptKey && (
                                <Button variant="outline" onClick={() => download('transcript', transcriptKey)}>
                                    {uiText("Download Transcript")}
                                </Button>
                            )}
                        </div>
                    </DialogFooter>
                </DialogContent>
            </Dialog>
        ),
    };
}

interface MediaPreviewButtonProps {
    recordingUrl: string | null | undefined;
    transcriptUrl: string | null | undefined;
    runId: number;
    onOpenPreview: (recordingUrl: string | null, transcriptUrl: string | null, runId: number) => void;
    onSelect?: (runId: number) => void;
}

export function MediaPreviewButton({
    recordingUrl,
    transcriptUrl,
    runId,
    onOpenPreview,
    onSelect,
}: MediaPreviewButtonProps) {
    if (!recordingUrl && !transcriptUrl) return null;

    const handleOpen = () => {
        onSelect?.(runId);
        onOpenPreview(recordingUrl ?? null, transcriptUrl ?? null, runId);
    };

    return (
        <Button
            variant="outline"
            size="icon"
            onClick={handleOpen}
        >
            <Headphones className="h-4 w-4" />
        </Button>
    );
}
