import { Plus, Trash2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { BackchannelConfiguration, isBackchannelValid, normalizeBackchannel } from "@/types/workflow-configurations";

export function BackchannelSettings({ value, onChange }: {
    value: BackchannelConfiguration;
    onChange: (value: BackchannelConfiguration) => void;
}) {
    return <div className="space-y-4">
        <div className="flex items-center justify-between">
            <Label htmlFor="backchannel-enabled">Listening acknowledgments (experimental)</Label>
            <Switch id="backchannel-enabled" checked={value.enabled} onCheckedChange={(enabled) => onChange({ ...value, enabled })} />
        </div>
        <p className="text-xs text-muted-foreground">Short listening sounds during unfinished thoughts. Works with Deepgram Flux (including Dograh STT) or local Smart Turn. Flux keeps control of turn endings regardless of the Turn Detection selection and always uses a model suitability check. Not available for speech-to-speech models or transferred agents.</p>
        {value.enabled && <>
            <Label htmlFor="backchannel-mode">When to acknowledge</Label>
            <Select value={value.mode} onValueChange={(mode: BackchannelConfiguration["mode"]) => onChange({ ...value, mode })}>
                <SelectTrigger id="backchannel-mode"><SelectValue /></SelectTrigger>
                <SelectContent>
                    <SelectItem value="audio">Automatic: Smart Turn audio / Flux model check</SelectItem>
                    <SelectItem value="workflow_llm">Always check with workflow model</SelectItem>
                </SelectContent>
            </Select>
            <p className="text-xs text-muted-foreground">The model check uses interim transcripts and recent acknowledgments. It is always used with Flux, and optional with Smart Turn. Late or uncertain decisions stay silent. It makes additional calls to your workflow’s text model.</p>
            {value.languages.map((entry, index) => <div key={index} className="space-y-2 rounded-md border p-3">
                <div className="flex items-center gap-2">
                    <Input aria-label={`Language ${index + 1}`} placeholder="it-IT, de-DE, en-US…" value={entry.language} onChange={(e) => onChange({ ...value, languages: value.languages.map((item, i) => i === index ? { ...item, language: e.target.value } : item) })} />
                    <Button type="button" variant="ghost" size="icon" aria-label={`Remove language ${index + 1}`} onClick={() => onChange({ ...value, languages: value.languages.filter((_, i) => i !== index) })}><Trash2 className="size-4" /></Button>
                </div>
                <Textarea aria-label={`Phrases ${index + 1}`} placeholder="Optional: up to five phrases, one per line. Leave empty to generate with your workflow model." value={entry.phrases.join("\n")} onChange={(e) => onChange({ ...value, languages: value.languages.map((item, i) => i === index ? { ...item, phrases: e.target.value.split("\n") } : item) })} onBlur={() => onChange(normalizeBackchannel(value))} />
            </div>)}
            <Button type="button" variant="outline" size="sm" disabled={value.languages.length >= 5} onClick={() => onChange({ ...value, languages: [...value.languages, { language: "", phrases: [] }] })}><Plus className="mr-2 size-4" />Add language</Button>
            <p className="text-xs text-muted-foreground">Your voice must support these languages. Empty lists generate three neutral phrases when a call starts. Audio is prepared in the background and reused for an hour on this server; acknowledgments remain silent until ready. Use custom phrases for predictable wording.</p>
            <div className="grid grid-cols-2 gap-3">
                <div className="space-y-1"><Label htmlFor="backchannel-pause">Pause before acknowledgment (ms)</Label><Input id="backchannel-pause" type="number" min={400} max={1500} step={100} value={value.pause_ms} onChange={(e) => onChange({ ...value, pause_ms: Number(e.target.value) })} /></div>
                <div className="space-y-1"><Label htmlFor="backchannel-cooldown">Minimum interval (seconds)</Label><Input id="backchannel-cooldown" type="number" min={5} max={60} value={value.cooldown_seconds} onChange={(e) => onChange({ ...value, cooldown_seconds: Number(e.target.value) })} /></div>
            </div>
            <Label htmlFor="backchannel-silent-nodes">Silent steps (node IDs, comma-separated)</Label>
            <Input id="backchannel-silent-nodes" value={value.disabled_node_ids.join(",")} onChange={(e) => onChange({ ...value, disabled_node_ids: e.target.value.split(",") })} onBlur={() => onChange(normalizeBackchannel(value))} placeholder="Disable during number or address collection" />
            {!isBackchannelValid(value) && <p role="alert" className="text-xs text-destructive">Add 1–5 unique language codes. Use up to five phrases per language, at most 60 characters each; a pause of 400–1500 ms; and an interval of 5–60 seconds.</p>}
            <p className="text-xs text-muted-foreground">At most one acknowledgment per user turn. The caller’s resumption and the agent’s real response always take priority.</p>
        </>}
    </div>;
}
