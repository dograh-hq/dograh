"use client";

import { format } from "date-fns";
import { BookA, Brain, CalendarIcon, Clipboard, Download, ExternalLink, FileDown, Fingerprint, Loader2, Pause, PhoneOff, Play, Plus, Rocket, Settings, Trash2Icon, Upload, Variable, X } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";

import {
    downloadWorkflowReportApiV1WorkflowWorkflowIdReportGet,
    getAmbientNoiseUploadUrlApiV1WorkflowAmbientNoiseUploadUrlPost,
} from "@/client/sdk.gen";
import { LLMConfigSelector } from "@/components/LLMConfigSelector";
import { WorkflowModelConfiguration } from "@/components/model-connections/WorkflowModelConfiguration";
import { Button } from "@/components/ui/button";
import { Calendar } from "@/components/ui/calendar";
import { Card, CardContent, CardDescription, CardFooter, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Separator } from "@/components/ui/separator";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { SETTINGS_DOCUMENTATION_URLS } from "@/constants/documentation";
import { useOrgConfig } from "@/context/OrgConfigContext";
import { useUnsavedChanges, useUnsavedChangesContext } from "@/context/UnsavedChangesContext";
import { useAudioPlayback } from "@/hooks/useAudioPlayback";
import { copyTextToClipboard } from "@/lib/clipboard";
import { MAX_UPLOAD_BYTES, uploadLimitLabel, uploadToStorage } from "@/lib/directUpload";
import logger from "@/lib/logger";
import { uiText } from "@/lib/uiText";
import {
    type AmbientNoiseConfiguration,
    type CallDispositionOption,
    DEFAULT_TURN_START_MIN_WORDS,
    DEFAULT_VOICEMAIL_DETECTION_CONFIGURATION,
    type ExternalPBXFieldMapping,
    resolveWorkflowConfigurations,
    TURN_START_STRATEGY_OPTIONS,
    type TurnStartStrategy,
    type TurnStopStrategy,
    type VoicemailDetectionConfiguration,
    type WorkflowConfigurations,
} from "@/types/workflow-configurations";

import { AnswerSupervisorFields, isVoicemailMessageMissing, readAnswerSupervisorSettings } from "../components/AnswerSupervisorFields";
import { EmbedDialog } from "../components/EmbedDialog";
import type { useWorkflowState } from "../hooks/useWorkflowState";
import {
    CallDispositionEditor,
    type CallDispositionRow,
    createCallDispositionRows,
    normalizeCallDispositions,
    validateCallDispositionRows,
} from "./components/CallDispositionEditor";
import { PromptCachingSection } from "./components/PromptCachingSection";

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

const PUBLISH_WORKFLOW_REMINDER = uiText("Publish the agent to apply the changes.");

// Sidebar navigation items
const NAV_ITEMS = [
    { id: "general", label: uiText("General"), icon: Settings },
    { id: "models", label: uiText("Model Configuration"), icon: Brain },
    { id: "variables", label: uiText("Template Variables"), icon: Variable },
    { id: "dictionary", label: uiText("Dictionary"), icon: BookA },
    { id: "prompt-caching", label: uiText("Prompt Caching"), icon: Brain },
    { id: "voicemail", label: uiText("Voicemail & Screening"), icon: PhoneOff },
    { id: "deployment", label: uiText("Add to Website"), icon: Rocket },
    { id: "report", label: uiText("Report"), icon: FileDown },
    { id: "identity", label: uiText("Agent UUID"), icon: Fingerprint },
];

// ---------------------------------------------------------------------------
// Section: Report
// ---------------------------------------------------------------------------

function ReportSection({ workflowId }: { workflowId: number }) {
    const [startDate, setStartDate] = useState<Date | undefined>(undefined);
    const [startTime, setStartTime] = useState("00:00");
    const [endDate, setEndDate] = useState<Date | undefined>(undefined);
    const [endTime, setEndTime] = useState("23:59");
    const [isPopoverOpen, setIsPopoverOpen] = useState(false);
    const [isDownloading, setIsDownloading] = useState(false);

    const buildDateTime = (date: Date | undefined, time: string): string | undefined => {
        if (!date) return undefined;
        const [hours, minutes] = time.split(":").map(Number);
        const combined = new Date(date);
        combined.setHours(hours, minutes, 0, 0);
        return combined.toISOString();
    };

    const handleDownload = async () => {
        setIsDownloading(true);
        setIsPopoverOpen(false);
        try {
            const response = await downloadWorkflowReportApiV1WorkflowWorkflowIdReportGet({
                path: { workflow_id: workflowId },
                query: {
                    start_date: buildDateTime(startDate, startTime),
                    end_date: buildDateTime(endDate, endTime),
                },
                parseAs: "blob",
            });

            if (response.data) {
                const blob = response.data as Blob;
                const url = window.URL.createObjectURL(blob);
                const a = document.createElement("a");
                a.href = url;
                a.download = `workflow_${workflowId}_report.csv`;
                document.body.appendChild(a);
                a.click();
                a.remove();
                window.URL.revokeObjectURL(url);
            } else {
                toast.error(uiText("Failed to download report"));
            }
        } catch (err) {
            logger.error(`Failed to download workflow report: ${err}`);
            toast.error(uiText("Failed to download report"));
        } finally {
            setIsDownloading(false);
        }
    };

    const handleClear = () => {
        setStartDate(undefined);
        setStartTime("00:00");
        setEndDate(undefined);
        setEndTime("23:59");
    };

    return (
        <Card id="report">
            <CardHeader>
                <CardTitle className="flex items-center gap-2 text-base">
                    <FileDown className="h-4 w-4" />
                    {uiText("Report")}
                </CardTitle>
                <CardDescription>
                    {uiText("Download a CSV report of completed runs for this agent, optionally filtered by date range.")}
                </CardDescription>
            </CardHeader>
            <CardFooter className="border-t pt-6">
                <Popover open={isPopoverOpen} onOpenChange={setIsPopoverOpen}>
                    <PopoverTrigger asChild>
                        <Button variant="outline" disabled={isDownloading}>
                            <Download className="h-4 w-4 mr-2" />
                            {uiText("Download Report")}
                        </Button>
                    </PopoverTrigger>
                    <PopoverContent className="w-auto p-4" align="start">
                        <div className="space-y-4">
                            <div className="text-sm font-medium">{uiText("Filter by date range")}</div>
                            <div className="grid gap-3">
                                <div className="space-y-1.5">
                                    <Label className="text-xs">{uiText("From")}</Label>
                                    <div className="flex gap-2">
                                        <Popover>
                                            <PopoverTrigger asChild>
                                                <Button variant="outline" size="sm" className="w-[140px] justify-start text-left font-normal">
                                                    <CalendarIcon className="mr-2 h-3.5 w-3.5" />
                                                    {startDate ? format(startDate, uiText("MMM dd, yyyy")) : uiText("Start date")}
                                                </Button>
                                            </PopoverTrigger>
                                            <PopoverContent className="w-auto p-0" align="start">
                                                <Calendar
                                                    mode="single"
                                                    selected={startDate}
                                                    onSelect={setStartDate}
                                                    disabled={(date) => (endDate ? date > endDate : false)}
                                                />
                                            </PopoverContent>
                                        </Popover>
                                        <Input
                                            type="time"
                                            value={startTime}
                                            onChange={(e) => setStartTime(e.target.value)}
                                            className="w-[100px] h-8 text-xs"
                                        />
                                    </div>
                                </div>
                                <div className="space-y-1.5">
                                    <Label className="text-xs">{uiText("To")}</Label>
                                    <div className="flex gap-2">
                                        <Popover>
                                            <PopoverTrigger asChild>
                                                <Button variant="outline" size="sm" className="w-[140px] justify-start text-left font-normal">
                                                    <CalendarIcon className="mr-2 h-3.5 w-3.5" />
                                                    {endDate ? format(endDate, uiText("MMM dd, yyyy")) : uiText("End date")}
                                                </Button>
                                            </PopoverTrigger>
                                            <PopoverContent className="w-auto p-0" align="start">
                                                <Calendar
                                                    mode="single"
                                                    selected={endDate}
                                                    onSelect={setEndDate}
                                                    disabled={(date) => (startDate ? date < startDate : false)}
                                                />
                                            </PopoverContent>
                                        </Popover>
                                        <Input
                                            type="time"
                                            value={endTime}
                                            onChange={(e) => setEndTime(e.target.value)}
                                            className="w-[100px] h-8 text-xs"
                                        />
                                    </div>
                                </div>
                            </div>
                            <Separator />
                            <div className="flex justify-between">
                                <Button variant="ghost" size="sm" onClick={handleClear}>
                                    {uiText("Clear")}
                                </Button>
                                <Button size="sm" onClick={handleDownload} disabled={isDownloading}>
                                    <Download className="h-3.5 w-3.5 mr-1.5" />
                                    {startDate || endDate ? uiText("Download Filtered") : uiText("Download All")}
                                </Button>
                            </div>
                        </div>
                    </PopoverContent>
                </Popover>
            </CardFooter>
        </Card>
    );
}

// ---------------------------------------------------------------------------
// Section: General
// ---------------------------------------------------------------------------

function GeneralSection({
    workflowConfigurations,
    defaultCallDispositions,
    workflowName,
    workflowId,
    onSave,
}: {
    workflowConfigurations: WorkflowConfigurations;
    defaultCallDispositions: CallDispositionOption[];
    workflowName: string;
    workflowId: number;
    onSave: (configurations: WorkflowConfigurations, workflowName: string) => Promise<void>;
}) {
    const { externalPbxIntegrationsEnabled } = useOrgConfig();
    const [name, setName] = useState(workflowName);
    const [ambientNoiseConfig, setAmbientNoiseConfig] = useState<AmbientNoiseConfiguration>(
        workflowConfigurations.ambient_noise_configuration,
    );
    const [maxCallDuration, setMaxCallDuration] = useState(workflowConfigurations.max_call_duration);
    const [maxUserIdleTimeout, setMaxUserIdleTimeout] = useState(workflowConfigurations.max_user_idle_timeout);
    const [smartTurnStopSecs, setSmartTurnStopSecs] = useState(workflowConfigurations.smart_turn_stop_secs);
    const [turnStartStrategy, setTurnStartStrategy] = useState<TurnStartStrategy>(
        workflowConfigurations.turn_start_strategy,
    );
    const [turnStartMinWords, setTurnStartMinWords] = useState(
        workflowConfigurations.turn_start_min_words,
    );
    const [turnStopStrategy, setTurnStopStrategy] = useState<TurnStopStrategy>(
        workflowConfigurations.turn_stop_strategy,
    );
    const [contextCompactionEnabled, setContextCompactionEnabled] = useState(
        workflowConfigurations.context_compaction_enabled,
    );
    const [ttsCacheEnabled, setTtsCacheEnabled] = useState(
        workflowConfigurations.tts_cache_enabled,
    );
    const [callDispositionRows, setCallDispositionRows] = useState<CallDispositionRow[]>(
        () => createCallDispositionRows(workflowConfigurations.call_dispositions),
    );
    const [includeTranscriptEndTimestamps, setIncludeTranscriptEndTimestamps] = useState(
        workflowConfigurations.transcript_configuration?.include_end_timestamps ?? false,
    );
    const [externalPbxFieldMappings, setExternalPbxFieldMappings] = useState<ExternalPBXFieldMapping[]>(
        workflowConfigurations.external_pbx_field_mappings,
    );
    const [externalPbxLeadHeaders, setExternalPbxLeadHeaders] = useState<string[]>(
        workflowConfigurations.external_pbx_lead_headers,
    );
    const [isSaving, setIsSaving] = useState(false);
    const [isUploadingAudio, setIsUploadingAudio] = useState(false);
    const [audioUploadError, setAudioUploadError] = useState<string | null>(null);
    const ambientFileInputRef = useRef<HTMLInputElement>(null);
    const { playingId, toggle: togglePlayback } = useAudioPlayback();
    const selectedTurnStartStrategy = TURN_START_STRATEGY_OPTIONS.find(
        (option) => option.value === turnStartStrategy,
    );
    const externalPbxFieldMappingsValid = externalPbxFieldMappings.every(
        (mapping) =>
            Boolean(mapping.context_path.trim()) &&
            /^[A-Za-z][A-Za-z0-9_]{0,63}$/.test(mapping.destination_field.trim()),
    );
    const externalPbxLeadHeadersValid = externalPbxLeadHeaders.every((field) =>
        /^[A-Za-z][A-Za-z0-9_]{0,63}$/.test(field.trim()),
    );
    const externalPbxSettingsValid =
        externalPbxFieldMappingsValid && externalPbxLeadHeadersValid;
    const normalizedCallDispositions = useMemo(
        () => normalizeCallDispositions(callDispositionRows),
        [callDispositionRows],
    );
    const callDispositionsValid = useMemo(
        () => validateCallDispositionRows(callDispositionRows).isValid,
        [callDispositionRows],
    );

    const isDirty = useMemo(() => {
        const initAmbient = workflowConfigurations.ambient_noise_configuration;
        return (
            name !== workflowName ||
            JSON.stringify(ambientNoiseConfig) !== JSON.stringify(initAmbient) ||
            maxCallDuration !== workflowConfigurations.max_call_duration ||
            maxUserIdleTimeout !== workflowConfigurations.max_user_idle_timeout ||
            smartTurnStopSecs !== workflowConfigurations.smart_turn_stop_secs ||
            turnStartStrategy !== workflowConfigurations.turn_start_strategy ||
            turnStartMinWords !== workflowConfigurations.turn_start_min_words ||
            turnStopStrategy !== workflowConfigurations.turn_stop_strategy ||
            contextCompactionEnabled !== workflowConfigurations.context_compaction_enabled ||
            ttsCacheEnabled !== workflowConfigurations.tts_cache_enabled ||
            JSON.stringify(normalizedCallDispositions) !==
                JSON.stringify(workflowConfigurations.call_dispositions) ||
            includeTranscriptEndTimestamps !==
            (workflowConfigurations.transcript_configuration?.include_end_timestamps ?? false) ||
            JSON.stringify(externalPbxFieldMappings) !==
            JSON.stringify(workflowConfigurations.external_pbx_field_mappings) ||
            JSON.stringify(externalPbxLeadHeaders) !==
            JSON.stringify(workflowConfigurations.external_pbx_lead_headers)
        );
    }, [name, workflowName, ambientNoiseConfig, maxCallDuration, maxUserIdleTimeout, smartTurnStopSecs, turnStartStrategy, turnStartMinWords, turnStopStrategy, contextCompactionEnabled, ttsCacheEnabled, normalizedCallDispositions, includeTranscriptEndTimestamps, externalPbxFieldMappings, externalPbxLeadHeaders, workflowConfigurations]);

    useUnsavedChanges("general", isDirty);

    const handleAmbientFileUpload = async (file: File) => {
        if (file.size > MAX_UPLOAD_BYTES.ambientNoise) {
            setAudioUploadError(`File too large (${(file.size / (1024 * 1024)).toFixed(1)} MiB). Maximum is ${uploadLimitLabel('ambientNoise')}.`);
            return;
        }

        setIsUploadingAudio(true);
        setAudioUploadError(null);

        try {
            // 1. Get signed upload form
            const res = await getAmbientNoiseUploadUrlApiV1WorkflowAmbientNoiseUploadUrlPost({
                body: {
                    workflow_id: Number(workflowId),
                    filename: file.name,
                    mime_type: file.type || "audio/wav",
                    file_size: file.size,
                },
            });

            if (res.error || !res.data?.upload_url) {
                throw new Error(uiText("Failed to get upload URL"));
            }

            const data = res.data;

            // 2. Upload file to storage
            await uploadToStorage(data, file);

            // 3. Update config with storage reference
            setAmbientNoiseConfig((prev) => ({
                ...prev,
                storage_key: data.storage_key,
                storage_backend: data.storage_backend,
                original_filename: file.name,
            }));
        } catch (err) {
            setAudioUploadError(err instanceof Error ? err.message : uiText("Upload failed"));
        } finally {
            setIsUploadingAudio(false);
            if (ambientFileInputRef.current) ambientFileInputRef.current.value = "";
        }
    };

    const handleRemoveCustomAudio = () => {
        setAmbientNoiseConfig((prev) => ({
            enabled: prev.enabled,
            volume: prev.volume,
        }));
    };

    const handleSave = async () => {
        setIsSaving(true);
        const callDispositionRowsAtSave = callDispositionRows;
        try {
            await onSave(
                {
                    ...workflowConfigurations,
                    ambient_noise_configuration: ambientNoiseConfig,
                    max_call_duration: maxCallDuration,
                    max_user_idle_timeout: maxUserIdleTimeout,
                    smart_turn_stop_secs: smartTurnStopSecs,
                    turn_start_strategy: turnStartStrategy,
                    turn_start_min_words: turnStartMinWords,
                    turn_stop_strategy: turnStopStrategy,
                    context_compaction_enabled: contextCompactionEnabled,
                    tts_cache_enabled: ttsCacheEnabled,
                    call_dispositions: normalizedCallDispositions,
                    transcript_configuration: {
                        ...(workflowConfigurations.transcript_configuration ?? {}),
                        include_end_timestamps: includeTranscriptEndTimestamps,
                    },
                    external_pbx_field_mappings: externalPbxFieldMappings,
                    external_pbx_lead_headers: externalPbxLeadHeaders.map((field) => field.trim()),
                },
                name,
            );
            setCallDispositionRows((current) => (
                current === callDispositionRowsAtSave
                    ? current.map((row, index) => ({
                        ...row,
                        ...normalizedCallDispositions[index],
                    }))
                    : current
            ));
            toast.success(`General settings saved. ${PUBLISH_WORKFLOW_REMINDER}`);
        } catch (error) {
            console.error("Failed to save general settings:", error);
        } finally {
            setIsSaving(false);
        }
    };

    return (
        <Card id="general">
            <CardHeader>
                <CardTitle className="flex items-center gap-2 text-base">
                    <Settings className="h-4 w-4" />
                    {uiText("General")}
                </CardTitle>
                <CardDescription>{uiText("Agent name, call behavior, and turn detection.")}{" "}
                    <a href={SETTINGS_DOCUMENTATION_URLS.general} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-0.5 underline">{uiText("Learn more")} <ExternalLink className="h-3 w-3" /></a>
                </CardDescription>
            </CardHeader>
            <CardContent className="space-y-6">
                {/* Agent Name */}
                <div className="space-y-2">
                    <Label htmlFor="workflow_name" className="text-sm font-medium">{uiText("Agent Name")}</Label>
                    <Input
                        id="workflow_name"
                        value={name}
                        onChange={(e) => setName(e.target.value)}
                        placeholder={uiText("Enter Agent name")}
                    />
                </div>

                <Separator />

                {/* Ambient Noise */}
                <div className="space-y-4">
                    <div>
                        <h3 className="text-sm font-medium">{uiText("Ambient Noise")}</h3>
                        <p className="text-xs text-muted-foreground mt-0.5">
                            {uiText("Add background ambient noise to make the conversation sound more natural.")}
                        </p>
                    </div>
                    <div className="flex items-center justify-between">
                        <Label htmlFor="ambient-noise-enabled" className="text-sm">{uiText("Use Ambient Noise")}</Label>
                        <Switch
                            id="ambient-noise-enabled"
                            checked={ambientNoiseConfig.enabled}
                            onCheckedChange={(checked) =>
                                setAmbientNoiseConfig((prev) => ({ ...prev, enabled: checked }))
                            }
                        />
                    </div>
                    {ambientNoiseConfig.enabled && (
                        <div className="space-y-4">
                            <div className="space-y-2">
                                <Label htmlFor="ambient-volume" className="text-xs">{uiText("Volume")}</Label>
                                <Input
                                    id="ambient-volume"
                                    type="number"
                                    step="0.1"
                                    min="0"
                                    max="1"
                                    value={ambientNoiseConfig.volume}
                                    onChange={(e) => {
                                        const value = parseFloat(e.target.value);
                                        if (!isNaN(value)) setAmbientNoiseConfig((prev) => ({ ...prev, volume: value }));
                                    }}
                                />
                            </div>

                            {/* Custom Audio File */}
                            <div className="space-y-2">
                                <Label className="text-xs">{uiText("Custom Audio File")}</Label>
                                <p className="text-xs text-muted-foreground">
                                    {uiText("Upload your own audio file or use the default office ambience.")}
                                </p>

                                {ambientNoiseConfig.storage_key ? (
                                    <div className="flex items-center gap-2 rounded-md border p-2 bg-muted/10">
                                        <code className="text-xs bg-muted px-1.5 py-0.5 rounded font-mono truncate flex-1">
                                            {ambientNoiseConfig.original_filename || uiText("Custom audio")}
                                        </code>
                                        <Button
                                            type="button"
                                            size="sm"
                                            variant="ghost"
                                            className="h-6 w-6 p-0 shrink-0"
                                            onClick={async () => {
                                                try {
                                                    await togglePlayback(
                                                        "ambient-noise",
                                                        ambientNoiseConfig.storage_key!,
                                                        ambientNoiseConfig.storage_backend,
                                                    );
                                                } catch {
                                                    setAudioUploadError(uiText("Failed to play audio"));
                                                }
                                            }}
                                        >
                                            {playingId === "ambient-noise" ? (
                                                <Pause className="w-3.5 h-3.5" />
                                            ) : (
                                                <Play className="w-3.5 h-3.5" />
                                            )}
                                        </Button>
                                        <Button
                                            type="button"
                                            size="sm"
                                            variant="ghost"
                                            className="h-6 w-6 p-0 shrink-0"
                                            onClick={handleRemoveCustomAudio}
                                        >
                                            <X className="w-3.5 h-3.5" />
                                        </Button>
                                    </div>
                                ) : (
                                    <div>
                                        <input
                                            ref={ambientFileInputRef}
                                            type="file"
                                            accept="audio/*"
                                            onChange={(e) => {
                                                const file = e.target.files?.[0];
                                                if (file) handleAmbientFileUpload(file);
                                            }}
                                            className="hidden"
                                        />
                                        <Button
                                            type="button"
                                            variant="outline"
                                            size="sm"
                                            className="text-sm font-normal"
                                            onClick={() => ambientFileInputRef.current?.click()}
                                            disabled={isUploadingAudio}
                                        >
                                            {isUploadingAudio ? (
                                                <Loader2 className="w-4 h-4 mr-2 animate-spin" />
                                            ) : (
                                                <Upload className="w-4 h-4 mr-2" />
                                            )}
                                            {isUploadingAudio ? uiText("Uploading...") : `Upload audio file (max ${uploadLimitLabel('ambientNoise')})`}
                                        </Button>
                                    </div>
                                )}

                                {audioUploadError && (
                                    <p className="text-xs text-destructive">{audioUploadError}</p>
                                )}

                                {!ambientNoiseConfig.storage_key && (
                                    <p className="text-xs text-muted-foreground italic">
                                        {uiText("Using default office ambience")}
                                    </p>
                                )}
                            </div>
                        </div>
                    )}
                </div>

                <Separator />

                {/* Turn Detection */}
                <div className="space-y-4">
                    <div>
                        <h3 className="text-sm font-medium">{uiText("Turn Detection")}</h3>
                        <p className="text-xs text-muted-foreground mt-0.5">
                            {uiText("Configure how the agent detects when the user has finished speaking.")}
                        </p>
                    </div>
                    <div className="space-y-2">
                        <Label htmlFor="turn_stop_strategy" className="text-xs">{uiText("Detection Strategy")}</Label>
                        <Select
                            value={turnStopStrategy}
                            onValueChange={(value: TurnStopStrategy) => setTurnStopStrategy(value)}
                        >
                            <SelectTrigger id="turn_stop_strategy">
                                <SelectValue placeholder={uiText("Select strategy")} />
                            </SelectTrigger>
                            <SelectContent>
                                <SelectItem value="transcription">{uiText("Transcription-based")}</SelectItem>
                                <SelectItem value="turn_analyzer">{uiText("Smart Turn Analyzer")}</SelectItem>
                            </SelectContent>
                        </Select>
                        <p className="text-xs text-muted-foreground">
                            {turnStopStrategy === "transcription"
                                ? uiText("Best for short responses (1-2 word statements). Ends turn when transcription indicates completion.")
                                : uiText("Best for longer responses with natural pauses. Uses ML model to detect end of turn.")}
                        </p>
                    </div>
                    {turnStopStrategy === "turn_analyzer" && (
                        <div className="space-y-2">
                            <Label htmlFor="smart_turn_stop_secs" className="text-xs">
                                {uiText("Incomplete Turn Timeout (seconds)")}
                            </Label>
                            <Input
                                id="smart_turn_stop_secs"
                                type="number"
                                step="0.5"
                                min="0.5"
                                max="10"
                                value={smartTurnStopSecs}
                                onChange={(e) => {
                                    const value = parseFloat(e.target.value);
                                    if (!isNaN(value) && value >= 0.5) setSmartTurnStopSecs(value);
                                }}
                            />
                            <p className="text-xs text-muted-foreground">
                                {uiText("Max silence duration before ending an incomplete turn. Default: 2 seconds")}
                            </p>
                        </div>
                    )}
                </div>

                <Separator />

                {/* Interruption */}
                <div className="space-y-4">
                    <div>
                        <h3 className="text-sm font-medium">{uiText("Interruption")}</h3>
                        <p className="text-xs text-muted-foreground mt-0.5">
                            {uiText("Configure when user speech should interrupt the agent while it is speaking.")}
                        </p>
                    </div>
                    <div className="space-y-2">
                        <Label htmlFor="turn_start_strategy" className="text-xs">{uiText("Interruption Strategy")}</Label>
                        <Select
                            value={turnStartStrategy}
                            onValueChange={(value: TurnStartStrategy) => setTurnStartStrategy(value)}
                        >
                            <SelectTrigger id="turn_start_strategy">
                                <SelectValue placeholder={uiText("Select strategy")} />
                            </SelectTrigger>
                            <SelectContent>
                                {TURN_START_STRATEGY_OPTIONS.map((option) => (
                                    <SelectItem key={option.value} value={option.value}>
                                        {option.label}
                                    </SelectItem>
                                ))}
                            </SelectContent>
                        </Select>
                        <p className="text-xs text-muted-foreground">
                            {selectedTurnStartStrategy?.description}
                        </p>
                    </div>
                    {turnStartStrategy === "min_words" && (
                        <div className="space-y-2">
                            <Label htmlFor="turn_start_min_words" className="text-xs">
                                {uiText("Minimum Words Before Interruption")}
                            </Label>
                            <Input
                                id="turn_start_min_words"
                                type="number"
                                step="1"
                                min="1"
                                max="10"
                                value={turnStartMinWords}
                                onChange={(e) => {
                                    const value = parseInt(e.target.value);
                                    if (!isNaN(value) && value >= 1) setTurnStartMinWords(value);
                                }}
                            />
                            <p className="text-xs text-muted-foreground">
                                {uiText("Number of transcribed words needed to interrupt while the bot is speaking. Default:")} {DEFAULT_TURN_START_MIN_WORDS}
                            </p>
                        </div>
                    )}
                </div>

                <Separator />

                {/* Transcript */}
                <div className="space-y-4">
                    <div>
                        <h3 className="text-sm font-medium">{uiText("Transcript")}</h3>
                        <p className="text-xs text-muted-foreground mt-0.5">
                            {uiText("Include start and stop timestamps for each speaker in the uploaded transcript.")}
                        </p>
                    </div>
                    <div className="flex items-center justify-between">
                        <Label htmlFor="transcript-end-timestamps-enabled" className="text-sm">
                            {uiText("Enhanced Timestamped Transcript")}
                        </Label>
                        <Switch
                            id="transcript-end-timestamps-enabled"
                            checked={includeTranscriptEndTimestamps}
                            onCheckedChange={setIncludeTranscriptEndTimestamps}
                        />
                    </div>
                    <div className="rounded-md border bg-muted/20 p-3">
                        <pre className="whitespace-pre-wrap text-xs leading-relaxed text-muted-foreground">
                            {`[2026-07-06T10:00:00.000Z -> 2026-07-06T10:00:04.800Z] assistant: Can you confirm your date of birth?
[2026-07-06T10:00:06.200Z -> 2026-07-06T10:00:08.700Z] user: January fifth, nineteen ninety.`}
                        </pre>
                    </div>
                </div>

                <Separator />

                {/* Context Compaction */}
                <div className="space-y-4">
                    <div>
                        <h3 className="text-sm font-medium">{uiText("Context Compaction")}</h3>
                        <p className="text-xs text-muted-foreground mt-0.5">
                            {uiText("Automatically summarize conversation context when transitioning between nodes. Not applicable in Realtime mode - the speech-to-speech service manages its own conversation state and this setting is ignored.")}
                        </p>
                    </div>
                    <div className="flex items-center justify-between">
                        <Label htmlFor="context-compaction-enabled" className="text-sm">
                            {uiText("Enable Context Compaction")}
                        </Label>
                        <Switch
                            id="context-compaction-enabled"
                            checked={contextCompactionEnabled}
                            onCheckedChange={setContextCompactionEnabled}
                        />
                    </div>
                </div>

                <Separator />

                <div className="space-y-4">
                    <div>
                        <h3 className="text-sm font-medium">{uiText("Speech Caching")}</h3>
                        <p className="text-xs text-muted-foreground mt-0.5">
                            {uiText("Reuse generated audio for repeated phrases to reduce response time and speech generation costs. Cached audio expires after 24 hours. Currently available with MiniMax TTS.")}
                        </p>
                    </div>
                    <div className="flex items-center justify-between">
                        <Label htmlFor="tts-cache-enabled" className="text-sm">
                            {uiText("Enable Speech Caching")}
                        </Label>
                        <Switch
                            id="tts-cache-enabled"
                            checked={ttsCacheEnabled}
                            onCheckedChange={setTtsCacheEnabled}
                        />
                    </div>
                </div>

                <Separator />

                <CallDispositionEditor
                    rows={callDispositionRows}
                    onChange={setCallDispositionRows}
                    defaultDispositions={defaultCallDispositions}
                />

                <Separator />

                {/* Call Management */}
                <div className="space-y-4">
                    <div>
                        <h3 className="text-sm font-medium">{uiText("Call Management")}</h3>
                        <p className="text-xs text-muted-foreground mt-0.5">
                            {uiText("Configure call duration limits and idle timeout settings.")}
                        </p>
                    </div>
                    <div className="grid grid-cols-2 gap-4">
                        <div className="space-y-2">
                            <Label htmlFor="max_call_duration" className="text-xs">{uiText("Max Call Duration (seconds)")}</Label>
                            <Input
                                id="max_call_duration"
                                type="number"
                                min="1"
                                value={maxCallDuration}
                                onChange={(e) => {
                                    const value = parseInt(e.target.value);
                                    if (!isNaN(value) && value > 0) setMaxCallDuration(value);
                                }}
                            />
                            <p className="text-xs text-muted-foreground">{uiText("Default: 600 (10 minutes)")}</p>
                        </div>
                        <div className="space-y-2">
                            <Label htmlFor="max_user_idle_timeout" className="text-xs">
                                {uiText("Max User Idle Timeout (seconds)")}
                            </Label>
                            <Input
                                id="max_user_idle_timeout"
                                type="number"
                                min="1"
                                value={maxUserIdleTimeout}
                                onChange={(e) => {
                                    const value = parseInt(e.target.value);
                                    if (!isNaN(value) && value > 0) setMaxUserIdleTimeout(value);
                                }}
                            />
                            <p className="text-xs text-muted-foreground">{uiText("Default: 10 seconds")}</p>
                        </div>
                    </div>
                </div>

                {externalPbxIntegrationsEnabled && (
                    <>
                        <Separator />

                        {/* External PBX Field Updates */}
                        <div className="space-y-4">
                            <div>
                                <h3 className="text-sm font-medium">{uiText("External PBX Field Updates")}</h3>
                                <p className="text-xs text-muted-foreground mt-0.5">
                                    {uiText("Optionally copy final gathered-context values into provider-native fields before transfer or hangup.")}
                                </p>
                            </div>
                            <div className="flex items-center justify-between">
                                <Label className="text-sm">{uiText("Field Mappings")}</Label>
                                <Button
                                    type="button"
                                    variant="outline"
                                    size="sm"
                                    onClick={() => setExternalPbxFieldMappings((current) => [
                                        ...current,
                                        { context_path: "", destination_field: "" },
                                    ])}
                                >
                                    <Plus className="mr-1 h-4 w-4" /> {uiText("Add mapping")}
                                </Button>
                            </div>
                            <div className="space-y-2">
                                {externalPbxFieldMappings.map((mapping, index) => (
                                    <div key={index} className="grid grid-cols-[1fr_1fr_auto] gap-2">
                                        <Input
                                            aria-label={`Gathered context field ${index + 1}`}
                                            value={mapping.context_path}
                                            onChange={(event) => setExternalPbxFieldMappings((current) =>
                                                current.map((item, itemIndex) =>
                                                    itemIndex === index
                                                        ? { ...item, context_path: event.target.value }
                                                        : item,
                                                )
                                            )}
                                            placeholder="qualified"
                                        />
                                        <Input
                                            aria-label={`External PBX destination field ${index + 1}`}
                                            value={mapping.destination_field}
                                            onChange={(event) => setExternalPbxFieldMappings((current) =>
                                                current.map((item, itemIndex) =>
                                                    itemIndex === index
                                                        ? { ...item, destination_field: event.target.value }
                                                        : item,
                                                )
                                            )}
                                            placeholder="address3"
                                        />
                                        <Button
                                            type="button"
                                            variant="ghost"
                                            size="icon"
                                            aria-label={`Remove external PBX field mapping ${index + 1}`}
                                            onClick={() => setExternalPbxFieldMappings((current) =>
                                                current.filter((_, itemIndex) => itemIndex !== index)
                                            )}
                                        >
                                            <Trash2Icon className="h-4 w-4" />
                                        </Button>
                                    </div>
                                ))}
                                {externalPbxFieldMappings.length === 0 && (
                                    <p className="text-xs text-muted-foreground">
                                        No external fields will be updated. Context names may be direct extracted-variable names or paths such as extracted_variables.qualified.
                                    </p>
                                )}
                                {!externalPbxFieldMappingsValid && (
                                    <p className="text-xs text-destructive">
                                        {uiText("Each mapping needs a context field and a destination field containing only letters, numbers, and underscores.")}
                                    </p>
                                )}
                            </div>

                            <div className="space-y-4 border-t pt-4">
                                <div>
                                    <h3 className="text-sm font-medium">{uiText("Lead Fields To Capture")}</h3>
                                    <p className="text-xs text-muted-foreground mt-0.5">
                                        {uiText("Extra lead fields to read from the inbound call, named without the header prefix (")}<code>first_name</code> {uiText("reads")} <code>X-VICIDIAL-first_name</code>{uiText("). Captured values are addressable in prompts as")} <code>{"{{initial_context.external_pbx_call.lead.<field>}}"}</code>{uiText(". Each field adds one request during call setup, so list only what the agent uses.")}
                                    </p>
                                </div>
                                <div className="flex items-center justify-between">
                                    <Label className="text-sm">{uiText("Lead Fields")}</Label>
                                    <Button
                                        type="button"
                                        variant="outline"
                                        size="sm"
                                        onClick={() => setExternalPbxLeadHeaders((current) => [...current, ""])}
                                    >
                                        <Plus className="mr-1 h-4 w-4" /> {uiText("Add field")}
                                    </Button>
                                </div>
                                <div className="space-y-2">
                                    {externalPbxLeadHeaders.map((field, index) => (
                                        <div key={index} className="grid grid-cols-[1fr_auto] gap-2">
                                            <Input
                                                aria-label={`External PBX lead field ${index + 1}`}
                                                value={field}
                                                onChange={(event) => setExternalPbxLeadHeaders((current) =>
                                                    current.map((item, itemIndex) =>
                                                        itemIndex === index ? event.target.value : item,
                                                    )
                                                )}
                                                placeholder="first_name"
                                            />
                                            <Button
                                                type="button"
                                                variant="ghost"
                                                size="icon"
                                                aria-label={`Remove external PBX lead field ${index + 1}`}
                                                onClick={() => setExternalPbxLeadHeaders((current) =>
                                                    current.filter((_, itemIndex) => itemIndex !== index)
                                                )}
                                            >
                                                <Trash2Icon className="h-4 w-4" />
                                            </Button>
                                        </div>
                                    ))}
                                    {externalPbxLeadHeaders.length === 0 && (
                                        <p className="text-xs text-muted-foreground">
                                            {uiText("Only the identity fields needed to transfer or hang up the call are captured.")}
                                        </p>
                                    )}
                                    {!externalPbxLeadHeadersValid && (
                                        <p className="text-xs text-destructive">
                                            {uiText("Each lead field must start with a letter and contain only letters, numbers, and underscores.")}
                                        </p>
                                    )}
                                </div>
                            </div>
                        </div>
                    </>
                )}
            </CardContent>
            <CardFooter className="justify-end gap-3 border-t pt-6">
                {isDirty && <span className="text-xs text-muted-foreground">{uiText("Unsaved changes")}</span>}
                <Button
                    onClick={handleSave}
                    disabled={
                        isSaving
                        || !isDirty
                        || !callDispositionsValid
                        || (externalPbxIntegrationsEnabled && !externalPbxSettingsValid)
                    }
                >
                    {isSaving ? uiText("Saving...") : uiText("Save General Settings")}
                </Button>
            </CardFooter>
        </Card>
    );
}

// ---------------------------------------------------------------------------
// Section: Template Variables
// ---------------------------------------------------------------------------

export function TemplateVariablesSection({
    templateContextVariables,
    onSave,
}: {
    templateContextVariables: Record<string, string>;
    onSave: (variables: Record<string, string>) => Promise<void>;
}) {
    const [contextVars, setContextVars] = useState<Record<string, string>>(templateContextVariables);
    const [newKey, setNewKey] = useState("");
    const [newValue, setNewValue] = useState("");
    const [isSaving, setIsSaving] = useState(false);

    const isDirty = useMemo(() => {
        const pendingVars = newKey && newValue ? { ...contextVars, [newKey]: newValue } : contextVars;
        return JSON.stringify(pendingVars) !== JSON.stringify(templateContextVariables);
    }, [contextVars, newKey, newValue, templateContextVariables]);

    useUnsavedChanges("variables", isDirty);

    const handleAdd = () => {
        if (newKey && newValue) {
            setContextVars((prev) => ({ ...prev, [newKey]: newValue }));
        }
        setNewKey("");
        setNewValue("");
    };

    const handleRemove = (key: string) => {
        setContextVars((prev) => {
            const next = { ...prev };
            delete next[key];
            return next;
        });
    };

    const handleSave = async () => {
        setIsSaving(true);
        try {
            let varsToSave = contextVars;
            if (newKey && newValue) {
                varsToSave = { ...varsToSave, [newKey]: newValue };
            }
            await onSave(varsToSave);
            toast.success(`Template variables saved. ${PUBLISH_WORKFLOW_REMINDER}`);
        } catch (error) {
            console.error("Failed to save variables:", error);
        } finally {
            setIsSaving(false);
        }
    };

    return (
        <Card id="variables">
            <CardHeader>
                <CardTitle className="flex items-center gap-2 text-base">
                    <Variable className="h-4 w-4" />
                    {uiText("Template Variables")}
                </CardTitle>
                <CardDescription>
                    {uiText("Variables available in workflow prompts via")} {`{{variable_name}}`} {uiText("syntax for testing the workflow.")}{" "}
                    <a href={SETTINGS_DOCUMENTATION_URLS.templateVariables} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-0.5 underline">{uiText("Learn more")} <ExternalLink className="h-3 w-3" /></a>
                </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
                {/* Existing Variables */}
                {Object.entries(contextVars).length > 0 && (
                    <div className="space-y-2">
                        <Label className="text-sm font-medium">{uiText("Current Variables")}</Label>
                        {Object.entries(contextVars).map(([key, value]) => (
                            <div key={key} className="flex items-center gap-2 rounded-md border p-2">
                                <div className="flex-1 min-w-0">
                                    <div className="text-sm font-medium">{key}</div>
                                    <div className="text-xs text-muted-foreground truncate">{value}</div>
                                </div>
                                <Button size="sm" variant="ghost" onClick={() => handleRemove(key)}>
                                    <Trash2Icon className="h-4 w-4" />
                                </Button>
                            </div>
                        ))}
                    </div>
                )}

                {/* Add New Variable */}
                <div className="space-y-3">
                    <Label className="text-sm font-medium">{uiText("Add New Variable")}</Label>
                    <div className="flex gap-2">
                        <div className="flex-1 space-y-1">
                            <Label htmlFor="var-key" className="text-xs">{uiText("Key")}</Label>
                            <Input
                                id="var-key"
                                placeholder={uiText("Enter variable key")}
                                value={newKey}
                                onChange={(e) => setNewKey(e.target.value)}
                            />
                        </div>
                        <div className="flex-1 space-y-1">
                            <Label htmlFor="var-value" className="text-xs">{uiText("Value")}</Label>
                            <Input
                                id="var-value"
                                placeholder={uiText("Enter variable value")}
                                value={newValue}
                                onChange={(e) => setNewValue(e.target.value)}
                            />
                        </div>
                    </div>
                    <Button size="sm" onClick={handleAdd} disabled={!newKey || !newValue}>
                        {uiText("Add Variable")}
                    </Button>
                </div>
            </CardContent>
            <CardFooter className="justify-end gap-3 border-t pt-6">
                {isDirty && <span className="text-xs text-muted-foreground">{uiText("Unsaved changes")}</span>}
                <Button onClick={handleSave} disabled={isSaving || !isDirty}>
                    {isSaving ? uiText("Saving...") : uiText("Save Variables")}
                </Button>
            </CardFooter>
        </Card>
    );
}

// ---------------------------------------------------------------------------
// Section: Dictionary
// ---------------------------------------------------------------------------

function DictionarySection({
    dictionary,
    onSave,
}: {
    dictionary: string;
    onSave: (dictionary: string) => Promise<void>;
}) {
    const [dictionaryValue, setDictionaryValue] = useState(dictionary);
    const [isSaving, setIsSaving] = useState(false);

    const isDirty = dictionaryValue !== dictionary;

    useUnsavedChanges("dictionary", isDirty);

    const handleSave = async () => {
        setIsSaving(true);
        try {
            await onSave(dictionaryValue);
            toast.success(`Dictionary saved. ${PUBLISH_WORKFLOW_REMINDER}`);
        } catch (error) {
            console.error("Failed to save dictionary:", error);
        } finally {
            setIsSaving(false);
        }
    };

    return (
        <Card id="dictionary">
            <CardHeader>
                <CardTitle className="flex items-center gap-2 text-base">
                    <BookA className="h-4 w-4" />
                    {uiText("Dictionary")}
                </CardTitle>
                <CardDescription>
                    {uiText("Add words the agent should actively listen for — company jargon, names, industry terms. May incur extra cost depending on provider.")}
                </CardDescription>
            </CardHeader>
            <CardContent>
                <Textarea
                    placeholder={uiText("Enter words separated by comma (e.g. billing department, tretinoin)")}
                    value={dictionaryValue}
                    onChange={(e) => setDictionaryValue(e.target.value)}
                    rows={4}
                    className="resize-none"
                />
            </CardContent>
            <CardFooter className="justify-end gap-3 border-t pt-6">
                {isDirty && <span className="text-xs text-muted-foreground">{uiText("Unsaved changes")}</span>}
                <Button onClick={handleSave} disabled={isSaving || !isDirty}>
                    {isSaving ? uiText("Saving...") : uiText("Save Dictionary")}
                </Button>
            </CardFooter>
        </Card>
    );
}

// ---------------------------------------------------------------------------
// Section: Voicemail & Screening
// ---------------------------------------------------------------------------

function VoicemailSection({
    workflowConfigurations,
    defaultAnswerClassifierPrompt,
    workflowName,
    onSave,
}: {
    workflowConfigurations: WorkflowConfigurations;
    defaultAnswerClassifierPrompt: string;
    workflowName: string;
    onSave: (configurations: WorkflowConfigurations, workflowName: string) => Promise<void>;
}) {
    const getConfig = (): VoicemailDetectionConfiguration => ({
        ...DEFAULT_VOICEMAIL_DETECTION_CONFIGURATION,
        ...workflowConfigurations.voicemail_detection,
    });

    const [enabled, setEnabled] = useState(getConfig().enabled);
    const [useWorkflowLlm, setUseWorkflowLlm] = useState(getConfig().use_workflow_llm);
    const [provider, setProvider] = useState(getConfig().provider || "openai");
    const [model, setModel] = useState(getConfig().model || "gpt-4.1");
    const [apiKey, setApiKey] = useState(getConfig().api_key || "");
    const savedPrompt = getConfig().system_prompt;
    const [systemPrompt, setSystemPrompt] = useState(savedPrompt || "");
    const [promptEdited, setPromptEdited] = useState(false);

    // The defaults endpoint resolves after first paint. A workflow that saved its
    // own instructions keeps showing those; one that never did starts from the
    // built-in text so it can be edited rather than written from scratch.
    useEffect(() => {
        if (promptEdited) return;
        setSystemPrompt(savedPrompt || defaultAnswerClassifierPrompt);
    }, [defaultAnswerClassifierPrompt, promptEdited, savedPrompt]);
    const [answerSettings, setAnswerSettings] = useState(readAnswerSupervisorSettings(getConfig()));
    const [isSaving, setIsSaving] = useState(false);

    const isDirty = useMemo(() => {
        const init = {
            ...DEFAULT_VOICEMAIL_DETECTION_CONFIGURATION,
            ...workflowConfigurations.voicemail_detection,
        };
        return (
            enabled !== init.enabled ||
            useWorkflowLlm !== init.use_workflow_llm ||
            provider !== (init.provider || "openai") ||
            model !== (init.model || "gpt-4.1") ||
            apiKey !== (init.api_key || "") ||
            // Showing the built-in text is not a change; editing it is. Match the
            // prefill's truthiness test, or a stored "" reads as dirty on load.
            systemPrompt !== (init.system_prompt || defaultAnswerClassifierPrompt) ||
            JSON.stringify(answerSettings) !== JSON.stringify(readAnswerSupervisorSettings(init))
        );
    }, [enabled, useWorkflowLlm, provider, model, apiKey, systemPrompt, defaultAnswerClassifierPrompt, answerSettings, workflowConfigurations]);

    useUnsavedChanges("voicemail", isDirty);

    const handleSave = async () => {
        setIsSaving(true);
        try {
            const voicemailConfig: VoicemailDetectionConfiguration = {
                ...answerSettings,
                enabled,
                use_workflow_llm: useWorkflowLlm,
                provider: useWorkflowLlm ? undefined : provider,
                model: useWorkflowLlm ? undefined : model,
                api_key: useWorkflowLlm ? undefined : apiKey,
                // Persist only instructions that differ from the built-in text, so a
                // workflow that never customized them keeps following platform updates
                // instead of freezing today's copy. Clearing the box reverts to them.
                system_prompt:
                    systemPrompt.trim() &&
                        systemPrompt.trim() !== defaultAnswerClassifierPrompt.trim()
                        ? systemPrompt.trim()
                        : undefined,
            };
            await onSave(
                { ...workflowConfigurations, voicemail_detection: voicemailConfig },
                workflowName,
            );
            setSystemPrompt(voicemailConfig.system_prompt || defaultAnswerClassifierPrompt);
            setPromptEdited(false);
            toast.success(`Voicemail settings saved. ${PUBLISH_WORKFLOW_REMINDER}`);
        } catch (error) {
            console.error("Failed to save voicemail settings:", error);
        } finally {
            setIsSaving(false);
        }
    };

    return (
        <Card id="voicemail">
            <CardHeader>
                <CardTitle className="flex items-center gap-2 text-base">
                    <PhoneOff className="h-4 w-4" />
                    {uiText("Voicemail & Screening")}
                </CardTitle>
                <CardDescription>
                    {uiText("Choose how the agent handles voicemail and call screening. Applies to outbound calls with separate speech and language models.")}
                    <span className="mt-2 block">
                        {uiText("These settings do not apply to realtime speech-to-speech models. Support for realtime models is coming soon.")}
                    </span>
                </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
                <div className="flex items-center space-x-2 rounded-md border bg-muted/20 p-2">
                    <Switch id="voicemail-enabled" checked={enabled} onCheckedChange={setEnabled} />
                    <Label htmlFor="voicemail-enabled">{uiText("Enable voicemail and screening handling")}</Label>
                </div>

                {enabled && (
                    <>
                        <AnswerSupervisorFields value={answerSettings} onChange={setAnswerSettings} />
                        <details className="rounded-md border p-3">
                            <summary className="cursor-pointer text-sm font-medium">{uiText("Classification model")}</summary>
                            <div className="mt-3 space-y-3">
                                <div className="flex items-center space-x-2 rounded-md border bg-muted/20 p-2">
                                    <Switch
                                        id="voicemail-use-workflow-llm"
                                        checked={useWorkflowLlm}
                                        onCheckedChange={setUseWorkflowLlm}
                                    />
                                    <Label htmlFor="voicemail-use-workflow-llm">{uiText("Use Workflow LLM")}</Label>
                                    <Label className="ml-2 text-xs text-muted-foreground">
                                        {uiText("Use the LLM configured for this workflow.")}
                                    </Label>
                                </div>

                                {!useWorkflowLlm && (
                                    <LLMConfigSelector
                                        provider={provider}
                                        onProviderChange={setProvider}
                                        model={model}
                                        onModelChange={setModel}
                                        apiKey={apiKey}
                                        onApiKeyChange={setApiKey}
                                    />
                                )}

                                <div className="space-y-2">
                                    <Label htmlFor="voicemail-system-prompt">{uiText("Classifier instructions")}</Label>
                                    <Textarea
                                        id="voicemail-system-prompt"
                                        disabled={isSaving}
                                        rows={6}
                                        maxLength={8000}
                                        value={systemPrompt}
                                        placeholder={uiText("Leave blank to use the built-in instructions.")}
                                        onChange={e => {
                                            setPromptEdited(true);
                                            setSystemPrompt(e.target.value);
                                        }}
                                    />
                                    <p className="text-xs text-muted-foreground">
                                        These instructions decide whether the answering party is a person, a
                                        voicemail, a screening service or an IVR menu. Edit them when your
                                        calls are not in English: describe the greetings and carrier
                                        announcements your callers actually hear. Leave them unchanged to
                                        keep following the built-in instructions as they improve; clear the
                                        box to go back to them. The reply must be a single label —
                                        CONVERSATION, VOICEMAIL, NO_MESSAGE, SCREENER, SCREENING_WAIT, IVR
                                        or UNKNOWN. Anything else is read as UNKNOWN, which lets the call
                                        through to the agent, so instructions that only answer CONVERSATION
                                        or VOICEMAIL will silently disable screening and IVR handling.
                                    </p>
                                </div>
                            </div>
                        </details>
                    </>
                )}
            </CardContent>
            <CardFooter className="justify-end gap-3 border-t pt-6">
                {isDirty && <span className="text-xs text-muted-foreground">{uiText("Unsaved changes")}</span>}
                <Button onClick={handleSave} disabled={isSaving || !isDirty || (enabled && isVoicemailMessageMissing(answerSettings))}>
                    {isSaving ? uiText("Saving...") : uiText("Save Voicemail Settings")}
                </Button>
            </CardFooter>
        </Card>
    );
}

// ---------------------------------------------------------------------------
// Section: Agent UUID
// ---------------------------------------------------------------------------

function AgentUuidSection({ workflowUuid }: { workflowUuid: string }) {
    const handleCopy = async () => {
        try {
            await copyTextToClipboard(workflowUuid);
            toast.success(uiText("Agent UUID copied"));
        } catch {
            toast.error(uiText("Failed to copy Agent UUID"));
        }
    };

    return (
        <Card id="identity">
            <CardHeader>
                <CardTitle className="flex items-center gap-2 text-base">
                    <Fingerprint className="h-4 w-4" />
                    {uiText("Agent UUID")}
                </CardTitle>
                <CardDescription>
                    {uiText("Stable identifier for this agent. Used in agent-stream URLs and other integrations where a numeric workflow ID isn't portable.")}
                </CardDescription>
            </CardHeader>
            <CardContent>
                <button
                    type="button"
                    onClick={handleCopy}
                    title={uiText("Click to copy")}
                    className="group flex w-full items-center gap-2 rounded-md border bg-muted/20 p-2 text-left font-mono text-xs transition-colors hover:bg-muted/40"
                >
                    <code className="flex-1 truncate">{workflowUuid}</code>
                    <Clipboard className="h-3.5 w-3.5 shrink-0 text-muted-foreground transition-colors group-hover:text-foreground" />
                </button>
            </CardContent>
            <CardFooter className="border-t pt-6">
                <Button variant="outline" size="sm" onClick={handleCopy}>
                    <Clipboard className="h-3.5 w-3.5 mr-2" />
                    {uiText("Copy UUID")}
                </Button>
            </CardFooter>
        </Card>
    );
}


// ---------------------------------------------------------------------------
// All sections together, with the "On this page" nav. Rendered by the settings
// page and by the editor's Settings view; hosts that show a section elsewhere
// (the editor shows model and variables as views of their own) leave it out.
// ---------------------------------------------------------------------------

/** The slice of editor state the sections read and write. */
export type WorkflowSettingsState = Pick<
    ReturnType<typeof useWorkflowState>,
    | "workflowConfigurations"
    | "defaultCallDispositions"
    | "defaultAnswerClassifierPrompt"
    | "textChatInactivityTimeoutConstraints"
    | "widgetTextDefaults"
    | "templateContextVariables"
    | "dictionary"
    | "saveWorkflowConfigurations"
    | "saveTemplateContextVariables"
    | "saveDictionary"
>;

export type WorkflowSettingsSectionsProps = WorkflowSettingsState & {
    workflowId: number;
    workflowName: string;
    workflowUuid?: string | null;
    /** Section ids to leave out. */
    hide?: string[];
    /**
     * The forms that copy the saved settings when they mount are mounted again
     * when the number for their section changes, to take settings that were
     * saved elsewhere. Two forms are never mounted again: the model form reads
     * the settings from props, and the variables form copies the template
     * variables, which a reload does not change.
     */
    formKey?: (section: string) => number;
};

export function WorkflowSettingsSections({
    workflowId,
    workflowName,
    workflowUuid,
    hide = [],
    formKey,
    workflowConfigurations,
    defaultCallDispositions,
    defaultAnswerClassifierPrompt,
    textChatInactivityTimeoutConstraints,
    widgetTextDefaults,
    templateContextVariables,
    dictionary,
    saveWorkflowConfigurations,
    saveTemplateContextVariables,
    saveDictionary,
}: WorkflowSettingsSectionsProps) {
    const { dirtySections } = useUnsavedChangesContext();
    const [isEmbedDialogOpen, setIsEmbedDialogOpen] = useState(false);
    const hidden = hide.join(",");
    const hasUuid = Boolean(workflowUuid);
    const navItems = useMemo(
        () => NAV_ITEMS.filter((item) => !hidden.split(",").includes(item.id) && (item.id !== "identity" || hasUuid)),
        [hidden, hasUuid],
    );
    const [activeSection, setActiveSection] = useState(navItems[0]?.id ?? "general");
    const show = (id: string) => !hide.includes(id);
    const keyOf = (section: string) => `${section}:${formKey?.(section) ?? 0}`;
    const resolved = workflowConfigurations
        ? resolveWorkflowConfigurations(workflowConfigurations)
        : null;
    const ready = resolved !== null;

    // Intersection observer for the active nav link. The sections only exist
    // once the configurations have resolved, so observe from then.
    useEffect(() => {
        if (!ready) return;
        const observer = new IntersectionObserver(
            (entries) => {
                for (const entry of entries) {
                    if (entry.isIntersecting) {
                        setActiveSection(entry.target.id);
                        break;
                    }
                }
            },
            { rootMargin: "-20% 0px -60% 0px" },
        );
        navItems.forEach((item) => {
            const el = document.getElementById(item.id);
            if (el) observer.observe(el);
        });
        return () => observer.disconnect();
    }, [navItems, ready]);

    return (
        <>
            <div className="flex gap-8">
                {/* Sections */}
                <div className="min-w-0 flex-1 space-y-8">
                    {resolved && (
                        <>
                            {show("general") && (
                                <GeneralSection
                                    key={keyOf("general")}
                                    workflowConfigurations={resolved}
                                    defaultCallDispositions={defaultCallDispositions}
                                    workflowName={workflowName}
                                    workflowId={workflowId}
                                    onSave={saveWorkflowConfigurations}
                                />
                            )}

                            {show("models") && (
                                <WorkflowModelConfiguration
                                    key={workflowId}
                                    workflowConfigurations={resolved}
                                    workflowName={workflowName}
                                    onSave={saveWorkflowConfigurations}
                                />
                            )}

                            {show("variables") && (
                                <TemplateVariablesSection
                                    templateContextVariables={templateContextVariables}
                                    onSave={saveTemplateContextVariables}
                                />
                            )}

                            {show("dictionary") && <DictionarySection key={keyOf("dictionary")} dictionary={dictionary} onSave={saveDictionary} />}
                            {show("prompt-caching") && <PromptCachingSection key={keyOf("prompt-caching")} workflowConfigurations={resolved} onSave={value => saveWorkflowConfigurations(value, workflowName)} />}

                            {show("voicemail") && (
                                <VoicemailSection
                                    key={keyOf("voicemail")}
                                    defaultAnswerClassifierPrompt={defaultAnswerClassifierPrompt}
                                    workflowConfigurations={resolved}
                                    workflowName={workflowName}
                                    onSave={saveWorkflowConfigurations}
                                />
                            )}

                            {show("deployment") && (
                                <Card id="deployment">
                                    <CardHeader>
                                        <CardTitle className="flex items-center gap-2 text-base">
                                            <Rocket className="h-4 w-4" />
                                            {uiText("Add to Website")}
                                        </CardTitle>
                                        <CardDescription>
                                            {uiText("Configure a widget to add this voice agent to your website.")}{" "}
                                            <a href={SETTINGS_DOCUMENTATION_URLS.deployment} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-0.5 underline">{uiText("Learn more")} <ExternalLink className="h-3 w-3" /></a>
                                        </CardDescription>
                                    </CardHeader>
                                    <CardFooter className="border-t pt-6">
                                        <Button variant="outline" onClick={() => setIsEmbedDialogOpen(true)}>
                                            {uiText("Configure Widget")}
                                        </Button>
                                    </CardFooter>
                                </Card>
                            )}

                            {show("report") && <ReportSection workflowId={workflowId} />}

                            {show("identity") && workflowUuid && <AgentUuidSection workflowUuid={workflowUuid} />}
                        </>
                    )}
                </div>

                {/* ---- Right-side sticky nav ---- */}
                <nav className="hidden w-44 shrink-0 lg:block">
                    <div className="sticky top-20 space-y-1">
                        <p className="mb-2 text-xs font-medium uppercase tracking-wider text-muted-foreground">
                            {uiText("On this page")}
                        </p>
                        {navItems.map((item) => (
                            <a
                                key={item.id}
                                href={`#${item.id}`}
                                className={`flex items-center gap-1.5 rounded-md px-2 py-1 text-sm transition-colors hover:text-foreground ${
                                    activeSection === item.id
                                        ? "font-medium text-foreground"
                                        : "text-muted-foreground"
                                }`}
                            >
                                {item.label}
                                {dirtySections.has(item.id) && (
                                    <span className="h-1.5 w-1.5 rounded-full bg-orange-500" />
                                )}
                            </a>
                        ))}
                    </div>
                </nav>
            </div>

            {/* Dialogs for complex sections */}
            {resolved && (
                <EmbedDialog
                    open={isEmbedDialogOpen}
                    onOpenChange={setIsEmbedDialogOpen}
                    workflowId={workflowId}
                    workflowName={workflowName}
                    workflowConfigurations={resolved}
                    textChatInactivityTimeoutConstraints={textChatInactivityTimeoutConstraints}
                    widgetTextDefaults={widgetTextDefaults}
                    onSaveWorkflowConfigurations={saveWorkflowConfigurations}
                />
            )}
        </>
    );
}
