"""What this installation, and each organization on it, is entitled to use.

Core code asks one question, ``has_feature(organization_id, Feature.X)``, and
never looks at licence keys or billing plans itself:

* The private Dograh Cloud build enables all features for every organization.
  A deployment setting on its own grants no features.
* Self-hosted: features come from the enterprise licence, verified by
  ``api.ee``. Without a licence (or without the ee package) none are on, and
  the product behaves as it did before workspaces existed: one workspace per
  user, who owns it.

A feature being off only blocks *changing* things (inviting, assigning roles,
creating workspaces). Memberships and roles that already exist keep being
honoured, so a lapsed licence never locks anyone out.
"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

from fastapi import HTTPException

from api.constants import DEPLOYMENT_MODE
from api.services.enterprise import enterprise

ERROR_CODE_HEADER = "X-Dograh-Error-Code"


class Feature(str, Enum):
    LIVE_CALLS = "live_calls"
    MULTI_WORKSPACE = "multi_workspace"
    MEMBER_INVITES = "member_invites"
    ROLE_ASSIGNMENT = "role_assignment"
    SSO_OIDC = "sso_oidc"
    AUDIT_LOG = "audit_log"
    CUSTOM_ROLES = "custom_roles"
    CONTACT_HUB = "contact_hub"


FEATURE_LABELS: dict[Feature, str] = {
    Feature.LIVE_CALLS: "Live call monitoring",
    Feature.MULTI_WORKSPACE: "Multiple workspaces",
    Feature.MEMBER_INVITES: "Inviting members",
    Feature.ROLE_ASSIGNMENT: "Member roles",
    Feature.SSO_OIDC: "Single sign-on",
    Feature.AUDIT_LOG: "Audit log",
    Feature.CUSTOM_ROLES: "Custom roles",
    Feature.CONTACT_HUB: "Contact Hub",
}


class LicenseState(str, Enum):
    NONE = "none"  # no licence configured
    ACTIVE = "active"
    EXPIRING = "expiring"  # valid, inside the warning window
    GRACE = "grace"  # expired, still honoured during the grace period
    EXPIRED = "expired"  # past the grace period
    INVALID = "invalid"  # could not be verified


@dataclass(frozen=True)
class LicenseStatus:
    state: LicenseState = LicenseState.NONE
    customer: str | None = None
    # Features named by the licence, whether or not they are currently on.
    licensed_features: frozenset[Feature] = frozenset()
    limits: dict[str, int] = field(default_factory=dict)
    expires_at: datetime | None = None
    grace_ends_at: datetime | None = None
    source: str | None = None  # "env" or "database"
    error: str | None = None

    @property
    def enabled_features(self) -> frozenset[Feature]:
        """Features that are on right now."""
        if self.state in (
            LicenseState.ACTIVE,
            LicenseState.EXPIRING,
            LicenseState.GRACE,
        ):
            return self.licensed_features
        return frozenset()


def is_hosted() -> bool:
    return DEPLOYMENT_MODE != "oss"


async def license_status() -> LicenseStatus:
    """The self-hosted licence status. Always ``NONE`` on hosted."""
    provider = enterprise().license_provider
    if is_hosted() or provider is None:
        return LicenseStatus()
    return await provider.status()


async def enabled_features(organization_id: int | None = None) -> frozenset[Feature]:
    # One policy for every workspace today. Keep the organization argument
    # for callers that already scope feature checks to their workspace.
    if is_hosted():
        return frozenset(Feature) if enterprise().cloud_build else frozenset()
    return (await license_status()).enabled_features


async def has_feature(organization_id: int | None, feature: Feature) -> bool:
    return feature in await enabled_features(organization_id)


def feature_not_licensed(feature: Feature) -> HTTPException:
    if is_hosted():
        return HTTPException(
            status_code=403,
            detail=f"{FEATURE_LABELS[feature]} is unavailable on this deployment.",
            headers={ERROR_CODE_HEADER: "feature_unavailable"},
        )
    return HTTPException(
        status_code=403,
        detail=(
            "A Dograh Enterprise licence is needed for this "
            f"({FEATURE_LABELS[feature].lower()}). "
            "Upgrade this installation to Dograh Enterprise and activate your "
            "licence: https://docs.dograh.com/deployment/enterprise"
        ),
        headers={ERROR_CODE_HEADER: "feature_not_licensed"},
    )


async def require_feature(organization_id: int | None, feature: Feature) -> None:
    """Raise 403 ``feature_not_licensed`` unless the feature is on."""
    if not await has_feature(organization_id, feature):
        raise feature_not_licensed(feature)
