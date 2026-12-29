'use client';

import { Bot, ChevronDown, LayoutTemplate, Loader2, PlusIcon } from 'lucide-react';
import { useRouter } from 'next/navigation';

import { Button } from "@/components/ui/button";
import {
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { uiText } from "@/lib/uiText";

import { useCreateBlankWorkflow } from './useCreateBlankWorkflow';

export function CreateWorkflowButton() {
    const router = useRouter();
    const { createBlankWorkflow, pendingLabel, ready } = useCreateBlankWorkflow();

    const handleAgentBuilder = () => {
        router.push('/workflow/create');
    };

    return (
        <DropdownMenu>
            <DropdownMenuTrigger asChild>
                <Button disabled={Boolean(pendingLabel)}>
                    {pendingLabel ? <Loader2 className="w-4 h-4 motion-safe:animate-spin" /> : <PlusIcon className="w-4 h-4" />}
                    <span aria-live="polite">{pendingLabel ?? uiText("Create Agent")}</span>
                    {!pendingLabel && <ChevronDown className="w-4 h-4" />}
                </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
                <DropdownMenuItem onClick={handleAgentBuilder} className="cursor-pointer">
                    <Bot className="w-4 h-4 mr-2" />
                    <div>
                        <div className="font-medium">{uiText("Use Agent Builder")}</div>
                        <div className="text-xs text-muted-foreground">{uiText("AI generates a workflow from your description")}</div>
                    </div>
                </DropdownMenuItem>
                <DropdownMenuItem onSelect={() => void createBlankWorkflow()} disabled={Boolean(pendingLabel) || !ready} className="cursor-pointer">
                    <LayoutTemplate className="w-4 h-4 mr-2" />
                    <div>
                        <div className="font-medium">{uiText("Blank Canvas")}</div>
                        <div className="text-xs text-muted-foreground">{uiText("Start from scratch with an empty workflow")}</div>
                    </div>
                </DropdownMenuItem>
            </DropdownMenuContent>
        </DropdownMenu>
    );
}
