"use client";

import type { CurrentUser } from "@stackframe/stack";
import { useState } from "react";

import { Button } from "@/components/ui/button";

export function VerifyEmail({ user }: { user: CurrentUser }) {
    const [state, setState] = useState<"idle" | "sending" | "sent" | "error">("idle");

    async function send() {
        setState("sending");
        try {
            const channels = await user.listContactChannels();
            const primary = channels.find(channel => channel.isPrimary && channel.type === "email");
            if (!primary) throw new Error("Missing primary email");
            await primary.sendVerificationEmail();
            setState("sent");
        } catch {
            setState("error");
        }
    }

    if (!user.primaryEmail) {
        return <p role="alert">Sign in with an account that has an email address.</p>;
    }

    return <div className="space-y-3 text-sm">
        {state === "sent" && (
            <p role="status">Check {user.primaryEmail} for the verification link. After verifying, refresh this page to continue.</p>
        )}
        <Button type="button" variant={state === "sent" ? "outline" : "default"} className="w-full" disabled={state === "sending"} onClick={send}>
            {state === "sending" ? "Sending…" : state === "sent" ? "Send it again" : "Send verification email"}
        </Button>
        {state === "error" && <p role="alert" className="text-destructive">Could not send the verification email. Please try again.</p>}
    </div>;
}
