"""Rasen Realtime: the workflow's agents, connection, session, saving and results."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from pipecat.frames.frames import CancelWorkerFrame
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.openai.realtime import events
from pipecat.utils.enums import EndTaskReason
from pydantic import ValidationError
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.http11 import Response

from api.services.configuration.rasen import check_rasen_configuration
from api.services.configuration.registry import OpenAIRealtimeLLMConfiguration
from api.services.configuration.registry import (
    RasenRealtimeLLMConfiguration as Config,
)
from api.services.pipecat.realtime import rasen_api, rasen_realtime
from api.services.pipecat.realtime.rasen_api import (
    RasenAgentSpec,
    RasenAPI,
    RasenAPIError,
)
from api.services.pipecat.service_factory import create_realtime_llm_service
from api.tasks import rasen_results

# What a published agent shows for the name used at creation.
LANGUAGE_CODES = {
    "english": "en",
    "english_us": "en-US",
    "hindi": "hi",
    "hinglish": "hinglish",
}
WORKFLOW = "3f8e5a0c-9d1b-4c7e-a2f4-6b0d9e1c7a55"


@pytest.fixture(autouse=True)
def cache(monkeypatch):
    values = {}

    async def read(key):
        return values.get(key)

    async def write(key, value):
        values[key] = value

    monkeypatch.setattr(rasen_api, "_cache_get", read)
    monkeypatch.setattr(rasen_api, "_cache_set", write)
    monkeypatch.setattr(rasen_api, "_locks", {})
    return values


def answer(body, status=200):
    # A copy, as over the network.
    return httpx.Response(status, json=json.loads(json.dumps(body)))


def error(status, code, message="Text."):
    return answer({"error": {"code": code, "message": message}}, status)


class Rasen:
    """Rasen's routes, with the rules that the provider depends on."""

    def __init__(self):
        self.agents = []
        self.requests = []
        self.faults = {}  # (method, last part of the path) -> responses, in order
        self.call = None  # what Rasen froze when the last call started

    def __call__(self, request):
        method, path = request.method, request.url.path.removeprefix("/v1")
        self.requests.append((method, path))
        if request.headers["authorization"] != "Bearer key":
            return error(401, "unauthenticated", "secret detail")
        if faults := self.faults.get((method, path.rsplit("/", 1)[1])):
            fault = faults.pop(0)
            if callable(fault):
                fault = fault()
            if fault is not None:
                return fault
        if path == "/realtime/catalogue":
            voices = ["vibe-8", "vivek"]
            return answer(
                {"languages": [{"code": c, "voices": voices} for c in ("en", "hi")]}
            )
        if path == "/calls/call_1":
            return answer(self.call)
        if path == "/agents" and method == "GET":
            assert request.url.params["kind"] == "realtime"
            key = request.url.params["resource_key"]
            return answer({"items": [a for a in self.agents if a["key"] == key]})
        if method == "POST":
            assert request.headers["idempotency-key"]
        if path == "/agents":
            return self.create(json.loads(request.content))
        agent = next(a for a in self.agents if a["id"] == path.split("/")[2])
        if method == "GET" and path.endswith("/draft"):
            return answer(agent["draft"])
        if method == "GET" and "/versions/" in path:
            return answer(next(v for v in agent["versions"] if v["id"] in path))
        if method == "GET":
            assert path.endswith("/draft/diff")
            return answer(
                {
                    "base_version_id": agent["live_version_id"],
                    "draft_revision": agent["draft"]["revision"],
                    "changes": self.changes(agent),
                }
            )
        if request.headers["if-match"] != agent["draft"]["revision"]:
            return error(412, "stale_revision")
        if method == "PATCH":
            assert path.endswith("/draft")
            return self.patch(agent, json.loads(request.content))
        assert path.endswith("/publish")
        return answer({"live_version_id": self.publish(agent)})

    def patch(self, agent, body):
        draft = agent["draft"]
        if body["voice"]["voice_id"] not in (None, "rasen", "vibe-8", "vivek"):
            return error(422, "voice_unavailable", "No such voice.")
        # Rasen names the voice that it takes for the default.
        draft["voice"] = {"voice_id": body["voice"]["voice_id"] or "rasen"}
        draft["settings"] = {**draft["settings"], **body["settings"]}
        draft["revision"] = f'"{int(draft["revision"].strip(chr(34))) + 1}"'
        return answer(draft)

    @staticmethod
    def content(draft):
        return {k: v for k, v in draft.items() if k != "revision"}

    def changes(self, agent):
        live = next(v for v in agent["versions"] if v["id"] == agent["live_version_id"])
        content = self.content(agent["draft"])
        return [{"path": f"/{k}"} for k in content if content[k] != live[k]]

    def create(self, body):
        if body.get("kind") != "realtime":
            return error(400, "invalid_request", "The setting is not recognised.")
        if any(a["key"] == body["resource_key"] for a in self.agents):
            return error(409, "resource_key_conflict")
        content = json.loads(json.dumps(body["initial_draft"]))
        content["settings"]["language"] = LANGUAGE_CODES[
            content["settings"]["language"]
        ]
        # Rasen names the voice that it takes for the default.
        content["voice"]["voice_id"] = content["voice"]["voice_id"] or "rasen"
        agent = {
            "id": f"agent_{len(self.agents) + 1}",
            "key": body["resource_key"],
            "name": body["name"],
            "state": "draft",
            "body": body,
            "draft": {**content, "revision": '"1"'},
            "versions": [],
            "live_version_id": None,
        }
        self.agents.append(agent)
        return answer(agent, 201)

    def publish(self, agent):
        number = len(agent["versions"]) + 1
        version = {
            "id": f"{agent['id']}_v{number}",
            "number": number,
            **self.content(agent["draft"]),
        }
        agent["versions"].append(json.loads(json.dumps(version)))
        agent["state"] = "live"
        agent["live_version_id"] = version["id"]
        return version["id"]

    def edit(self, agent, **features):
        """A person changes the agent in Rasen and publishes it."""
        agent["draft"]["settings"]["features"].update(features)
        return self.publish(agent)

    def start(self, agent_id):
        """A call starts: Rasen freezes the version that is live now."""
        agent = next(a for a in self.agents if a["id"] == agent_id)
        live = next(v for v in agent["versions"] if v["id"] == agent["live_version_id"])
        self.call = {
            "id": "call_1",
            "agent_id": agent_id,
            "published_version_id": live["id"],
            "realtime": {"features": dict(live["settings"]["features"])},
        }

    def count(self, method, end):
        return sum(m == method and p.endswith(end) for m, p in self.requests)


@pytest.fixture
def rasen(monkeypatch):
    server = Rasen()
    monkeypatch.setattr(
        rasen_api,
        "user_http_client",
        lambda timeout: httpx.AsyncClient(transport=httpx.MockTransport(server)),
    )
    monkeypatch.setattr(rasen_api.asyncio, "sleep", AsyncMock())
    return server


def config(**settings):
    return Config(**{"api_key": "key", "base_url": "https://rasen.test/v1", **settings})


def spec(workflow=WORKFLOW, name="Support line", **settings):
    return RasenAgentSpec.from_config(config(**settings), workflow, name)


async def agent_of(**settings):
    api = RasenAPI(settings.get("api_key", "key"), "https://rasen.test/v1")
    return await api.agent_for_call(spec(**settings))


# --- the workflow's agent ---------------------------------------------------


async def test_the_first_call_makes_and_publishes_an_agent_with_the_settings(rasen):
    made = await agent_of(voice="vibe-8", save_recording=True)
    assert made == ("agent_1", "agent_1_v1")
    (agent,) = rasen.agents
    body = agent["body"]
    assert body["name"] == "Support line (Dograh 3f8e5a0c)"
    assert body["resource_key"] == f"dograh-wf-{WORKFLOW}"
    assert body["initial_draft"] == {
        "voice": {"voice_id": "vibe-8"},
        "settings": {
            "language": "english",
            "features": {
                "recording": True,
                "transcript": True,
                "summary": True,
                "extraction": False,
                "webhooks": False,
                "analysis": False,
            },
        },
    }
    assert agent["state"] == "live"


@pytest.mark.parametrize("language", ["en", "en-US", "hi", "hi-en"])
@pytest.mark.parametrize("voice", ["", "vivek"])
async def test_a_worker_without_the_cache_finds_the_same_version(
    rasen, cache, language, voice
):
    first = await agent_of(language=language, voice=voice)
    cache.clear()
    rasen.requests.clear()
    assert await agent_of(language=language, voice=voice) == first
    assert rasen.count("POST", "/publish") == 0, "nothing differs, so no version"
    if voice:
        assert {method for method, _ in rasen.requests} == {"GET"}
    rasen.requests.clear()
    assert await agent_of(language=language, voice=voice) == first
    assert rasen.requests == [], "the cache answers the next call"


async def test_changed_settings_publish_a_new_version_of_the_same_agent(rasen):
    first = await agent_of(voice="vibe-8")
    second = await agent_of(voice="vivek", language="hi", save_recording=True)
    assert (first, second) == (("agent_1", "agent_1_v1"), ("agent_1", "agent_1_v2"))
    live = rasen.agents[0]["versions"][-1]
    assert live["voice"] == {"voice_id": "vivek"}
    assert live["settings"]["language"] == "hi"
    assert live["settings"]["features"]["recording"] is True
    third = await agent_of(voice="vibe-8")
    assert third == ("agent_1", "agent_1_v3"), "earlier settings are a version too"
    assert rasen.agents[0]["versions"][-1]["voice"] == {"voice_id": "vibe-8"}
    assert len(rasen.agents) == 1


async def test_a_change_back_to_the_default_voice_is_published(rasen):
    await agent_of(voice="vivek")
    assert await agent_of() == ("agent_1", "agent_1_v2")
    assert rasen.agents[0]["versions"][-1]["voice"] == {"voice_id": "rasen"}


def test_only_the_settings_that_an_agent_holds_make_a_version():
    digests = {
        spec(**settings).digest
        for settings in (
            {},
            {"voice": "vivek"},
            {"language": "hi"},
            {"save_recording": False},
            {"save_summary": False},
            {"save_summary": False, "save_transcript": False},
        )
    }
    assert len(digests) == 6
    same = spec(name="New name", response_patience=80, noise_suppression=0)
    assert same.digest == spec().digest
    assert same.resource_key == spec().resource_key
    assert spec(workflow="9" + WORKFLOW[1:]).resource_key != spec().resource_key


async def test_the_cache_keeps_keys_and_addresses_apart(rasen, cache):
    await agent_of()
    other_key = RasenAPI("other", "https://rasen.test/v1")
    other_address = RasenAPI("key", "https://other.test/v1")
    for api in (other_key, other_address):
        assert api._cache_key(spec()) not in cache
    assert not any("key" == part for key in cache for part in key.split(":"))


async def test_another_call_that_makes_the_same_agent_is_joined(rasen):
    def other_call_creates():
        rasen.create(spec().create_body)
        return None  # then this call's own request gets the conflict

    def other_call_publishes():
        rasen.publish(rasen.agents[0])
        return error(409, "draft_conflict")

    rasen.faults = {
        ("POST", "agents"): [other_call_creates],
        ("POST", "publish"): [other_call_publishes],
    }
    assert await agent_of() == ("agent_1", "agent_1_v1")
    assert len(rasen.agents) == 1


async def test_another_call_that_edits_the_draft_first_is_joined(rasen):
    await agent_of()

    def other_call_patches():
        rasen.patch(rasen.agents[0], spec(voice="vivek").draft_patch)
        return None  # then this call's own revision is stale

    rasen.faults = {("PATCH", "draft"): [other_call_patches]}
    assert await agent_of(voice="vivek") == ("agent_1", "agent_1_v2")


async def test_calls_that_start_together_write_to_rasen_once(rasen):
    made = await asyncio.gather(*(agent_of(voice="vivek") for _ in range(5)))
    assert set(made) == {("agent_1", "agent_1_v1")}
    assert rasen.count("POST", "/agents") == rasen.count("POST", "/publish") == 1
    assert rasen.count("PATCH", "/draft") == 1


async def test_the_compare_of_another_calls_draft_is_not_trusted(rasen):
    await agent_of()

    def other_call_publishes_its_voice():
        agent = rasen.agents[0]
        rasen.patch(agent, spec(voice="vibe-8").draft_patch)
        rasen.publish(agent)
        return None  # the draft now equals the live version, but it is not ours

    rasen.faults = {("GET", "diff"): [other_call_publishes_its_voice]}
    assert await agent_of(voice="vivek") == ("agent_1", "agent_1_v3")
    assert rasen.agents[0]["versions"][-1]["voice"] == {"voice_id": "vivek"}


async def test_the_default_voice_is_set_again_when_the_cache_is_lost(rasen, cache):
    await agent_of(voice="vivek")
    cache.clear()
    assert await agent_of() == ("agent_1", "agent_1_v2")
    assert rasen.agents[0]["versions"][-1]["voice"] == {"voice_id": "rasen"}


async def test_calls_that_keep_colliding_end_with_the_reason(rasen):
    await agent_of()
    rasen.faults = {("PATCH", "draft"): [error(409, "draft_conflict")] * 6}
    with pytest.raises(RasenAPIError, match="Another call changed the agent"):
        await agent_of(language="hi")


async def test_a_short_request_limit_is_waited_for_once(rasen):
    limited = httpx.Response(429, headers={"retry-after": "1"}, json={})
    rasen.faults = {("GET", "agents"): [limited]}
    assert await agent_of() == ("agent_1", "agent_1_v1")
    long = httpx.Response(429, headers={"retry-after": "30"}, json={})
    rasen.faults = {("GET", "agents"): [long]}
    with pytest.raises(RasenAPIError, match="HTTP 429"):
        await agent_of(voice="vivek")


async def test_a_draft_left_by_a_lost_answer_is_published(rasen):
    rasen.create(spec().create_body)
    assert await agent_of() == ("agent_1", "agent_1_v1")
    assert rasen.count("POST", "/agents") == 0


async def test_a_change_made_in_rasen_is_replaced_by_dograhs_settings(rasen, cache):
    await agent_of(voice="vivek")
    cache.clear()
    agent = rasen.agents[0]
    agent["draft"]["voice"]["voice_id"] = "vibe-8"
    rasen.publish(agent)  # a person changed the voice in Rasen
    assert await agent_of(voice="vivek") == ("agent_1", "agent_1_v3")
    assert agent["versions"][-1]["voice"] == {"voice_id": "vivek"}


async def test_a_setting_that_dograh_does_not_hold_is_left_alone(rasen, cache):
    await agent_of()
    cache.clear()
    agent = rasen.agents[0]
    agent["draft"]["settings"]["bg_audio"] = "office"
    live = rasen.publish(agent)  # a person added a setting that only Rasen has
    assert await agent_of() == ("agent_1", live)
    assert await agent_of(voice="vivek") == ("agent_1", "agent_1_v3")
    assert agent["versions"][-1]["settings"]["bg_audio"] == "office"


async def test_a_voice_that_rasen_refuses_is_shown(rasen):
    await agent_of()
    with pytest.raises(RasenAPIError, match="No such voice"):
        await agent_of(voice="gone")
    assert len(rasen.agents[0]["versions"]) == 1


@pytest.mark.parametrize("state", ["archived", "paused"])
async def test_an_agent_out_of_service_is_reported(rasen, cache, state):
    await agent_of()
    cache.clear()
    rasen.agents[0]["state"] = state
    with pytest.raises(RasenAPIError, match=state):
        await agent_of()


@pytest.mark.parametrize(
    "response,text",
    [
        (error(403, "realtime_agent_limit_reached"), "Archive agents in Rasen"),
        (error(409, "language_unavailable", "No such language."), "No such language"),
        (httpx.Response(502, text="<html>"), "HTTP 502"),
        (httpx.Response(201, text="<html>"), "not valid"),
    ],
)
async def test_a_refused_creation_is_shown_at_once(rasen, response, text):
    rasen.faults = {("POST", "agents"): [response]}
    with pytest.raises(RasenAPIError, match=text):
        await agent_of()
    assert rasen.count("POST", "/agents") == 1


async def test_a_wrong_key_does_not_show_the_server_text(rasen):
    with pytest.raises(RasenAPIError) as refused:
        await agent_of(api_key="other")
    assert str(refused.value) == "The Rasen API key was rejected. Check the key."


# --- saving -----------------------------------------------------------------


def test_the_sliders_keep_to_their_range():
    for field, value in (("response_patience", 101), ("noise_suppression", -1)):
        with pytest.raises(ValidationError):
            config(**{field: value})


def test_a_summary_needs_the_transcript():
    with pytest.raises(ValidationError, match="needs the transcript"):
        config(save_transcript=False)
    assert not config(save_transcript=False, save_summary=False).save_summary


def test_a_connection_has_one_key():
    with pytest.raises(ValidationError, match="one API key"):
        config(api_key=["key", "key-of-another-workspace"])
    assert config(api_key=["key"]).api_key == "key"


def test_the_address_must_be_encrypted():
    with pytest.raises(ValidationError, match="https"):
        config(base_url="http://rasen.test/v1")


async def test_a_voice_that_rasen_does_not_offer_is_refused_at_save(rasen):
    effective = SimpleNamespace(is_realtime=True, realtime=config(voice="x"))
    with pytest.raises(HTTPException) as refused:
        await check_rasen_configuration(effective)
    assert refused.value.status_code == 400
    assert refused.value.detail == "Rasen has no voice 'x' for this language."
    effective.realtime = config(language="hi-en")
    with pytest.raises(HTTPException, match="does not offer the chosen language"):
        await check_rasen_configuration(effective)
    effective.realtime = config(voice="vivek")
    await check_rasen_configuration(effective)
    assert rasen.agents == [], "a save makes no agent"


# --- the connection ---------------------------------------------------------


class Socket:
    def __init__(self, *messages):
        self.messages = list(messages)
        self.sent = []
        self.closed = False

    async def recv(self):
        return json.dumps(self.messages.pop(0))

    async def send(self, message):
        self.sent.append(json.loads(message))

    async def close(self):
        self.closed = True


CREATED = {
    "type": "session.created",
    "event_id": "1",
    "session": {"type": "realtime", "rasen": {"call_id": "call_1"}},
}


@pytest.fixture
def service(monkeypatch, rasen):
    def build(*outcomes, **settings):
        async def connect(uri, additional_headers):
            assert additional_headers == {"Authorization": "Bearer key"}
            address, agent = uri.split("?model=rasen-realtime-")
            assert address == "wss://rasen.test/v1/realtime"
            rasen.start(agent)
            outcome = outcomes[opened.await_count - 1]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        opened = AsyncMock(side_effect=connect)
        monkeypatch.setattr(rasen_realtime, "websocket_connect", opened)
        llm = create_realtime_llm_service(
            SimpleNamespace(realtime=config(**settings)),
            SimpleNamespace(),
            {"dograh_workflow_id": WORKFLOW, "dograh_workflow_version": "3"},
            "Support line",
        )
        llm.create_task = lambda coroutine, *_, **__: coroutine.close()
        llm.push_error = AsyncMock()
        return llm, opened

    return build


def refused(status, code):
    body = json.dumps({"error": {"code": code, "message": "Text."}}).encode()
    return InvalidStatus(Response(status, "", Headers(), body))


def error_of(llm):
    llm.push_error.assert_awaited_once()
    assert llm.push_error.await_args.kwargs["force_treat_as_permanent"]
    return llm.push_error.await_args.kwargs["error_msg"]


async def test_the_session_carries_the_tags_and_the_settings_of_the_call(
    service, monkeypatch
):
    monkeypatch.setattr("pipecat.utils.run_context.get_current_run_id", lambda: "7")
    socket = Socket(CREATED)
    llm, _ = service(socket, response_patience=80, noise_suppression=70)
    await llm._connect()
    llm.push_error.assert_not_awaited()
    assert llm.rasen_call_id == "call_1"
    session = socket.sent[0]["session"]
    assert session["rasen"] == {
        "patience": 80,
        "metadata": {
            "source": "dograh",
            "dograh_workflow_id": WORKFLOW,
            "dograh_workflow_version": "3",
            "dograh_run_id": "7",
        },
    }
    assert session["audio"]["input"]["noise_reduction"] == {
        "type": "near_field",
        "strength": 0.7,
    }
    assert session["audio"]["input"]["turn_detection"]["eagerness"] == "auto"
    assert "output" not in session["audio"], "the agent owns the voice"
    assert "model" not in session


async def test_settings_left_at_the_default_are_not_sent(service):
    socket = Socket(CREATED)
    llm, _ = service(socket)
    await llm._connect()
    assert "patience" not in socket.sent[0]["session"]["rasen"]
    assert "noise_reduction" not in socket.sent[0]["session"]["audio"]["input"]


async def test_a_noise_level_of_0_turns_the_filter_off(service):
    socket = Socket(CREATED)
    llm, _ = service(socket, noise_suppression=0)
    await llm._connect()
    assert socket.sent[0]["session"]["audio"]["input"]["noise_reduction"] is None


async def test_the_second_call_asks_rasen_only_for_the_check(service, rasen):
    for _ in range(2):
        rasen.requests.clear()
        llm, _ = service(Socket(CREATED))
        await llm._connect()
        llm.push_error.assert_not_awaited()
    assert rasen.requests == [("GET", "/calls/call_1")]


AUDIO = {"type": "input_audio_buffer.append", "audio": "AAAA"}


async def test_a_version_published_in_rasen_is_replaced_inside_the_call(service, rasen):
    await agent_of()
    first, second = Socket(CREATED), Socket(CREATED)
    llm, opened = service(first, second)
    rasen.edit(rasen.agents[0], recording=False)  # a person, or another worker
    await llm._ws_send(AUDIO)
    await llm._connect()
    llm.push_error.assert_not_awaited()
    assert opened.await_count == 2
    assert first.sent == [] and first.closed, "nothing went to the wrong version"
    assert rasen.call["published_version_id"] == "agent_1_v3"
    assert rasen.call["realtime"]["features"]["recording"] is True
    assert second.sent[0]["type"] == "session.update"


async def test_two_calls_that_change_the_agent_in_turn_end_with_a_reason(
    service, rasen
):
    await agent_of()
    sockets = Socket(CREATED), Socket(CREATED)
    llm, opened = service(*sockets)
    real_start = rasen.start

    def other_call_publishes_first(agent_id):
        rasen.edit(rasen.agents[0], recording=False)
        real_start(agent_id)

    rasen.start = other_call_publishes_first
    await llm._connect()
    assert "Another call changed the agent at the same moment" in error_of(llm)
    assert opened.await_count == 2, "one more try, not a loop"
    assert all(socket.closed and socket.sent == [] for socket in sockets)


async def test_an_out_of_date_cache_is_repaired_inside_the_call(service, rasen, cache):
    await agent_of()
    (key,) = cache
    cache[key] = f"agent_1 agent_1_v9 {spec().digest}"
    first, second = Socket(CREATED), Socket(CREATED)
    llm, opened = service(first, second)
    await llm._connect()
    llm.push_error.assert_not_awaited()
    assert opened.await_count == 2 and first.closed and first.sent == []
    assert second.sent[0]["type"] == "session.update"
    assert cache[key] == f"agent_1 agent_1_v1 {spec().digest}"


@pytest.mark.parametrize("name", ["recording", "transcript", "summary"])
async def test_a_call_that_keeps_more_or_less_ends(service, rasen, name):
    def other_features():
        rasen.call["realtime"]["features"][name] ^= True

    rasen.faults = {("GET", "call_1"): [other_features, other_features]}
    sockets = Socket(CREATED), Socket(CREATED)
    llm, _ = service(*sockets)
    await llm._connect()
    assert "with the settings of this Dograh agent" in error_of(llm)
    assert all(socket.closed and socket.sent == [] for socket in sockets)


@pytest.mark.parametrize(
    "response,text",
    [
        (error(503, "unavailable", "Try later."), "Try later"),
        (error(404, "not_found", "No such call."), "No such call"),
    ],
)
async def test_a_call_that_cannot_be_read_ends(service, rasen, response, text):
    rasen.faults = {("GET", "call_1"): [response]}
    socket = Socket(CREATED)
    llm, _ = service(socket)
    await llm._connect()
    assert text in error_of(llm)
    assert socket.sent == []


async def test_a_slow_read_of_the_call_ends_it_in_time(service, monkeypatch):
    await agent_of()
    socket = Socket(CREATED)
    llm, _ = service(socket)
    monkeypatch.setattr(rasen_realtime, "CALL_CHECK_TIMEOUT", 0.05)
    monkeypatch.setattr(
        llm._rasen_api, "request", lambda *_: asyncio.get_running_loop().create_future()
    )
    await asyncio.wait_for(llm._connect(), 1)
    assert "did not start the call in time" in error_of(llm)
    assert socket.sent == []


async def test_caller_audio_waits_for_the_check_and_then_goes_in_order(
    service, monkeypatch
):
    await agent_of()
    socket = Socket(CREATED)
    llm, _ = service(socket)
    check, send = llm._rasen_api.request, socket.send
    late = iter(range(60, 70))

    async def request(method, path):
        for n in range(60):  # caller audio that arrives during the read
            await llm._ws_send({**AUDIO, "audio": str(n)})
        assert socket.sent == [], "no caller audio leaves before the check"
        return await check(method, path)

    async def slow_send(message):
        if (n := next(late, None)) is not None:  # and during the release
            await llm._ws_send({**AUDIO, "audio": str(n)})
        await send(message)

    monkeypatch.setattr(llm._rasen_api, "request", request)
    socket.send = slow_send
    await llm._connect()
    audio = [int(m["audio"]) for m in socket.sent if m["type"] == AUDIO["type"]]
    assert audio == sorted(audio) and len(audio) >= 50 and audio[-1] == 69
    await llm._ws_send({**AUDIO, "audio": "after"})
    assert socket.sent[-1]["audio"] == "after"


async def test_a_new_socket_is_checked_again(service, rasen):
    first, second, third = Socket(CREATED), Socket(CREATED), Socket(CREATED)
    llm, opened = service(first, second, third)
    await llm._connect()
    rasen.edit(rasen.agents[0], recording=False)
    llm._websocket = None
    await llm._connect()
    llm.push_error.assert_not_awaited()
    assert opened.await_count == 3 and second.sent == [] and second.closed


async def test_an_agent_that_is_gone_is_looked_up_once_more(service, rasen):
    await agent_of()
    llm, opened = service(refused(404, "not_found"), refused(404, "not_found"))
    await llm._connect()
    assert "HTTP 404 not_found" in error_of(llm)
    assert opened.await_count == 2


@pytest.mark.parametrize(
    "outcome,text",
    [
        (refused(403, "organisation_api_not_enabled"), "HTTP 403 organisation_api"),
        (refused(429, "at_capacity"), "HTTP 429 at_capacity"),
        (OSError("network down"), "network down"),
        (Socket({"type": "error", "error": {"code": "server_error"}}), "server_error"),
    ],
)
async def test_a_failed_connection_ends_the_call_once(service, outcome, text):
    llm, opened = service(outcome)
    await llm._connect()
    assert opened.await_count == 1
    assert text in error_of(llm)
    assert llm._websocket is None


@pytest.fixture
def clock(monkeypatch):
    """A clock that only moves when the provider waits."""
    state = SimpleNamespace(now=1000.0, sleeps=[])

    async def sleep(seconds):
        state.sleeps.append(seconds)
        state.now += seconds

    monkeypatch.setattr(rasen_realtime, "_now", lambda: state.now)
    monkeypatch.setattr(rasen_realtime, "_sleep", sleep)
    return state


async def test_a_burst_of_held_caller_audio_stays_under_rasens_limit(service, clock):
    socket = Socket(CREATED)
    llm, _ = service(socket)
    await llm._connect()
    socket.sent.clear()
    times = []
    real_send = socket.send

    async def send(message):
        times.append(clock.now)
        await real_send(message)

    socket.send = send
    # The opening gate gives 5 s of caller audio at once after a slow start.
    for n in range(250):
        await llm._ws_send({**AUDIO, "audio": str(n)})
    assert [m["audio"] for m in socket.sent] == [str(n) for n in range(250)]
    assert max(sum(1 for t in times if s <= t < s + 1) for s in times) <= 180
    assert clock.sleeps, "the burst waited"


class OpenSocket(Socket):
    """A started session that gives its messages and then ends."""

    def __init__(self, *messages, ends_with=None, close_code=None, close_reason=""):
        super().__init__(CREATED, *messages)
        self.ends_with = ends_with
        self.close_code, self.close_reason = close_code, close_reason

    async def __aiter__(self):
        while self.messages:
            yield json.dumps(self.messages.pop(0))
        if self.ends_with:
            raise self.ends_with


@pytest.mark.parametrize(
    "socket,text",
    [
        (OpenSocket(close_code=1000, close_reason="idle_timeout"), "idle_timeout"),
        (OpenSocket(ends_with=ConnectionClosedError(None, None)), "no close frame"),
        (OpenSocket(ends_with=ValueError("bad event")), "ValueError"),
        (
            OpenSocket(
                {
                    "type": "error",
                    "event_id": "2",
                    "error": {"type": "x", "code": "refused", "message": "Bad tool."},
                }
            ),
            "refused: Bad tool.",
        ),
    ],
)
async def test_the_end_of_a_session_ends_the_call(service, socket, text):
    llm, _ = service(socket)
    await llm._connect()
    await llm._receive_task_handler()
    llm.push_error.assert_awaited_once()
    assert text in llm.push_error.await_args.kwargs["error_msg"]
    assert llm.push_error.await_args.kwargs["force_treat_as_permanent"]
    sent = len(socket.sent)
    await llm._ws_send({"type": "response.create"})
    assert len(socket.sent) == sent and socket.closed


async def test_the_end_of_the_call_time_is_a_normal_duration_end(service):
    socket = OpenSocket(close_code=1000, close_reason="max_duration_reached")
    llm, _ = service(socket)
    await llm._connect()
    llm.push_frame = AsyncMock()
    await llm._receive_task_handler()
    llm.push_error.assert_not_awaited()
    frame, direction = llm.push_frame.await_args.args
    assert isinstance(frame, CancelWorkerFrame)
    assert frame.reason == EndTaskReason.CALL_DURATION_EXCEEDED.value
    assert direction == FrameDirection.UPSTREAM
    assert socket.closed and llm._websocket is None


async def test_a_send_on_a_lost_connection_is_not_a_second_error(service):
    socket = OpenSocket()
    llm, _ = service(socket)
    await llm._connect()
    socket.send = AsyncMock(side_effect=ConnectionClosedError(None, None))
    await llm._ws_send({"type": "input_audio_buffer.append", "audio": ""})
    llm.push_error.assert_not_awaited()


async def test_a_new_prompt_does_not_revive_a_failed_session(service):
    llm, _ = service()
    await llm.set_usable(False)
    await llm.set_usable(True)
    assert not llm.is_usable


async def test_the_end_of_the_call_itself_is_not_an_error(service):
    llm, _ = service(OpenSocket(close_code=1000))
    await llm._connect()
    llm._disconnecting = True
    await llm._receive_task_handler()
    llm.push_error.assert_not_awaited()


def test_every_realtime_provider_reports_its_failures(monkeypatch):
    registered = []
    monkeypatch.setattr(
        "api.services.campaign.circuit_breaker.register_campaign_provider_error_handler",
        lambda _service, provider, source: registered.append(str(provider.value)),
    )
    openai = OpenAIRealtimeLLMConfiguration(api_key="key")
    for realtime in (config(), openai):
        create_realtime_llm_service(
            SimpleNamespace(realtime=realtime),
            SimpleNamespace(),
            {"dograh_workflow_id": WORKFLOW},
        )
    assert registered == ["rasen_realtime", "openai_realtime"]


def test_the_shared_event_models_still_drop_rasen_fields():
    # The reason why _connect reads the first event itself.
    parsed = events.parse_server_event(json.dumps(CREATED))
    assert not hasattr(parsed.session, "rasen")


# --- results after the call ------------------------------------------------


@pytest.fixture
def results(monkeypatch):
    run = SimpleNamespace(mode="twilio", annotations={"rasen_call_id": "call_1"})
    state = SimpleNamespace(
        run=run,
        call={
            "terminal": True,
            "summary_state": "ready",
            "transcript_state": "ready",
            "end_reason": "caller_hangup",
            "agent_id": "agent_1",
            "published_version_id": "agent_1_v1",
            "realtime": {"features": {"recording": False}},
            "metadata": {"dograh_run_id": "7"},
        },
        saved=AsyncMock(),
        enqueue=AsyncMock(),
        failure=None,
    )

    async def request(_self, _method, path):
        if state.failure:
            raise state.failure
        return {"summary": "Booked."} if path.endswith("summary") else state.call

    monkeypatch.setattr(RasenAPI, "request", request)
    monkeypatch.setattr(
        rasen_results.db_client,
        "get_workflow_run_with_context",
        AsyncMock(return_value=(run, 1)),
    )
    monkeypatch.setattr(rasen_results.db_client, "update_workflow_run", state.saved)
    monkeypatch.setattr(rasen_results, "enqueue_rasen_results", state.enqueue)
    monkeypatch.setattr(
        rasen_results,
        "get_effective_ai_model_configuration_for_run",
        AsyncMock(return_value=SimpleNamespace(realtime=config())),
    )
    return state


async def test_the_summary_is_saved_on_the_run(results):
    await rasen_results.fetch_rasen_results({}, 7)
    saved = results.saved.await_args.kwargs["annotations"]
    assert saved["rasen_summary"] == "Booked."
    assert saved["rasen_call_id"] == "call_1"
    assert saved["rasen_agent_version_id"] == "agent_1_v1"
    assert saved["rasen_recording"] == "off"
    results.enqueue.assert_not_awaited()


async def test_a_call_of_another_run_is_not_copied(results):
    results.call["metadata"] = {"dograh_run_id": "8"}
    await rasen_results.fetch_rasen_results({}, 7)
    results.saved.assert_not_awaited()


async def test_a_call_that_lost_its_metadata_is_copied(results):
    results.call["metadata"] = None
    await rasen_results.fetch_rasen_results({}, 7)
    results.saved.assert_awaited_once()


async def test_a_text_run_gets_no_call_results(results):
    results.run.mode = "textchat"
    await rasen_results.fetch_rasen_results({}, 7)
    results.saved.assert_not_awaited()


async def test_a_summary_in_progress_is_read_again_and_then_given_up(results):
    results.call["summary_state"] = "pending"
    await rasen_results.fetch_rasen_results({}, 7, 1)
    results.enqueue.assert_awaited_once_with(7, 2)
    results.saved.assert_not_awaited()

    results.enqueue.reset_mock()
    await rasen_results.fetch_rasen_results({}, 7, rasen_results.MAX_ATTEMPTS)
    results.enqueue.assert_not_awaited()
    saved = results.saved.await_args.kwargs["annotations"]
    assert saved["rasen_summary_state"] == "pending"
    assert "rasen_summary" not in saved


async def test_a_failed_summary_read_keeps_the_rest_at_the_last_attempt(
    results, monkeypatch
):
    async def request(_self, _method, path):
        if path.endswith("summary"):
            raise RasenAPIError("no", status=503)
        return results.call

    monkeypatch.setattr(RasenAPI, "request", request)
    await rasen_results.fetch_rasen_results({}, 7, 1)
    results.enqueue.assert_awaited_once_with(7, 2)
    results.saved.assert_not_awaited()

    await rasen_results.fetch_rasen_results({}, 7, rasen_results.MAX_ATTEMPTS)
    saved = results.saved.await_args.kwargs["annotations"]
    assert saved["rasen_call_id"] == "call_1"
    assert saved["rasen_summary_state"] == "unread"
    assert "rasen_summary" not in saved


@pytest.mark.parametrize("status,retries", [(401, 0), (410, 0), (503, 1), (None, 1)])
async def test_only_failures_that_can_recover_are_retried(results, status, retries):
    results.failure = RasenAPIError("no", status=status)
    await rasen_results.fetch_rasen_results({}, 7)
    assert results.enqueue.await_count == retries
    results.saved.assert_not_awaited()


@pytest.mark.parametrize(
    "base_url, sample",
    [
        ("https://api.rasen.ai/v1", "https://app.rasen.ai/audio/voices/tara.mp3"),
        ("https://rasen.example.com/v1", None),
    ],
)
async def test_a_voice_has_its_sample_from_the_rasen_app_host(base_url, sample):
    from api.services.configuration.voice_catalog_adapters import (
        VoiceQuery,
        create_voice_catalog,
    )

    def answer(request):
        if request.url.path.endswith("/realtime/catalogue"):
            return httpx.Response(
                200, json={"languages": [{"code": "en", "voices": ["tara"]}]}
            )
        return httpx.Response(200, json={"items": [{"id": "tara", "name": "Tara"}]})

    catalog = create_voice_catalog("rasen_realtime", api_key="k", base_url=base_url)
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        (voice,) = await catalog.voices(client, VoiceQuery(language="en"))
    assert (voice.name, voice.preview_url) == ("Tara", sample)
