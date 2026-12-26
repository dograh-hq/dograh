import { type ClassValue, clsx } from "clsx"
import { twMerge } from "tailwind-merge"

import {
  getAccessContextApiV1UserAccessGet,
  getAuthUserApiV1UserAuthUserGet,
  getWorkflowCountApiV1WorkflowCountGet,
  impersonateApiV1SuperuserImpersonatePost,
} from "@/client/sdk.gen";
import { Perm } from "@/lib/access/permissions";
import { detailFromError } from "@/lib/apiError";

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs))
}

export function getRandomId() {
  return Math.floor(Math.random() * 10_000);
}

export function getNextNodeId(existingNodes: { id: string }[]): string {
  const numericIds = existingNodes
    .map(node => parseInt(node.id, 10))
    .filter(id => !isNaN(id));

  const maxId = numericIds.length > 0 ? Math.max(...numericIds) : 0;
  return String(maxId + 1);
}

export function debounce<T extends (...args: unknown[]) => unknown>(func: T, wait: number): (...args: Parameters<T>) => void {
  let timeout: NodeJS.Timeout | null = null;

  return function (...args: Parameters<T>) {
    if (timeout) {
      clearTimeout(timeout);
    }

    timeout = setTimeout(() => {
      func(...args);
    }, wait);
  };
}

/**
 * Where `/` and `/after-sign-in` send a signed-in user.
 *
 * Decided by Dograh alone (the superuser flag and the user's role in the
 * selected workspace), never by permissions the auth provider keeps on its
 * own teams.
 */
export async function getRedirectUrl(token: string): Promise<string> {
  const headers = { Authorization: `Bearer ${token}` };

  const authUser = await getAuthUserApiV1UserAuthUserGet({ headers });
  if (authUser.data?.is_superuser) {
    return "/superadmin";
  }

  try {
    return await landingPageForRole(headers);
  } catch (error) {
    // Every built-in role can read agents, so the agent list is the safest
    // guess when the role or the agent count is unknown.
    console.error("[getRedirectUrl] Could not choose a landing page:", error);
    return "/workflow";
  }
}

async function landingPageForRole(headers: { Authorization: string }): Promise<string> {
  const access = await getAccessContextApiV1UserAccessGet({ headers });
  if (!access.data) {
    throw new Error(detailFromError(access.error, "Could not load access context"));
  }
  const permissions = access.data.permissions ?? [];
  // No workspace selected, or a role that cannot see agents: the workspace
  // page is where they can pick, create or leave one.
  if (!access.data.workspace || !permissions.includes(Perm.WORKFLOWS_READ)) {
    return "/workspace";
  }
  if (!permissions.includes(Perm.WORKFLOWS_WRITE)) {
    return "/workflow";
  }

  const count = await getWorkflowCountApiV1WorkflowCountGet({ headers });
  if (!count.data) {
    throw new Error(detailFromError(count.error, "Could not count agents"));
  }
  return count.data.active > 0 ? "/workflow" : "/workflow/create";
}


/**
 * Centralised impersonation logic to avoid code duplication between pages.
 *
 * It performs the super-admin impersonate request, sends the Stack tokens to
 * the target-domain helper route, and optionally redirects the browser to the
 * supplied path.
 */
export async function impersonateAsSuperadmin(params: {
  accessToken: string;
  userId?: number;
  providerUserId?: string;
  email?: string;
  redirectPath?: string;
  /** Destination deployment. Must use the same Stack Auth project as the admin. */
  appUrl?: string;
  /**
   * If true the browser opens the impersonated session in a **new tab**
   * (via `window.open`). Defaults to `false` which navigates in the current tab.
   */
  openInNewTab?: boolean;
}): Promise<void> {
  const {
    accessToken: adminAccessToken,
    userId,
    providerUserId,
    email,
    redirectPath,
    appUrl,
    openInNewTab = false,
  } = params;
  const targetWindow = openInNewTab ? window.open('', '_blank') : null;
  if (targetWindow) {
    targetWindow.opener = null;
  }
  if (openInNewTab && !targetWindow) {
    throw new Error('Unable to open impersonation tab. Please allow pop-ups and try again.');
  }

  // Build request body depending on which identifier we have.
  const body: Record<string, unknown> = {};
  if (userId !== undefined) {
    body.user_id = userId;
  }
  if (providerUserId !== undefined) {
    body.provider_user_id = providerUserId;
  }
  if (email !== undefined) {
    body.email = email;
  }

  if (Object.keys(body).length === 0) {
    targetWindow?.close();
    throw new Error('Either userId, providerUserId, or email must be provided');
  }

  let resp: Awaited<ReturnType<typeof impersonateApiV1SuperuserImpersonatePost>>;
  try {
    resp = await impersonateApiV1SuperuserImpersonatePost({
      body,
      headers: {
        Authorization: `Bearer ${adminAccessToken}`,
      },
    });
  } catch (error) {
    targetWindow?.close();
    throw error;
  }

  if (resp.error) {
    targetWindow?.close();
    throw new Error(detailFromError(resp.error, 'Failed to impersonate user'));
  }

  const refreshToken = resp.data?.refresh_token;
  if (!refreshToken) {
    targetWindow?.close();
    throw new Error('No refresh token returned from impersonate');
  }

  // ---------------------------------------------------------------------------------
  // Instead of setting the cookie here (which would also affect the superadmin
  // sub-domain), redirect the browser to the dedicated impersonation helper route
  // (served from the target sub-domain, e.g. app.dograh.com). The route will set the
  // cookie for the *current* sub-domain only and then forward the user to the final
  // destination.
  // ---------------------------------------------------------------------------------

  // An explicitly selected deployment takes priority over NEXT_PUBLIC_APP_URL.
  // Preserve the current origin fallback for local and staging deployments.
  const appBaseUrl = appUrl || process.env.NEXT_PUBLIC_APP_URL || window.location.origin;

  const finalRedirect = redirectPath ?? '/workflow';

  // Build the redirect URL to the helper route, passing along the refresh token and
  // the final destination.
  const impersonateUrl = new URL('/impersonate', appBaseUrl);
  impersonateUrl.searchParams.set('refresh_token', refreshToken);
  impersonateUrl.searchParams.set('redirect_path', finalRedirect);

  if (openInNewTab) {
    if (!targetWindow) {
      throw new Error('Unable to open impersonation tab. Please allow pop-ups and try again.');
    }
    targetWindow.location.href = impersonateUrl.toString();
  } else {
    window.location.href = impersonateUrl.toString();
  }
}
