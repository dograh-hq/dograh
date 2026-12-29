"use client";

import { useId } from "react";

import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { uiText } from "@/lib/uiText";

interface VersionMetadataFieldsProps {
    versionName: string;
    description: string;
    onVersionNameChange: (value: string) => void;
    onDescriptionChange: (value: string) => void;
    disabled: boolean;
}

export function VersionMetadataFields({ versionName, description, onVersionNameChange, onDescriptionChange, disabled }: VersionMetadataFieldsProps) {
    const id = useId();

    return (
        <>
            <div className="space-y-1.5">
                <Label htmlFor={`${id}-name`} className="text-xs">
                    {uiText("Version name")} <span className="font-normal text-muted-foreground">{uiText("(optional)")}</span>
                </Label>
                <Input
                    id={`${id}-name`}
                    value={versionName}
                    onChange={(event) => onVersionNameChange(event.target.value)}
                    placeholder={uiText("e.g. Improved greeting")}
                    maxLength={100}
                    disabled={disabled}
                    className="h-8"
                />
            </div>
            <div className="space-y-1.5">
                <Label htmlFor={`${id}-description`} className="text-xs">
                    {uiText("Change description")} <span className="font-normal text-muted-foreground">{uiText("(optional)")}</span>
                </Label>
                <Textarea
                    id={`${id}-description`}
                    value={description}
                    onChange={(event) => onDescriptionChange(event.target.value)}
                    placeholder={uiText("What changed?")}
                    maxLength={500}
                    rows={2}
                    disabled={disabled}
                    aria-describedby={`${id}-count`}
                    className="min-h-16 max-h-28 resize-none"
                />
                <p id={`${id}-count`} className="text-right text-xs text-muted-foreground">{description.length}/500</p>
            </div>
        </>
    );
}
