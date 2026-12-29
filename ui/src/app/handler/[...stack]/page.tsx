import { StackHandler, StackTheme } from "@stackframe/stack";
import { redirect } from "next/navigation";

import { AuthEnterpriseCTA } from "@/components/auth/AuthEnterpriseCTA";
import { AuthShell } from "@/components/auth/AuthShell";
import { getAuthProvider } from "@/lib/auth/config";
import { uiText } from "@/lib/uiText";

import { BackButton } from "./BackButton";
import { stackAuthDarkTheme } from "./stack-theme";

// Stack Auth serves every auth page from this one catch-all. We give the brand
// split-screen shell to the user-facing FORM routes and render only the wide /
// interstitial "machine" routes full-page. This is a BLOCKLIST, not an allowlist, so
// new or aliased form routes — Stack's `log-in`/`register` aliases, case/dash
// variants, email-verification, mfa, team-invitation — get the shell by default.
// Matching is normalized (lowercase, dashes stripped) to mirror Stack's own
// case- and dash-insensitive route resolution.
const FULL_PAGE_ROUTES = new Set([
  "oauthcallback",
  "magiclinkcallback",
  "signout",
  "error",
]);

export default async function Handler(props: { params: Promise<{ stack: string[] }> }) {
  const segment = (await props.params).stack[0] ?? "";
  const normalizedSegment = segment.toLowerCase().replace(/-/g, "");
  if (normalizedSegment === "accountsettings") redirect("/account-settings");

  const authProvider = await getAuthProvider();

  if (authProvider === "local") {
    return (
      <AuthShell enterpriseSlot={<AuthEnterpriseCTA />}>
        <div className="space-y-2 text-center text-zinc-200">
          <h1 className="text-xl font-semibold">{uiText("Local Auth Mode")}</h1>
          <p className="text-sm text-muted-foreground">
            {uiText("Stack Auth handler is disabled when using local authentication.")}
          </p>
        </div>
      </AuthShell>
    );
  }

  // Lazily import the real StackServerApp only when needed
  const { getStackServerApp } = await import("@/lib/auth/server");
  const app = await getStackServerApp();

  const isAuthForm = segment !== "" && !FULL_PAGE_ROUTES.has(normalizedSegment);
  const showBackButton = !new Set(["signin", "login"]).has(normalizedSegment);

  const handler = (
    <StackTheme theme={stackAuthDarkTheme}>
      <StackHandler fullPage={!isAuthForm} app={app!} routeProps={props} />
    </StackTheme>
  );

  if (isAuthForm) {
    return (
      <AuthShell enterpriseSlot={<AuthEnterpriseCTA />}>
        {showBackButton && <BackButton />}
        {handler}
      </AuthShell>
    );
  }

  // Machine routes render full-page (Stack's own layout).
  return handler;
}
