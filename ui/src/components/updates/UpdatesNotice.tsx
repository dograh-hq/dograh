"use client";

import { ArrowRight, Newspaper, X } from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useState } from "react";
import { toast } from "sonner";

import { productUpdateStatusApiV1UpdatesStatusGet } from "@/client/sdk.gen";
import type { ProductUpdateAcknowledgement, ProductUpdateStatus } from "@/client/types.gen";
import { Button } from "@/components/ui/button";
import { useSidebar } from "@/components/ui/sidebar";
import { useOnboarding } from "@/context/OnboardingContext";
import { useAuth } from "@/lib/auth";
import { uiText } from "@/lib/uiText";
import { cn } from "@/lib/utils";

export function useUpdateStatus(enabled: boolean) {
    const { loading, user } = useAuth();
    const { updatesSeenThrough, updatesDismissedThrough } = useOnboarding();
    const pathname = usePathname();
    const active = enabled && !loading && !!user?.id && pathname !== "/updates" && pathname !== "/after-sign-in";
    const [status, setStatus] = useState<ProductUpdateStatus>();
    // Never show one account's updates to the next.
    const [statusUserId, setStatusUserId] = useState(user?.id);
    if (statusUserId !== user?.id) {
        setStatusUserId(user?.id);
        setStatus(undefined);
    }

    useEffect(() => {
        if (!active) {
            setStatus(undefined);
            return;
        }

        // The app layout survives internal navigation. Refresh on entry and
        // when returning to a tab, without announcing anything during redirects.
        let request: AbortController | undefined;
        const pause = () => {
            request?.abort();
            request = undefined;
            setStatus(current => current && { ...current, notice_count: 0 });
        };
        const refresh = async () => {
            if (document.hidden) return pause();
            // Focus and visibilitychange often fire together.
            if (request) return;
            const controller = new AbortController();
            request = controller;
            try {
                const { data, error } = await productUpdateStatusApiV1UpdatesStatusGet({ signal: controller.signal });
                if (!error && data && !controller.signal.aborted && !document.hidden) setStatus(data);
            } catch {
                // The release feed is optional and must never interrupt work.
            } finally {
                if (request === controller) request = undefined;
            }
        };
        void refresh();
        document.addEventListener("visibilitychange", refresh);
        window.addEventListener("focus", refresh);
        window.addEventListener("blur", pause);
        window.addEventListener("pageshow", refresh);
        return () => {
            request?.abort();
            document.removeEventListener("visibilitychange", refresh);
            window.removeEventListener("focus", refresh);
            window.removeEventListener("blur", pause);
            window.removeEventListener("pageshow", refresh);
        };
    }, [active, user?.id]);

    // Ignore stale status responses after a successful acknowledgement.
    if (!active || !status?.latest_id) return undefined;
    if (status.latest_id <= updatesSeenThrough) return { ...status, new_count: 0, notice_count: 0 };
    if (status.latest_id <= updatesDismissedThrough) return { ...status, notice_count: 0 };
    return status;
}

export function UpdatesNotice({ status }: { status?: ProductUpdateStatus }) {
    const { isMobile, openMobile } = useSidebar();
    if (!status?.latest_id || !status.notice_count || (isMobile && openMobile)) return null;
    return <BatchNotice key={status.latest_id} id={status.latest_id} count={status.notice_count} title={status.latest_title} />;
}

function BatchNotice({ id, count, title }: { id: number; count: number; title?: string | null }) {
    const { state } = useSidebar();
    const { recordProductUpdates } = useOnboarding();
    const [saving, setSaving] = useState(false);

    async function acknowledge(action: ProductUpdateAcknowledgement["action"]) {
        setSaving(true);
        try {
            await recordProductUpdates({ action, through_id: id });
        } catch {
            toast.error(action === "seen" ? uiText("Could not mark updates as seen. Please try again.") : uiText("Could not dismiss updates. Please try again."));
        } finally {
            setSaving(false);
        }
    }

    return (
        <aside
            aria-label={uiText("New product updates")}
            onKeyDown={event => {
                if (event.key === "Escape" && !saving) void acknowledge("dismiss");
            }}
            className={cn(
                "fixed inset-x-3 top-[calc(var(--event-banner-h,0px)+4rem)] z-40 mx-auto max-w-sm rounded-2xl border border-cta/30 bg-popover p-4 text-popover-foreground shadow-xl shadow-black/15",
                "motion-safe:animate-in motion-safe:fade-in motion-safe:slide-in-from-top-3 motion-safe:duration-300 md:motion-safe:slide-in-from-bottom-3",
                "md:top-auto md:right-auto md:bottom-5 md:mx-0 md:w-[22rem] md:transition-[left] md:duration-200",
                state === "collapsed" ? "md:left-[calc(var(--sidebar-width-icon)+2rem)]" : "md:left-[calc(var(--sidebar-width)+1rem)]",
            )}
        >
            <div className="flex items-start gap-3">
                <span className="flex size-9 shrink-0 items-center justify-center rounded-xl bg-cta/15 text-amber-800 dark:text-cta">
                    <Newspaper aria-hidden className="size-[18px]" />
                </span>
                <div role="status" className="min-w-0 flex-1">
                    <p className="text-sm font-semibold">{count} {uiText("new")} {count === 1 ? uiText("update") : uiText("updates")}</p>
                    <p className="mt-1 line-clamp-2 text-sm leading-5 text-muted-foreground [overflow-wrap:anywhere]">{title}</p>
                </div>
                <Button variant="ghost" size="icon" className="-mt-2 -mr-2 size-8 text-muted-foreground" aria-label={uiText("Dismiss updates notice")}
                    disabled={saving} onClick={() => acknowledge("dismiss")}><X /></Button>
            </div>
            <div className="mt-3 flex flex-wrap items-center gap-1.5 min-[380px]:ml-12">
                <Button size="sm" className="bg-cta text-cta-foreground hover:bg-cta/90 max-md:text-[13px]" asChild>
                    <Link href="/updates">{uiText("See what’s new")} <ArrowRight /></Link>
                </Button>
                <Button variant="ghost" size="sm" className="px-2 text-muted-foreground max-md:text-[13px]" disabled={saving} onClick={() => acknowledge("seen")}>{uiText("Mark as seen")}</Button>
            </div>
        </aside>
    );
}
