/**
 * Workspace permissions and entitlements, mirroring the backend catalogue in
 * api/services/authz/permissions.py and api/services/entitlements.
 *
 * The UI uses these only to decide what to show. The API enforces them; a
 * hidden button is a convenience, never the guard.
 */
export const Perm = {
    WORKFLOWS_READ: "workflows.read",
    WORKFLOWS_WRITE: "workflows.write",
    WORKFLOWS_PUBLISH: "workflows.publish",
    CALLS_LISTEN: "calls.listen",
    CALLS_TAKEOVER: "calls.takeover",
    CALLS_READ: "calls.read",
    CALLS_CONTENT_READ: "calls.content.read",
    CALLS_CREATE: "calls.create",
    CAMPAIGNS_READ: "campaigns.read",
    CAMPAIGNS_WRITE: "campaigns.write",
    CAMPAIGNS_RUN: "campaigns.run",
    SETTINGS_READ: "settings.read",
    TELEPHONY_MANAGE: "telephony.manage",
    CREDENTIALS_MANAGE: "credentials.manage",
    ORG_MANAGE: "org.manage",
    MEMBERS_READ: "members.read",
    MEMBERS_MANAGE: "members.manage",
    BILLING_READ: "billing.read",
    API_KEYS_MANAGE: "api_keys.manage",
    LICENSE_MANAGE: "license.manage",
    ORG_OWNERSHIP: "org.ownership",
} as const;

export type Permission = (typeof Perm)[keyof typeof Perm];

export const Feature = {
    LIVE_CALLS: "live_calls",
    MULTI_WORKSPACE: "multi_workspace",
    MEMBER_INVITES: "member_invites",
    ROLE_ASSIGNMENT: "role_assignment",
    SSO_OIDC: "sso_oidc",
    AUDIT_LOG: "audit_log",
    CUSTOM_ROLES: "custom_roles",
} as const;

export type FeatureName = (typeof Feature)[keyof typeof Feature];

const ROLE_LABELS: Record<string, string> = {
    owner: "Owner",
    admin: "Admin",
    editor: "Editor",
    analyst: "Analyst",
    viewer: "Viewer",
};

export function roleLabel(role: string): string {
    return Object.hasOwn(ROLE_LABELS, role) ? ROLE_LABELS[role] : role;
}

/** Response header carrying a machine-readable reason for a 403. */
export const ERROR_CODE_HEADER = "X-Dograh-Error-Code";
