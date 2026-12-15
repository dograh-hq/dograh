from datetime import UTC, datetime, timedelta

from api.db.models import CampaignModel, WorkflowModel


async def _seed(db, session, slug, names):
    user, _ = await db.get_or_create_user_by_provider_id(f"{slug}-user")
    org, _ = await db.get_or_create_organization_by_provider_id(f"{slug}-org", user.id)
    await db.update_user_selected_organization(user.id, org.id)
    workflow = WorkflowModel(name=slug, organization_id=org.id, user_id=user.id)
    session.add(workflow)
    await session.flush()
    for i, name in enumerate(names):
        session.add(
            CampaignModel(
                name=name,
                organization_id=org.id,
                workflow_id=workflow.id,
                created_by=user.id,
                source_id="contacts.csv",
                state="paused" if i == 1 else "created",
                created_at=datetime(2025, 1, 1, tzinfo=UTC) - timedelta(days=i // 2),
            )
        )
    await session.flush()
    return await db.get_user_by_id(user.id)


async def test_campaign_pages(test_client_factory, db_session, async_session):
    user = await _seed(db_session, async_session, "listing", ["Zulu", "alpha", "Bravo"])
    await _seed(db_session, async_session, "other", ["Private"])

    async with test_client_factory(user) as client:

        async def listing(**params):
            response = await client.get("/api/v1/campaign/", params=params)
            assert response.status_code == 200, response.text
            data = response.json()
            assert data["total_count"] == 3
            return [row["name"] for row in data["campaigns"]], data

        names, data = await listing()
        assert names == ["alpha", "Zulu", "Bravo"]
        assert data["limit"] is None
        first, data = await listing(limit=2, sort_order="asc")
        assert data["total_pages"] == 2
        second, data = await listing(page=2, limit=2, sort_order="asc")
        assert data["page"] == 2
        assert first + second == names[::-1]
        assert (await listing(page=3, limit=2))[0] == []
        assert (await listing(page=1))[1]["limit"] == 50
        assert (await listing(sort_by="name", sort_order="asc", limit=2))[0] == [
            "alpha",
            "Bravo",
        ]
        assert (await listing(sort_by="state", limit=1))[0] == ["alpha"]
        assert (await listing(sort_by="id", limit=1))[0] == ["Bravo"]

        for query in ["limit=0", "limit=101", "page=0", "sort_by=logs", "sort_order=x"]:
            assert (await client.get(f"/api/v1/campaign/?{query}")).status_code == 422
