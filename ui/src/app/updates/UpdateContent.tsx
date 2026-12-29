import { ArrowUpRight, Play } from "lucide-react";
import { useId } from "react";

import type { ProductUpdate } from "@/client/types.gen";
import { BrandLogo } from "@/components/BrandLogo";
import { ENTERPRISE_UPGRADE_DOC_URL } from "@/constants/documentation";
import { uiText } from "@/lib/uiText";
import { cn } from "@/lib/utils";

const categoryStyles = {
    Feature: "bg-emerald-500/10 text-emerald-800 dark:text-emerald-300",
    Improvement: "bg-sky-500/10 text-sky-800 dark:text-sky-300",
    Fix: "bg-violet-500/10 text-violet-800 dark:text-violet-300",
};

// A local poster keeps the whole archive free of third-party requests until play.
function VideoPoster({ title, play }: { title: string; play: () => void }) {
    const id = useId();
    return (
        <button type="button" onClick={play} aria-label={`Play video: ${title}`}
            className="group relative grid aspect-video w-full cursor-pointer place-items-center overflow-hidden rounded-xl bg-[#170e15] text-white focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-cta">
            <svg aria-hidden viewBox="0 0 640 360" className="absolute inset-0 h-full w-full">
                <defs>
                    <radialGradient id={id + "light"} cx="0.7" cy="0.65" r="0.7">
                        <stop stopColor="#973526" />
                        <stop offset="0.52" stopColor="#4a1e23" />
                        <stop offset="1" stopColor="#1b1119" />
                    </radialGradient>
                    <linearGradient id={id + "wave"}>
                        <stop stopColor="#fb5d64" />
                        <stop offset="0.44" stopColor="#ffae57" />
                        <stop offset="0.73" stopColor="#ffe1a5" />
                        <stop offset="1" stopColor="#ff8745" />
                    </linearGradient>
                    <pattern id={id + "dots"} width="12" height="12" patternUnits="userSpaceOnUse">
                        <circle cx="6" cy="6" r=".7" fill="white" opacity=".16" />
                    </pattern>
                </defs>
                <rect width="640" height="360" fill={`url(#${id}light)`} />
                <rect width="640" height="360" fill={`url(#${id}dots)`} />
                <g fill="none" stroke={`url(#${id}wave)`} strokeWidth="1">
                    {Array.from({ length: 38 }, (_, i) => (
                        <path key={i} opacity={0.25 + i * 0.012}
                            d={`M-20 ${148 + i * 2} C105 ${395 - i * 6},150 ${-130 + i * 10},320 180 S505 ${-100 + i * 13},660 ${149 + i * 2}`} />
                    ))}
                </g>
            </svg>
            <span className="absolute left-[5%] top-[8%]"><BrandLogo inverse className="h-4 sm:h-5" /></span>
            <span className="relative grid size-14 place-items-center rounded-full bg-white text-neutral-950 shadow-xl motion-safe:transition-transform group-hover:scale-105 sm:size-16">
                <Play className="ml-1 size-6 fill-current" aria-hidden />
            </span>
            <span className="absolute bottom-[8%] left-[5%] text-xs font-medium tracking-wide sm:text-sm">{uiText("Watch demo")}</span>
        </button>
    );
}

export function UpdateContent({ post, playing, onPlay, isNew, actions }: {
    post: Omit<ProductUpdate, "id" | "published_at">;
    playing: boolean;
    onPlay: () => void;
    isNew?: boolean;
    actions?: React.ReactNode;
}) {
    return (
        <div className="min-w-0">
            <div className="mb-3 flex flex-wrap items-center gap-2">
                <span className={cn("rounded-md px-2 py-1 text-xs font-medium", categoryStyles[post.category])}>{post.category}</span>
                {post.locked && <span className="rounded-md border px-2 py-1 text-xs font-medium">{uiText("Enterprise")}</span>}
                {isNew && <span className="text-xs font-semibold text-amber-700 dark:text-cta">{uiText("New")}</span>}
                {actions && <div className="ml-auto flex items-center gap-2">{actions}</div>}
            </div>
            {(actions || isNew === undefined) && (
                <p className="mb-2 text-xs text-muted-foreground">
                    {post.audience === "cloud" ? "Dograh Cloud" : post.audience === "self_hosted" ? uiText("Self-hosted") : uiText("All deployments")}
                    {post.min_version && ` · v${post.min_version}+`}
                    {post.required_feature && ` · ${post.required_feature.replaceAll("_", " ")}`}
                    {post.notify === false && " · Feed only"}
                </p>
            )}
            <h2 className="text-balance text-xl font-semibold tracking-tight [overflow-wrap:anywhere] sm:text-2xl">{post.title}</h2>
            <p className="mt-2 whitespace-pre-wrap text-[15px] leading-6 text-foreground/75 [overflow-wrap:anywhere]">{post.body}</p>
            {post.youtube_id && (
                <div className="mt-5">
                    {playing ? (
                        <iframe className="aspect-video min-h-[200px] w-full rounded-xl bg-black"
                            src={`https://www.youtube-nocookie.com/embed/${post.youtube_id}?autoplay=1&playsinline=1`}
                            title={post.title} referrerPolicy="strict-origin-when-cross-origin"
                            allow="autoplay; encrypted-media; picture-in-picture" allowFullScreen />
                    ) : <VideoPoster title={post.title} play={onPlay} />}
                </div>
            )}
            <div className="mt-4 flex flex-wrap items-center gap-x-5 gap-y-2 text-sm font-medium empty:hidden">
                {post.locked && <a className="inline-flex items-center gap-1 underline-offset-4 hover:underline" href={ENTERPRISE_UPGRADE_DOC_URL} target="_blank" rel="noopener noreferrer">
                    {uiText("Learn about Enterprise")} <ArrowUpRight className="size-4" aria-hidden />
                </a>}
                {post.docs_url && !(post.locked && post.docs_url === ENTERPRISE_UPGRADE_DOC_URL) && <a className="inline-flex items-center gap-1 underline-offset-4 hover:underline" href={post.docs_url} target="_blank" rel="noopener noreferrer">
                    {uiText("Read the guide")} <ArrowUpRight className="size-4" aria-hidden />
                </a>}
                {playing && post.youtube_id && <a className="inline-flex items-center gap-1 text-muted-foreground underline-offset-4 hover:underline" href={`https://www.youtube.com/watch?v=${post.youtube_id}`} target="_blank" rel="noopener noreferrer">
                    {uiText("Open on YouTube")} <ArrowUpRight className="size-4" aria-hidden />
                </a>}
            </div>
        </div>
    );
}
