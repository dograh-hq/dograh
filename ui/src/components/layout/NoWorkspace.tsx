"use client";

import Link from "next/link";

import { Button } from "@/components/ui/button";
import { useAuth } from "@/lib/auth";

/** Shown instead of a page when the signed-in user belongs to no workspace. */
export function NoWorkspace() {
  const { logout } = useAuth();
  return (
    <div className="flex min-h-[60vh] items-center justify-center p-6">
      <div className="max-w-md space-y-4 text-center">
        <h1 className="text-2xl font-semibold">You are not in a workspace</h1>
        <p className="text-muted-foreground">
          You no longer belong to any workspace on this installation. Ask a
          workspace admin for an invitation link, then open it to join.
        </p>
        <Button asChild><Link href="/workspace">Workspaces</Link></Button>
        <Button variant="outline" onClick={() => logout()}>
          Sign out
        </Button>
      </div>
    </div>
  );
}
