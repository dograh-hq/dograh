"""JSON bind values never carry NUL into Postgres."""

import json
import uuid

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.db.base_client import json_serializer
from api.db.models import OrganizationModel, UserModel, WorkflowModel, WorkflowRunModel


def test_serializer_strips_nul_everywhere_and_keeps_clean_values_identical():
    value = {"a\x00": ["x\x00y", {"b": "\x00"}, 1, None, True], "c": "ok"}
    assert json.loads(json_serializer(value)) == {
        "a": ["xy", {"b": ""}, 1, None, True],
        "c": "ok",
    }
    clean = {"text": "a literal \\u0000 stays", "n": 1.5, "l": [1, "é"]}
    assert json_serializer(clean) == json.dumps(clean)
    assert json.loads(json_serializer(clean)) == clean


@pytest.mark.asyncio
async def test_run_logs_with_nul_stay_queryable(setup_test_database):
    engine = create_async_engine(setup_test_database, json_serializer=json_serializer)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as session:
            org = OrganizationModel(provider_id=f"nul-{uuid.uuid4().hex}")
            session.add(org)
            await session.flush()
            user = UserModel(
                provider_id=f"nul-{uuid.uuid4().hex}",
                selected_organization_id=org.id,
            )
            session.add(user)
            await session.flush()
            workflow = WorkflowModel(
                name="nul", user_id=user.id, organization_id=org.id
            )
            session.add(workflow)
            await session.flush()
            run = WorkflowRunModel(
                name="chat",
                workflow_id=workflow.id,
                mode="textchat",
                logs={"events": [{"payload": {"text": "_\x00hi"}}]},
                gathered_context={"summary": "a\x00b"},
            )
            session.add(run)
            await session.commit()

            text_value = await session.scalar(
                select(
                    WorkflowRunModel.logs["events"][0]["payload"]["text"].as_string()
                ).where(WorkflowRunModel.id == run.id)
            )
            summary = await session.scalar(
                select(WorkflowRunModel.gathered_context["summary"].as_string()).where(
                    WorkflowRunModel.id == run.id
                )
            )
        assert (text_value, summary) == ("_hi", "ab")
    finally:
        # Committed rows outlive the test; superadmin listings count every run.
        async with sessions() as session:
            org_ids = select(OrganizationModel.id).where(
                OrganizationModel.provider_id.like("nul-%")
            )
            workflow_ids = select(WorkflowModel.id).where(
                WorkflowModel.organization_id.in_(org_ids)
            )
            await session.execute(
                delete(WorkflowRunModel).where(
                    WorkflowRunModel.workflow_id.in_(workflow_ids)
                )
            )
            await session.execute(
                delete(WorkflowModel).where(WorkflowModel.organization_id.in_(org_ids))
            )
            await session.execute(
                delete(UserModel).where(UserModel.provider_id.like("nul-%"))
            )
            await session.execute(
                delete(OrganizationModel).where(
                    OrganizationModel.provider_id.like("nul-%")
                )
            )
            await session.commit()
        await engine.dispose()
