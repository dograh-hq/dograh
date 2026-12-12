from unittest.mock import AsyncMock

import pytest

from api.services.telephony import ari_manager


def _connection() -> ari_manager.ARIConnection:
    return ari_manager.ARIConnection(
        organization_id=1,
        telephony_configuration_id=10,
        ari_endpoint="http://asterisk.test:8088",
        app_name="dograh",
        app_password="secret",
        ws_client_name="dograh_ws",
    )


@pytest.mark.asyncio
async def test_bridge_requests_capabilities_that_rule_out_simple_bridge():
    """The caller + chan_websocket bridge must not end up as simple_bridge.

    With only ``type=mixing`` Asterisk picks simple_bridge for two channels,
    and simple_bridge does not forward PJSIP audio to a chan_websocket channel
    (the agent talks but never hears the caller). Asking for ``video_sfu``
    makes the bridging core fall back to softmix, which forwards both ways.
    """
    connection = _connection()
    connection._ari_request = AsyncMock(side_effect=[{"id": "bridge-1"}, {}])

    bridge_id = await connection._create_bridge_and_add_channels(
        ["caller-chan", "ext-chan"]
    )

    assert bridge_id == "bridge-1"
    create_call, add_call = connection._ari_request.await_args_list
    assert create_call.args == ("POST", "/bridges")
    bridge_type = set(create_call.kwargs["params"]["type"].split(","))
    assert bridge_type == {"mixing", "dtmf_events", "proxy_media", "video_sfu"}
    assert create_call.kwargs["params"]["name"] == "bridge-caller-chan"
    assert add_call.args == ("POST", "/bridges/bridge-1/addChannel")
    assert add_call.kwargs["params"] == {"channel": "caller-chan,ext-chan"}
