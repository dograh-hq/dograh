from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api.services.configuration.model_connections import _build_service
from api.services.pipecat.service_factory import create_realtime_llm_service


@pytest.mark.parametrize(
    ("model", "suffix"),
    [
        ("gpt-live-1", "/live/sessions"),
        ("gpt-realtime-2", "/realtime?model=gpt-realtime-2"),
    ],
)
@pytest.mark.parametrize(
    ("connection", "expected_base"),
    [
        ({}, "wss://api.openai.com/v1"),
        ({"base_url": ""}, "wss://api.openai.com/v1"),
        (
            {"base_url": "https://gateway.example/proxy/v1/"},
            "wss://gateway.example/proxy/v1",
        ),
        ({"base_url": "http://localhost:8080/v1"}, "ws://localhost:8080/v1"),
    ],
)
async def test_openai_realtime_connection_url(
    model, suffix, connection, expected_base, monkeypatch
):
    realtime = _build_service(
        "realtime", "openai", {"api_key": "test"}, connection, {"model": model}
    )
    service = create_realtime_llm_service(SimpleNamespace(realtime=realtime), None)

    module = "live" if model == "gpt-live-1" else "realtime"
    connect = AsyncMock(side_effect=ConnectionError("unavailable"))
    monkeypatch.setattr(
        f"pipecat.services.openai.{module}.llm.websocket_connect", connect
    )
    monkeypatch.setattr(service, "push_error", AsyncMock())

    await service._connect()

    connect.assert_awaited_once()
    assert connect.await_args.kwargs["uri"] == expected_base + suffix
    service.push_error.assert_awaited_once()
