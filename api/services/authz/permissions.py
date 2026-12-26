"""Permission catalogue and built-in workspace roles.

Code checks *permissions*, never role names: a role is only a named bundle of
permissions, so custom roles can be added later without touching call sites.
"""

from enum import Enum


class Perm(str, Enum):
    # Agents (workflows) and the building blocks they reference: folders,
    # tools, knowledge base documents, recordings, TTS cache, embed tokens.
    WORKFLOWS_READ = "workflows.read"
    WORKFLOWS_WRITE = "workflows.write"
    WORKFLOWS_PUBLISH = "workflows.publish"

    # Calls. ``calls.read`` is metadata only (list, status, duration, cost);
    # anything a caller said or that was derived from it needs
    # ``calls.content.read`` (transcripts, recordings, extracted variables,
    # logs). ``calls.create`` covers test calls, text chats and API-initiated
    # calls.
    CALLS_LISTEN = "calls.listen"
    CALLS_TAKEOVER = "calls.takeover"
    CALLS_READ = "calls.read"
    CALLS_CONTENT_READ = "calls.content.read"
    CALLS_CREATE = "calls.create"

    CAMPAIGNS_READ = "campaigns.read"
    CAMPAIGNS_WRITE = "campaigns.write"
    CAMPAIGNS_RUN = "campaigns.run"

    # Workspace configuration. ``settings.read`` lets a member see which
    # telephony numbers, models and credentials exist (secrets stay masked);
    # the ``*.manage`` permissions change them.
    SETTINGS_READ = "settings.read"
    TELEPHONY_MANAGE = "telephony.manage"
    CREDENTIALS_MANAGE = "credentials.manage"
    ORG_MANAGE = "org.manage"

    MEMBERS_READ = "members.read"
    MEMBERS_MANAGE = "members.manage"

    BILLING_READ = "billing.read"
    API_KEYS_MANAGE = "api_keys.manage"
    LICENSE_MANAGE = "license.manage"

    # Held by owners only: transferring ownership and granting the owner role.
    ORG_OWNERSHIP = "org.ownership"


class Role(str, Enum):
    OWNER = "owner"
    ADMIN = "admin"
    EDITOR = "editor"
    ANALYST = "analyst"
    VIEWER = "viewer"


_VIEWER = frozenset(
    {
        Perm.WORKFLOWS_READ,
        Perm.CALLS_READ,
        Perm.CAMPAIGNS_READ,
        Perm.SETTINGS_READ,
        Perm.MEMBERS_READ,
    }
)
_ANALYST = _VIEWER | {Perm.CALLS_CONTENT_READ}
_EDITOR = _ANALYST | {
    Perm.WORKFLOWS_WRITE,
    Perm.WORKFLOWS_PUBLISH,
    Perm.CALLS_CREATE,
    Perm.CAMPAIGNS_WRITE,
    Perm.CAMPAIGNS_RUN,
}
_ADMIN = frozenset(Perm) - {Perm.ORG_OWNERSHIP}
_OWNER = frozenset(Perm)

ROLE_PERMISSIONS: dict[Role, frozenset[Perm]] = {
    Role.OWNER: _OWNER,
    Role.ADMIN: _ADMIN,
    Role.EDITOR: frozenset(_EDITOR),
    Role.ANALYST: frozenset(_ANALYST),
    Role.VIEWER: _VIEWER,
}

ROLE_DESCRIPTIONS: dict[Role, str] = {
    Role.OWNER: "Full access, including transferring ownership.",
    Role.ADMIN: "Full access: members, credentials, telephony and billing.",
    Role.EDITOR: "Build, publish and run agents and campaigns; read calls and transcripts.",
    Role.ANALYST: "Read-only, including transcripts and recordings.",
    Role.VIEWER: "Read-only; cannot open transcripts or recordings.",
}

# Roles from most to least privileged, for display and for "cannot grant a role
# above your own" checks.
ROLE_ORDER: tuple[Role, ...] = (
    Role.OWNER,
    Role.ADMIN,
    Role.EDITOR,
    Role.ANALYST,
    Role.VIEWER,
)


def parse_role(value: str | None) -> Role | None:
    """Return the Role for a stored value, or None if it is not a known role."""
    if value is None:
        return None
    try:
        return Role(value)
    except ValueError:
        return None


def permissions_for_role(role: str | Role | None) -> frozenset[Perm]:
    """Permissions granted by a role. An unknown role grants nothing."""
    parsed = role if isinstance(role, Role) else parse_role(role)
    if parsed is None:
        return frozenset()
    return ROLE_PERMISSIONS[parsed]


def can_grant_role(actor_permissions: frozenset[Perm], target: Role) -> bool:
    """Whether someone holding ``actor_permissions`` may give out ``target``.

    Nobody can hand out permissions they do not hold themselves, which also
    means only an owner can create another owner.
    """
    return ROLE_PERMISSIONS[target] <= actor_permissions
