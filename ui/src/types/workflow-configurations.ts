import type {
    AmbientNoiseConfigurationDefaults,
    CallDispositionOption as GeneratedCallDispositionOption,
    ModelConfigurationOverride,
    PromptVariablesConfiguration,
    WorkflowConfigurationDefaults as GeneratedWorkflowConfigurationDefaults,
} from "@/client/types.gen";

export type WorkflowConfigurationDefaults = GeneratedWorkflowConfigurationDefaults;

export type AmbientNoiseConfiguration = Omit<
    AmbientNoiseConfigurationDefaults,
    "enabled" | "volume"
> & {
    enabled: boolean;
    volume: number;
    storage_key?: string;
    storage_backend?: string;
    original_filename?: string;
};

export type TurnStopStrategy = NonNullable<GeneratedWorkflowConfigurationDefaults["turn_stop_strategy"]>;
export type TurnStartStrategy = NonNullable<GeneratedWorkflowConfigurationDefaults["turn_start_strategy"]>;
export const DEFAULT_TURN_START_STRATEGY: TurnStartStrategy = 'min_words';
export const DEFAULT_TURN_START_MIN_WORDS = 2;

// "provisional_vad" was retired. Definitions saved before then still carry it,
// so map it onto the option the backend now resolves such a value to, rather
// than handing the select a value it has no entry for.
function coerceTurnStartStrategy(value: string): TurnStartStrategy {
    return TURN_START_STRATEGY_OPTIONS.some(o => o.value === value)
        ? (value as TurnStartStrategy)
        : DEFAULT_TURN_START_STRATEGY;
}

export const TURN_START_STRATEGY_OPTIONS: Array<{
    value: TurnStartStrategy;
    label: string;
    description: string;
}> = [
    {
        value: 'default',
        label: 'Voice activity',
        description: 'Interrupt when the STT provider or local voice activity detection signals speech.',
    },
    {
        value: 'min_words',
        label: 'Minimum words',
        description: 'Wait for a minimum number of transcribed words before interrupting bot speech.',
    },
];

export interface AnswerMessage {
    text?: string;
    recording_id?: string;
    recording_pk?: number;
}

export interface AnswerSupervisorSettings {
    listening_window_ms?: number;
    human_utterance_max_ms?: number;
    machine_utterance_cap_ms?: number;
    classify_budget_ms?: number;
    screening_wait_ms?: number;
    max_screening_rearms?: number;
    voicemail_action?: 'hangup' | 'leave_message';
    voicemail_message?: AnswerMessage;
    screening_message?: AnswerMessage;
}

export interface VoicemailDetectionConfiguration extends AnswerSupervisorSettings {
    enabled: boolean;
    use_workflow_llm: boolean;
    provider?: string;
    model?: string;
    api_key?: string;
    system_prompt?: string;  // Overrides the built-in classifier instructions
}

export const DEFAULT_VOICEMAIL_DETECTION_CONFIGURATION: VoicemailDetectionConfiguration = {
    enabled: false,
    use_workflow_llm: true,
    voicemail_action: 'hangup',
};

export interface TranscriptConfiguration {
    include_end_timestamps: boolean;
}

export interface ExternalPBXFieldMapping {
    context_path: string;
    destination_field: string;
}

export type CallDispositionOption = GeneratedCallDispositionOption;

export const DEFAULT_TRANSCRIPT_CONFIGURATION: TranscriptConfiguration = {
    include_end_timestamps: false,
};

export interface BackchannelConfiguration {
    enabled: boolean;
    mode: "audio" | "workflow_llm";
    languages: { language: string; phrases: string[] }[];
    pause_ms: number;
    cooldown_seconds: number;
    volume: number;
    disabled_node_ids: string[];
}

export const DEFAULT_BACKCHANNEL: BackchannelConfiguration = {
    enabled: false, mode: "audio", languages: [], pause_ms: 700,
    cooldown_seconds: 8, volume: 0.6, disabled_node_ids: [],
};

export function normalizeBackchannel(value: BackchannelConfiguration): BackchannelConfiguration {
    return { ...value,
        languages: value.languages.map((entry) => ({ language: entry.language.trim(), phrases: entry.phrases.map((p) => p.trim()).filter(Boolean) })),
        disabled_node_ids: value.disabled_node_ids.map((id) => id.trim()).filter(Boolean),
    };
}

export function isBackchannelValid(value: BackchannelConfiguration): boolean {
    const clean = normalizeBackchannel(value);
    return (!clean.enabled || clean.languages.length > 0)
        && clean.languages.length <= 5
        && new Set(clean.languages.map((l) => l.language.toLowerCase())).size === clean.languages.length
        && clean.languages.every((entry) => /^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$/.test(entry.language)
            && entry.phrases.length <= 5 && entry.phrases.every((p) => p.length <= 60))
        && clean.pause_ms >= 400 && clean.pause_ms <= 1500
        && clean.cooldown_seconds >= 5 && clean.cooldown_seconds <= 60;
}

type WorkflowConfigurationBase = Omit<
    GeneratedWorkflowConfigurationDefaults,
    | "ambient_noise_configuration"
    | "max_call_duration"
    | "max_user_idle_timeout"
    | "smart_turn_stop_secs"
    | "turn_start_strategy"
    | "turn_start_min_words"
    | "turn_stop_strategy"
    | "dictionary"
    | "context_compaction_enabled"
    | "tts_cache_enabled"
    | "backchannel"
    | "call_dispositions"
    | "text_chat_inactivity_timeout_seconds"
    | "external_pbx_field_mappings"
    | "external_pbx_lead_headers"
    | "prompt_variables"
>;

export type WorkflowConfigurations = WorkflowConfigurationBase & {
    ambient_noise_configuration: AmbientNoiseConfiguration;
    max_call_duration: number;  // Maximum call duration in seconds
    max_user_idle_timeout: number;  // Maximum user idle time in seconds
    smart_turn_stop_secs: number;  // Timeout in seconds for incomplete turn detection
    turn_start_strategy: TurnStartStrategy;  // Strategy for detecting start of user turn/interruption
    turn_start_min_words: number;  // Minimum transcribed words required for minimum-word interruptions
    turn_stop_strategy: TurnStopStrategy;  // Strategy for detecting end of user turn
    dictionary?: string;  // Comma-separated words for voice agent to listen for
    voicemail_detection?: VoicemailDetectionConfiguration;
    transcript_configuration: TranscriptConfiguration;
    context_compaction_enabled: boolean;  // Summarize context on node transitions to remove stale tool calls
    tts_cache_enabled: boolean;
    backchannel?: BackchannelConfiguration;
    prompt_variables?: PromptVariablesConfiguration;
    call_dispositions: CallDispositionOption[];  // Allowed terminal business outcomes
    text_chat_inactivity_timeout_seconds?: number;  // End inactive text chats after this many seconds
    external_pbx_field_mappings: ExternalPBXFieldMapping[];
    external_pbx_lead_headers: string[];  // Extra lead fields to capture from the inbound INVITE
    model_configuration_override?: ModelConfigurationOverride | null;  // Catalog binding; absent means inherit the organization default
    [key: string]: unknown;  // Allow additional properties for future configurations
};

const FALLBACK_WORKFLOW_CONFIGURATIONS: WorkflowConfigurations = {
    ambient_noise_configuration: {
        enabled: false,
        volume: 0.3
    },
    max_call_duration: 300,
    max_user_idle_timeout: 10,  // 10 seconds
    smart_turn_stop_secs: 2,  // 2 seconds
    turn_start_strategy: DEFAULT_TURN_START_STRATEGY,
    turn_start_min_words: DEFAULT_TURN_START_MIN_WORDS,
    turn_stop_strategy: 'transcription',  // Default to transcription-based detection
    dictionary: '',
    transcript_configuration: DEFAULT_TRANSCRIPT_CONFIGURATION,
    context_compaction_enabled: false,
    tts_cache_enabled: false,
    backchannel: DEFAULT_BACKCHANNEL,
    call_dispositions: [],
    external_pbx_field_mappings: [],
    external_pbx_lead_headers: [],
};

export function resolveWorkflowConfigurations(
    configurations?: Partial<WorkflowConfigurations> | null,
    defaults?: WorkflowConfigurationDefaults | null,
): WorkflowConfigurations {
    return {
        ...FALLBACK_WORKFLOW_CONFIGURATIONS,
        ...defaults,
        ...configurations,
        ambient_noise_configuration: {
            ...FALLBACK_WORKFLOW_CONFIGURATIONS.ambient_noise_configuration,
            ...defaults?.ambient_noise_configuration,
            ...configurations?.ambient_noise_configuration,
        },
        max_call_duration:
            configurations?.max_call_duration
            ?? defaults?.max_call_duration
            ?? FALLBACK_WORKFLOW_CONFIGURATIONS.max_call_duration,
        max_user_idle_timeout:
            configurations?.max_user_idle_timeout
            ?? defaults?.max_user_idle_timeout
            ?? FALLBACK_WORKFLOW_CONFIGURATIONS.max_user_idle_timeout,
        smart_turn_stop_secs:
            configurations?.smart_turn_stop_secs
            ?? defaults?.smart_turn_stop_secs
            ?? FALLBACK_WORKFLOW_CONFIGURATIONS.smart_turn_stop_secs,
        turn_start_strategy: coerceTurnStartStrategy(
            configurations?.turn_start_strategy
            ?? defaults?.turn_start_strategy
            ?? FALLBACK_WORKFLOW_CONFIGURATIONS.turn_start_strategy,
        ),
        turn_start_min_words:
            configurations?.turn_start_min_words
            ?? defaults?.turn_start_min_words
            ?? FALLBACK_WORKFLOW_CONFIGURATIONS.turn_start_min_words,
        turn_stop_strategy:
            configurations?.turn_stop_strategy
            ?? defaults?.turn_stop_strategy
            ?? FALLBACK_WORKFLOW_CONFIGURATIONS.turn_stop_strategy,
        dictionary:
            configurations?.dictionary
            ?? defaults?.dictionary
            ?? FALLBACK_WORKFLOW_CONFIGURATIONS.dictionary,
        context_compaction_enabled:
            configurations?.context_compaction_enabled
            ?? defaults?.context_compaction_enabled
            ?? FALLBACK_WORKFLOW_CONFIGURATIONS.context_compaction_enabled,
        backchannel: {
            ...DEFAULT_BACKCHANNEL, ...defaults?.backchannel, ...configurations?.backchannel,
            languages: (configurations?.backchannel?.languages ?? defaults?.backchannel?.languages ?? [])
                .map((entry) => ({ language: entry.language, phrases: entry.phrases ?? [] })),
        },
        tts_cache_enabled:
            configurations?.tts_cache_enabled
            ?? defaults?.tts_cache_enabled
            ?? FALLBACK_WORKFLOW_CONFIGURATIONS.tts_cache_enabled,
        call_dispositions:
            configurations?.call_dispositions
            ?? defaults?.call_dispositions
            ?? FALLBACK_WORKFLOW_CONFIGURATIONS.call_dispositions,
        text_chat_inactivity_timeout_seconds:
            configurations?.text_chat_inactivity_timeout_seconds
            ?? defaults?.text_chat_inactivity_timeout_seconds,
        external_pbx_field_mappings:
            configurations?.external_pbx_field_mappings
            ?? defaults?.external_pbx_field_mappings
            ?? FALLBACK_WORKFLOW_CONFIGURATIONS.external_pbx_field_mappings,
        external_pbx_lead_headers:
            configurations?.external_pbx_lead_headers
            // Cast until `npm run generate-client` runs against a backend
            // carrying this field; the generated defaults type predates it.
            ?? (defaults?.external_pbx_lead_headers as string[] | undefined)
            ?? FALLBACK_WORKFLOW_CONFIGURATIONS.external_pbx_lead_headers,
        transcript_configuration: {
            ...DEFAULT_TRANSCRIPT_CONFIGURATION,
            ...(defaults?.transcript_configuration as Partial<TranscriptConfiguration> | undefined),
            ...(configurations?.transcript_configuration as Partial<TranscriptConfiguration> | undefined),
        },
    };
}
