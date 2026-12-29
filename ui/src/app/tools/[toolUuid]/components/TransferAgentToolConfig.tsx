"use client";

import type { TransferAgentConfig } from "@/client/types.gen";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
} from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { uiText } from "@/lib/uiText";

export type TransferGreetingMode = NonNullable<TransferAgentConfig["greeting_mode"]>;

export interface TransferAgentWorkflowOption {
    id: number;
    name: string;
}

/** How the destination agent opens, in the order the select offers them. */
const GREETING_MODES: { value: TransferGreetingMode; label: string; hint: string }[] = [
    {
        value: "start_greeting",
        label: uiText("Play its greeting, then wait"),
        hint: uiText("The destination plays its Start Call greeting and waits for the caller to speak."),
    },
    {
        value: "continue",
        label: uiText("Continue the conversation"),
        hint: uiText("No greeting. The destination opens with a reply based on the handover note."),
    },
    {
        value: "introduce_and_continue",
        label: uiText("Introduce itself, then continue"),
        hint: uiText("The destination says the introduction below in its own voice, then replies based on the handover note."),
    },
];

export interface TransferAgentToolConfigProps {
    name: string;
    onNameChange: (name: string) => void;
    description: string;
    onDescriptionChange: (description: string) => void;
    /** The agent this tool transfers to. */
    workflowId: string;
    onWorkflowIdChange: (workflowId: string) => void;
    /** Agents in this organization, offered as the destination. */
    workflows: TransferAgentWorkflowOption[];
    workflowsLoading?: boolean;
    message: string;
    onMessageChange: (message: string) => void;
    /** How the destination agent opens once it has the call. */
    greetingMode: TransferGreetingMode;
    onGreetingModeChange: (greetingMode: TransferGreetingMode) => void;
    /** What the destination says as it takes over; used by "introduce_and_continue". */
    introduction: string;
    onIntroductionChange: (introduction: string) => void;
}

export function TransferAgentToolConfig({
    name,
    onNameChange,
    description,
    onDescriptionChange,
    workflowId,
    onWorkflowIdChange,
    workflows,
    workflowsLoading = false,
    message,
    onMessageChange,
    greetingMode,
    onGreetingModeChange,
    introduction,
    onIntroductionChange,
}: TransferAgentToolConfigProps) {
    const selectedMode = GREETING_MODES.find((mode) => mode.value === greetingMode);
    return (
        <Card>
            <CardHeader>
                <CardTitle>{uiText("Transfer To Agent Configuration")}</CardTitle>
                <CardDescription>
                    {uiText("Hands the live call to another agent. The caller stays connected, hears a ringer while the next agent is prepared, and the conversation so far is passed on as a handover note.")}
                </CardDescription>
            </CardHeader>
            <CardContent className="space-y-6">
                <div className="grid gap-2">
                    <Label htmlFor="transfer-agent-name">{uiText("Tool Name")}</Label>
                    <Label className="text-xs text-muted-foreground">
                        {uiText("Also becomes the function name the agent calls. Name it after the destination, e.g. “Transfer to Billing”.")}
                    </Label>
                    <Input
                        id="transfer-agent-name"
                        value={name}
                        onChange={(e) => onNameChange(e.target.value)}
                        placeholder={uiText("e.g., Transfer to Billing")}
                    />
                </div>

                <div className="grid gap-2">
                    <Label htmlFor="transfer-agent-description">{uiText("Description")}</Label>
                    <Label className="text-xs text-muted-foreground">
                        {uiText("This is what the agent decides on. To offer more than one destination, add a second transfer tool with its own description.")}
                    </Label>
                    <Textarea
                        id="transfer-agent-description"
                        value={description}
                        onChange={(e) => onDescriptionChange(e.target.value)}
                        placeholder={uiText("Use when the caller asks about an invoice, a payment or their balance")}
                        rows={3}
                    />
                </div>

                <div className="grid gap-2">
                    <Label htmlFor="transfer-agent-workflow">{uiText("Transfer to agent")}</Label>
                    <Select value={workflowId} onValueChange={onWorkflowIdChange}>
                        <SelectTrigger id="transfer-agent-workflow">
                            <SelectValue
                                placeholder={
                                    workflowsLoading ? uiText("Loading agents…") : uiText("Select an agent")
                                }
                            />
                        </SelectTrigger>
                        <SelectContent>
                            {workflows.map((workflow) => (
                                <SelectItem key={workflow.id} value={String(workflow.id)}>
                                    {workflow.name}
                                </SelectItem>
                            ))}
                        </SelectContent>
                    </Select>
                </div>

                <div className="grid gap-2">
                    <Label htmlFor="transfer-agent-message">{uiText("Handover message")}</Label>
                    <Label className="text-xs text-muted-foreground">
                        {uiText("Spoken in the current agent's own voice, and waited for before the caller is handed over. Leave empty to hand over without saying anything.")}
                    </Label>
                    <Input
                        id="transfer-agent-message"
                        maxLength={500}
                        value={message}
                        onChange={(e) => onMessageChange(e.target.value)}
                        placeholder={uiText("Let me connect you with the right person. One moment please.")}
                    />
                </div>

                <div className="grid gap-2">
                    <Label htmlFor="transfer-agent-greeting-mode">
                        {uiText("When the destination agent picks up")}
                    </Label>
                    <Select
                        value={greetingMode}
                        onValueChange={(value) =>
                            onGreetingModeChange(value as TransferGreetingMode)
                        }
                    >
                        <SelectTrigger id="transfer-agent-greeting-mode">
                            <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                            {GREETING_MODES.map((mode) => (
                                <SelectItem key={mode.value} value={mode.value}>
                                    {mode.label}
                                </SelectItem>
                            ))}
                        </SelectContent>
                    </Select>
                    {selectedMode && (
                        <p className="text-xs text-muted-foreground">{selectedMode.hint}</p>
                    )}
                </div>

                {greetingMode === "introduce_and_continue" && (
                    <div className="grid gap-2">
                        <Label htmlFor="transfer-agent-introduction">{uiText("Introduction")}</Label>
                        <Label className="text-xs text-muted-foreground">
                            {uiText("Spoken in the destination agent's own voice before its first reply. Write it in the language that agent speaks. Supports template variables.")}
                        </Label>
                        <Textarea
                            id="transfer-agent-introduction"
                            maxLength={500}
                            value={introduction}
                            onChange={(e) => onIntroductionChange(e.target.value)}
                            placeholder={uiText("Hi, this is Billing. I have your details from my colleague, so let's carry on.")}
                            rows={2}
                        />
                    </div>
                )}
            </CardContent>
        </Card>
    );
}
