"use client";

import Link from "next/link";

import { Button } from "@/components/ui/button";
import { useAuth } from "@/lib/auth";
import { uiText } from "@/lib/uiText";

/** Shown instead of a page when the signed-in user has no workspace selected. */
export function NoWorkspace() {
  const { logout } = useAuth();
  return (
    <div className="flex min-h-[60vh] items-center justify-center p-6">
      <div className="max-w-md space-y-4 text-center">
        <h1 className="text-2xl font-semibold">{uiText("No workspace is open")}</h1>
        <p className="text-muted-foreground">
          {uiText("The workspace you were using is no longer available to you. Open Workspaces to pick another one, or ask a workspace admin for an invitation link.")}
        </p>
        <Button asChild><Link href="/workspace">{uiText("Workspaces")}</Link></Button>
        <Button variant="outline" onClick={() => logout()}>
          {uiText("Sign out")}
        </Button>
      </div>
    </div>
  );
}
