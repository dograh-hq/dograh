"""Keep telephony tests from reaching Cloudonix or the shared Redis."""

import pytest

from api.services.telephony.providers import cloudonix
from api.services.telephony.providers.cloudonix import provider


@pytest.fixture(autouse=True)
def cloudonix_key_list(monkeypatch):
    async def unavailable(bearer_token, domain_id):
        return None

    async def allowed(configuration_id):
        return True

    monkeypatch.setattr(cloudonix, "fetch_application_keys", unavailable)
    monkeypatch.setattr(provider, "fetch_application_keys", unavailable)
    monkeypatch.setattr(provider, "allow_key_lookup", allowed)
