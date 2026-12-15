from datetime import UTC, datetime

from api.db.models import FolderModel, WorkflowModel


async def test_agent_listing_sections(test_client_factory, db_session, async_session):
    async def workspace(slug):
        user, _ = await db_session.get_or_create_user_by_provider_id(f"{slug}-user")
        org, _ = await db_session.get_or_create_organization_by_provider_id(
            f"{slug}-org", user.id
        )
        await db_session.update_user_selected_organization(user.id, org.id)
        folder = FolderModel(name="Sales", organization_id=org.id)
        async_session.add(folder)
        await async_session.flush()
        return await db_session.get_user_by_id(user.id), folder

    user, folder = await workspace("agent-pages")
    other, private = await workspace("other-agent-pages")
    for owner, group, name, status in [
        (user, folder, "Zulu", "active"),
        (user, folder, "alpha", "active"),
        (user, folder, "Bravo", "active"),
        (user, folder, "Retired", "archived"),
        (user, None, "Loose", "active"),
        (user, None, "Old", "archived"),
        (other, private, "Private", "active"),
    ]:
        async_session.add(
            WorkflowModel(
                name=name,
                user_id=owner.id,
                organization_id=owner.selected_organization_id,
                folder_id=group.id if group else None,
                # The oldest ID is newest by date. The other two folder rows tie.
                created_at=datetime(2025, 1, 2 if name == "Zulu" else 1, tzinfo=UTC),
                status=status,
            )
        )
    await async_session.flush()

    async with test_client_factory(user) as client:

        async def names(**params):
            response = await client.get("/api/v1/workflow/listing", params=params)
            assert response.status_code == 200, response.text
            return [row["name"] for row in response.json()]

        counts = (await client.get("/api/v1/workflow/count")).json()
        assert counts == {"total": 6, "active": 4, "archived": 2, "uncategorized": 1}
        folders = (await client.get("/api/v1/folder/")).json()
        assert [(f["id"], f["active_count"]) for f in folders] == [(folder.id, 3)]
        assert await names(folder_id=folder.id, limit=2) == ["Zulu", "Bravo"]
        assert await names(folder_id=folder.id, limit=2, page=2) == ["alpha"]
        assert await names(sort_by="name", sort_order="asc", limit=2) == [
            "alpha",
            "Bravo",
        ]
        assert await names(uncategorized=True) == ["Loose"]
        assert await names(status="archived") == ["Old", "Retired"]
        assert await names(folder_id=private.id) == []
        for query in [
            "limit=101",
            "page=0",
            "sort_by=unknown",
            "folder_id=1&uncategorized=true",
        ]:
            assert (
                await client.get(f"/api/v1/workflow/listing?{query}")
            ).status_code == 422
