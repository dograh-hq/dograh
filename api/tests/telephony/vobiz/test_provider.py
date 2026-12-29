import pytest

from api.services.telephony.providers.vobiz.provider import VobizProvider


@pytest.mark.parametrize(
    "called", ["00919262175513", "09262175513", "919262175513", "+919262175513"]
)
def test_inbound_called_number_matches_the_saved_number(called):
    """Inbound routing looks the number up by this exact form (issue #653)."""
    parsed = VobizProvider.parse_inbound_webhook(
        {"CallUUID": "call-1", "From": "+14155550100", "To": called}
    )

    assert parsed.to_number == "+919262175513"
    assert parsed.from_number == "+14155550100"
