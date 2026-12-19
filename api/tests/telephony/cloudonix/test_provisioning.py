from unittest.mock import AsyncMock

import pytest

from api.services.telephony import registry
from api.services.telephony.providers.cloudonix import provisioning


@pytest.mark.asyncio
async def test_mps_domain_becomes_cloudonix_credentials(monkeypatch):
    ensure = AsyncMock(
        return_value={
            "provisioning_id": "11111111-1111-4111-8111-111111111111",
            "domain_name": "oss-dograh-11111111",
            "domain_uuid": "22222222-2222-4222-8222-222222222222",
            "bearer_token": "domain-bearer",
            "status": "ready",
        }
    )
    monkeypatch.setattr(
        provisioning.mps_service_key_client, "ensure_cloudonix_domain", ensure
    )

    credentials = await provisioning.fetch_managed_cloudonix_credentials(
        None, "oss_123_11111111-1111-4111-8111-111111111111"
    )

    assert credentials == {
        "bearer_token": "domain-bearer",
        "domain_id": "oss-dograh-11111111.cloudonix.net",
        "domain_uuid": "22222222-2222-4222-8222-222222222222",
        "provisioning_id": "11111111-1111-4111-8111-111111111111",
    }
    ensure.assert_awaited_once_with(
        organization_id=None,
        created_by="oss_123_11111111-1111-4111-8111-111111111111",
    )


def test_cloudonix_is_managed_on_every_deployment():
    managed = registry.get("cloudonix").managed_provisioning

    assert managed.configuration_name == provisioning.MANAGED_CONFIGURATION_NAME
    assert managed.fetch_credentials is (
        provisioning.fetch_managed_cloudonix_credentials
    )
    assert managed.is_enabled()
