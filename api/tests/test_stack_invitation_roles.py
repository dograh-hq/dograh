"""Role resolution when Stack reports a team member before Dograh accepts."""

from datetime import UTC, datetime, timedelta


async def test_stack_fallback_is_scoped_and_recovers_after_verified_acceptance(
    db_session,
):
    db = db_session
    owner, _ = await db.get_or_create_user_by_provider_id("owner")
    guest, _ = await db.get_or_create_user_by_provider_id("guest")
    other, _ = await db.get_or_create_user_by_provider_id("other")
    unmatched, _ = await db.get_or_create_user_by_provider_id("unmatched")
    team, _ = await db.get_or_create_organization_by_provider_id("team", owner.id)
    separate, _ = await db.get_or_create_organization_by_provider_id("other", owner.id)
    for workspace in (team, separate):
        await db.join_organization(owner.id, workspace.id, default_role="admin")

    async def send_invitation(previous_id):
        return "stack-invitation"

    await db.create_organization_invitation(
        organization_id=team.id,
        email="guest@example.com",
        role="analyst",
        token_hash="invite-token-hash",
        invited_by_user_id=owner.id,
        expires_at=datetime.now(UTC) + timedelta(days=1),
        send_invitation=send_invitation,
    )
    assert (
        await db.join_organization(unmatched.id, team.id, default_role="admin")
        == "viewer"
    )
    # A pending invitation in one team cannot affect another team's default.
    assert (
        await db.join_organization(guest.id, separate.id, default_role="editor")
        == "editor"
    )
    assert (
        await db.join_organization(
            guest.id, team.id, default_role="admin", verified_email="guest@example.com"
        )
        == "analyst"
    )
    assert (
        await db.join_organization(other.id, team.id, default_role="admin") == "admin"
    )
    assert await db.get_membership_role(unmatched.id, team.id) == "viewer"
