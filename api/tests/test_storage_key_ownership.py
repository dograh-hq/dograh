"""Storage keys that clients name must stay inside their organization's prefix.

Every tenant shares one bucket that the backend reads with one identity, so
each place that accepts or replays a client-written key is checked here.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from api.utils import storage_keys

ORG = 42
FOREIGN_KEYS = [
    "transcripts/123.txt",
    "recordings/123.wav",
    "recordings/123/user.wav",
    "recordings/42/user.wav",  # run 42's call audio, not org 42's upload
    "recordings/42/noveum/call.wav",
    "recordings/7/abc/clip.wav",
    "ambient-noise/7/1/noise.mp3",
    "ambient-noise/42/../7/1/noise.mp3",
    "campaigns/7/list.csv",
    "knowledge_base/42/doc/menu.txt",
    "",
    None,
]


@pytest.mark.parametrize("key", FOREIGN_KEYS)
def test_foreign_keys_are_not_organization_audio(key):
    assert not storage_keys.is_organization_audio_key(key, ORG)


@pytest.mark.parametrize(
    "key", ["ambient-noise/42/9/a_noise.mp3", "recordings/42/rf9i0vpl/office.mp3"]
)
def test_own_uploads_are_organization_audio(key):
    assert storage_keys.is_organization_audio_key(key, ORG)


def test_recording_key_needs_a_recording_id_segment():
    assert storage_keys.is_organization_recording_key("recordings/42/abc/a.wav", ORG)
    assert not storage_keys.is_organization_recording_key("recordings/42/a.wav", ORG)
    assert not storage_keys.is_organization_recording_key(
        "ambient-noise/42/1/a.wav", ORG
    )


@pytest.mark.parametrize("name", ["", ".", "..", "a/b.wav", "..\\b.wav", None])
def test_filenames_with_path_parts_are_rejected(name):
    assert not storage_keys.is_plain_filename(name)


# ---------------------------------------------------------------------------
# Ambient noise: the file reference lives in client-written agent settings.
# ---------------------------------------------------------------------------


def test_foreign_ambient_noise_file_is_dropped_before_a_call():
    from api.services.pipecat.audio_mixer import organization_ambient_noise_config

    config = {
        "enabled": True,
        "volume": 0.5,
        "storage_key": "recordings/123/user.wav",
        "storage_backend": "s3",
    }
    assert organization_ambient_noise_config(config, ORG) == {
        "enabled": True,
        "volume": 0.5,
    }

    own = {**config, "storage_key": "ambient-noise/42/9/noise.mp3"}
    assert organization_ambient_noise_config(own, ORG) == own
    assert organization_ambient_noise_config(None, ORG) is None


@pytest.mark.asyncio
async def test_duplicate_never_copies_a_foreign_ambient_noise_file():
    from api.services.workflow import duplicate

    source_def = SimpleNamespace(
        workflow_json={"nodes": []},
        template_context_variables=None,
        workflow_configurations={
            "ambient_noise_configuration": {
                "enabled": True,
                "storage_key": "transcripts/123.txt",
                "storage_backend": "s3",
            }
        },
    )
    source = SimpleNamespace(name="Agent", released_definition=source_def)
    db = SimpleNamespace(
        get_workflow=AsyncMock(return_value=source),
        get_draft_version=AsyncMock(return_value=None),
        create_workflow=AsyncMock(return_value=SimpleNamespace(id=9)),
    )
    saved = {}

    async def capture(*args, **kwargs):
        saved.update(kwargs)
        raise RuntimeError("stop after the configuration is written")

    db.update_workflow = AsyncMock(side_effect=capture)

    with (
        patch.object(duplicate, "db_client", db),
        patch.object(
            duplicate, "validate_workflow_destinations", AsyncMock(return_value=[])
        ),
        patch.object(duplicate, "_copy_storage_object", AsyncMock()) as copy,
    ):
        with pytest.raises(RuntimeError):
            await duplicate.duplicate_workflow(1, ORG, 5)

    copy.assert_not_called()
    assert saved["workflow_configurations"]["ambient_noise_configuration"] == {
        "enabled": True
    }


# ---------------------------------------------------------------------------
# Recordings: upload, then register the key the client sends back.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_registering_a_foreign_recording_key_is_rejected():
    from api.routes import workflow_recording as routes
    from api.schemas.workflow_recording import BatchRecordingCreateRequestSchema

    user = SimpleNamespace(id=5, selected_organization_id=ORG)
    request = BatchRecordingCreateRequestSchema(
        recordings=[
            {
                "recording_id": "abc12345",
                "transcript": "hi",
                "storage_key": "recordings/123/user.wav",
            }
        ]
    )
    with patch.object(routes, "db_client") as db:
        db.create_recording = AsyncMock()
        with pytest.raises(HTTPException) as excinfo:
            await routes.create_recordings(request, user=user)
    assert excinfo.value.status_code == 400
    db.create_recording.assert_not_called()


@pytest.mark.asyncio
async def test_stored_foreign_recording_key_is_never_downloaded():
    from api.services.pipecat import recording_audio_cache as cache

    recording = SimpleNamespace(
        id=1,
        organization_id=ORG,
        recording_id="abc",
        storage_key="recordings/123/user.wav",
        storage_backend="s3",
    )
    with patch.object(cache, "download_storage_file", AsyncMock()) as download:
        assert await cache._download_and_convert(recording, 16000, None) is None
    download.assert_not_called()


# ---------------------------------------------------------------------------
# Campaign contact files
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source_id", ["transcripts/123.txt", "campaigns/7/list.csv", "campaigns/42"]
)
async def test_campaign_csv_outside_the_organization_is_not_read(source_id):
    from api.services.campaign.sources.csv import CSVSyncService

    service = CSVSyncService()
    service._fetch_csv_data = AsyncMock(return_value=[["phone_number"], ["+1"]])

    result = await service.validate_source(source_id, ORG)
    assert not result.is_valid
    assert not (await service.validate_source("campaigns/42/list.csv", None)).is_valid
    service._fetch_csv_data.assert_not_called()


# ---------------------------------------------------------------------------
# File metadata
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key", ["transcripts/123.txt", "recordings/123/user.wav", "voicemail_detections/x"]
)
async def test_file_metadata_of_another_organizations_run_is_refused(key):
    from api.routes import s3_signed_url as routes

    user = SimpleNamespace(id=5, selected_organization_id=ORG, is_superuser=False)
    with (
        patch.object(routes, "db_client") as db,
        patch.object(routes, "storage_fs") as fs,
    ):
        db.get_workflow_run = AsyncMock(return_value=None)
        fs.aget_file_metadata = AsyncMock()
        with pytest.raises(HTTPException) as excinfo:
            await routes.get_file_metadata(key, user=user)
    assert excinfo.value.status_code in (400, 403)
    fs.aget_file_metadata.assert_not_called()
