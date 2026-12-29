import { Loader2 } from "lucide-react";

import { uiText } from "@/lib/uiText";
import { cn } from "@/lib/utils";

interface SpinLoaderProps {
    label?: string;
    inline?: boolean;
}

export default function SpinLoader({ label, inline = false }: SpinLoaderProps) {
    return (
        <div
            role="status"
            aria-label={label ?? uiText("Loading")}
            className={cn(
                "flex items-center justify-center text-sm text-muted-foreground",
                inline ? "gap-2 py-3" : "min-h-screen flex-col gap-3",
            )}
        >
            <Loader2 aria-hidden className={cn("motion-safe:animate-spin", inline ? "size-4" : "size-8 text-foreground")} />
            {label && <span>{label}</span>}
        </div>
    );
}
