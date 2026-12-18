'use client';

import { useEffect, useRef, useState } from 'react';

// Starter prompts shown as an animated placeholder for a brand-new agent.
// Ordered to span the top measured use-cases (inbound reception, outbound sales,
// a vertical) so the box signals the builder's range without cluttering the UI
// with template chips.
export const BUILDER_STARTERS = [
    'Receptionist for my clinic — book appointments, answer FAQs, and transfer to staff.',
    'Outbound sales — call new leads, qualify on budget and timeline, and book a demo.',
    'Restaurant host — take table reservations and answer questions about the menu.',
];

const CYCLES = 2;
const holdFor = (text: string) => Math.min(7000, 2500 + 30 * text.length); // length-scaled dwell, readable

type Props = { examples: string[]; active: boolean };

/**
 * Animated "typewriter" placeholder: types each example, holds it long enough to
 * read, deletes it, moves on — for CYCLES passes, then settles on one static
 * example. Pauses while the tab is hidden; respects reduce-motion (a single
 * static example, no animation). Rendered as an aria-hidden overlay mirroring the
 * textarea's text metrics — the textarea's own caret provides the cursor, so we
 * draw none here. The parent shows this only while the box is empty and the user
 * hasn't typed, so it never fights real input.
 */
export function BuilderPromptPlaceholder({ examples, active }: Props) {
    const [text, setText] = useState('');
    const staticPick = useRef(examples[Math.floor(Math.random() * examples.length)]);

    useEffect(() => {
        if (!active) { setText(''); return; }
        if (window.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches) {
            setText(staticPick.current);
            return;
        }

        let idx = 0, char = 0, shows = 0;
        let phase: 'type' | 'delete' = 'type';
        let cancelled = false, settled = false;
        let timer: ReturnType<typeof setTimeout> | null = null;
        const clear = () => { if (timer) { clearTimeout(timer); timer = null; } };

        const step = () => {
            if (cancelled || settled || document.hidden) return;
            const full = examples[idx];
            if (phase === 'type') {
                char += 1;
                setText(full.slice(0, char));
                if (char >= full.length) {
                    shows += 1;
                    if (shows >= examples.length * CYCLES) {
                        timer = setTimeout(() => { if (!cancelled) { settled = true; setText(staticPick.current); } }, holdFor(full));
                        return;
                    }
                    phase = 'delete';
                    timer = setTimeout(step, holdFor(full));
                    return;
                }
                timer = setTimeout(step, 36 + Math.random() * 30);
            } else {
                char = Math.max(0, char - 2);
                setText(full.slice(0, char));
                if (char <= 0) {
                    idx = (idx + 1) % examples.length;
                    phase = 'type';
                    timer = setTimeout(step, 320);
                    return;
                }
                timer = setTimeout(step, 15);
            }
        };

        const onVisibility = () => { if (settled) return; clear(); if (!document.hidden) step(); };
        document.addEventListener('visibilitychange', onVisibility);
        step();
        return () => { cancelled = true; clear(); document.removeEventListener('visibilitychange', onVisibility); };
    }, [active, examples]);

    if (!active || !text) return null;
    return (
        <div
            aria-hidden
            className="pointer-events-none absolute inset-0 whitespace-pre-wrap px-3 py-2 text-base text-muted-foreground md:text-sm"
        >
            {text}
        </div>
    );
}
