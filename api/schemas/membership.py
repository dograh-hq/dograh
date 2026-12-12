from datetime import datetime

from pydantic import BaseModel, EmailStr, Field, field_validator

from api.schemas.auth import UserResponse


class WorkspaceSummary(BaseModel):
    id: int
    stack_team_id: str | None = None
    name: str
    role: str


class LicenseSummary(BaseModel):
    state: str
    expires_at: datetime | None = None
    grace_ends_at: datetime | None = None


class AccessContextResponse(BaseModel):
    """Everything the UI needs to decide what to show the signed-in user."""

    user_id: int
    email: str | None = None
    auth_provider: str
    deployment_mode: str
    # The selected workspace, or null when the user belongs to none.
    workspace: WorkspaceSummary | None = None
    permissions: list[str] = Field(default_factory=list)
    workspaces: list[WorkspaceSummary] = Field(default_factory=list)
    # Entitlements that are on for the selected workspace.
    features: list[str] = Field(default_factory=list)
    # False when the auth provider (Stack) owns invitations and switching.
    manages_membership: bool
    license: LicenseSummary | None = None


class RoleInfo(BaseModel):
    role: str
    description: str
    permissions: list[str]
    # Whether the caller may give this role to someone.
    assignable: bool


class MemberResponse(BaseModel):
    user_id: int
    display_name: str | None = None
    email: str | None = None
    role: str
    joined_at: datetime | None = None
    is_you: bool = False


class MembersResponse(BaseModel):
    members: list[MemberResponse]


class SwitchWorkspaceRequest(BaseModel):
    organization_id: int


class UpdateWorkspaceRequest(BaseModel):
    name: str | None = None
    default_member_role: str | None = None


class WorkspaceProfileResponse(BaseModel):
    id: int
    name: str
    default_member_role: str


class CreateWorkspaceRequest(BaseModel):
    name: str


class UpdateMemberRoleRequest(BaseModel):
    role: str


class CreateInvitationRequest(BaseModel):
    email: EmailStr
    role: str


class InvitationResponse(BaseModel):
    id: int
    email: str
    role: str
    created_at: datetime
    expires_at: datetime
    invited_by_email: str | None = None


class CreatedInvitationResponse(InvitationResponse):
    # Shown once, when the invitation is created. Only its hash is stored.
    token: str
    # Path of the page that accepts the invitation, relative to the UI origin.
    accept_path: str


class InvitationsResponse(BaseModel):
    invitations: list[InvitationResponse]


class InvitationLookupResponse(BaseModel):
    workspace_name: str
    email: str
    role: str
    invited_by_email: str | None = None
    # Whether an account already exists for the invited email.
    account_exists: bool


class AcceptInvitationRequest(BaseModel):
    token: str


class InvitationSignupRequest(BaseModel):
    token: str
    password: str
    name: str | None = None

    @field_validator("password")
    @classmethod
    def password_min_length(cls, v: str) -> str:
        if len(v) < 8:
            raise ValueError("Password must be at least 8 characters")
        return v


class InvitationSignupResponse(BaseModel):
    token: str
    user: UserResponse


class LicenseStatusResponse(BaseModel):
    activation_contact_email: str | None = None
    state: str
    customer: str | None = None
    features: list[str] = Field(default_factory=list)
    limits: dict[str, int] = Field(default_factory=dict)
    expires_at: datetime | None = None
    grace_ends_at: datetime | None = None
    source: str | None = None
    error: str | None = None
    # Whether the caller may add or remove the licence key.
    can_manage: bool = False
    # True when the key comes from the environment and cannot be changed here.
    managed_by_environment: bool = False


class SetLicenseRequest(BaseModel):
    key: str
