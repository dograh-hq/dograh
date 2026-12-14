"use client";

export function reloadApp() {
  window.location.reload();
}

/**
 * Leave the current page and load the app from its home route.
 *
 * Used after the selected workspace changes: the page being viewed (an agent,
 * a campaign) may not exist in the new workspace, so reloading in place could
 * land on a "not found".
 */
export function restartApp() {
  // Replace, so Back does not reopen the old page under the new workspace.
  window.location.replace("/");
}
