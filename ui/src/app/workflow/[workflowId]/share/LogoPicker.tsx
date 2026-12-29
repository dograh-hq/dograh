import Image from "next/image";
import { useEffect, useRef, useState } from "react";

import { getShareLogoApiV1WorkflowWorkflowIdShareLinksLogosLogoIdGet as getLogo } from "@/client/sdk.gen";
import { Button } from "@/components/ui/button";
import { uiText } from "@/lib/uiText";

export type Logo = File | string | null;

export function LogoPicker({ workflowId, logo, onChange, busy }: {
    workflowId: number;
    logo: Logo;
    onChange: (logo: Logo) => void;
    busy: boolean;
}) {
    const input = useRef<HTMLInputElement>(null);
    const [preview, setPreview] = useState("");
    const [error, setError] = useState("");

    useEffect(() => {
        setPreview("");
        setError("");
        if (!logo) return;
        if (logo instanceof File) {
            const url = URL.createObjectURL(logo);
            setPreview(url);
            return () => URL.revokeObjectURL(url);
        }
        const controller = new AbortController();
        const { signal } = controller;
        getLogo({ path: { workflow_id: workflowId, logo_id: logo }, signal, cache: "no-store" })
            .then(({ data, error }) => {
                if (signal.aborted) return;
                if (error || !data) setError(uiText("Couldn’t load the saved logo."));
                else setPreview(data);
            })
            .catch(() => {
                if (!signal.aborted) setError(uiText("Couldn’t load the saved logo."));
            });
        return () => controller.abort();
    }, [logo, workflowId]);

    function select(file?: File) {
        if (!file) return;
        if (!["image/png", "image/jpeg", "image/webp"].includes(file.type)) {
            return setError(uiText("Choose a PNG, JPEG or WebP image."));
        }
        if (file.size > 2 * 1024 * 1024) return setError(uiText("Choose a logo up to 2 MB."));
        onChange(file);
    }

    return (
        <div className="flex items-center gap-3">
            <Image
                src={preview || "/dograh-mark.png"}
                alt={preview ? uiText("Logo preview") : uiText("Default Dograh logo")}
                width={64}
                height={64}
                unoptimized
                className="size-16 shrink-0 rounded-xl border bg-slate-100 object-contain p-2"
            />
            <div className="min-w-0 space-y-1.5">
                <input
                    type="file"
                    hidden
                    ref={input}
                    aria-label={uiText("Logo file")}
                    disabled={busy}
                    accept="image/png,image/jpeg,image/webp"
                    onChange={(event) => {
                        select(event.target.files?.[0]);
                        event.target.value = "";
                    }}
                />
                <div className="flex flex-wrap gap-1">
                    <Button type="button" variant="outline" size="sm" disabled={busy} onClick={() => input.current?.click()}>
                        {logo ? uiText("Replace logo") : uiText("Upload logo")}
                    </Button>
                    {logo && (
                        <Button type="button" variant="ghost" size="sm" disabled={busy} onClick={() => onChange(null)}>
                            {uiText("Remove logo")}
                        </Button>
                    )}
                </div>
                {logo instanceof File && <p className="truncate text-xs" title={logo.name}>{logo.name}</p>}
                {error ? (
                    <p role="alert" className="text-xs text-destructive">{error}</p>
                ) : (
                    <p className="text-xs text-muted-foreground">{uiText("Optional · PNG, JPEG or WebP up to 2 MB")}</p>
                )}
            </div>
        </div>
    );
}
