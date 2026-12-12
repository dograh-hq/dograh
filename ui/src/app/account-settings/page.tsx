"use client";

import Link from "next/link";
import { useEffect, useState } from "react";

import { PageLayout, PageSection } from "@/components/layout/PageLayout";
import { Button } from "@/components/ui/button";
import { useAuth } from "@/lib/auth";
import { accountProfile } from "@/lib/auth/profile";

export default function AccountSettingsPage() {
  const { user, loading, redirectToLogin, logout } = useAuth();
  const [verification, setVerification] = useState<"idle" | "sending" | "sent" | "error">("idle");

  useEffect(() => {
    if (!loading && !user) redirectToLogin();
  }, [loading, user, redirectToLogin]);

  if (!user) return null;
  const { name, email } = accountProfile(user);
  const unverified = "primaryEmailVerified" in user && email && !user.primaryEmailVerified;

  async function verifyEmail() {
    if (!user || !("listContactChannels" in user)) return;
    setVerification("sending");
    try {
      const channels = await user.listContactChannels();
      const primary = channels.find(channel => channel.isPrimary && channel.type === "email");
      if (!primary) throw new Error("Missing primary email");
      await primary.sendVerificationEmail();
      setVerification("sent");
    } catch {
      setVerification("error");
    }
  }

  return <PageLayout title="Account settings" width="narrow">
    <PageSection title="Profile">
      <dl className="space-y-4 text-sm">
        {name && <div><dt className="text-muted-foreground">Name</dt><dd>{name}</dd></div>}
        <div><dt className="text-muted-foreground">Email</dt><dd className="break-all">{email || "No email address"}</dd></div>
      </dl>
      {unverified && <div className="space-y-2">
        <Button variant="outline" disabled={verification === "sending" || verification === "sent"} onClick={verifyEmail}>
          {verification === "sending" ? "Sending…" : "Send verification email"}
        </Button>
        {verification === "sent" && <p role="status">Check your inbox for the verification link.</p>}
        {verification === "error" && <p role="alert">Could not send the verification email. Please try again.</p>}
      </div>}
    </PageSection>
    <div className="flex flex-wrap gap-3">
      <Button variant="outline" asChild><Link href="/workspace">Manage workspaces</Link></Button>
      <Button variant="ghost" onClick={() => void logout()}>Sign out</Button>
    </div>
  </PageLayout>;
}
