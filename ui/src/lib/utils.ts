import { type ClassValue, clsx } from "clsx"
import { twMerge } from "tailwind-merge"

import {
  getAccessContextApiV1UserAccessGet,
  getAuthUserApiV1UserAuthUserGet,
  getWorkflowCountApiV1WorkflowCountGet,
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
