"""Rasen's public REST API, as far as the realtime provider needs it.

A Rasen agent, not a call, owns the language, the voice and what Rasen keeps
after a call. Dograh keeps one Rasen agent for each Dograh workflow. When these
settings change in Dograh, the next call publishes a new version of that agent.
The other settings of the form go with each call.

The agent is found by a resource key that names the workflow, so every worker
finds the same one. Its id, its version and the settings of that version are
cached, so only the first call after a change waits for Rasen. A call takes the
version that is live when it starts, and Rasen cannot pin one, so each call then
checks that Rasen started it with the expected version (see ``rasen_realtime``).
"""

import asyncio
import hashlib
import json
import random
import uuid
from dataclasses import asdict, dataclass
from typing import Any, NamedTuple

import httpx
from loguru import logger
from redis.asyncio import Redis
from redis.exceptions import RedisError

from api.constants import REDIS_URL
from api.utils.url_security import user_http_client

_AGENT_CACHE_SECONDS = 7 * 24 * 3600
# The language code of the form, the name that creation takes, and the code that
# a published agent shows.
_LANGUAGES = {
    "en": ("english", "en"),
    "en-US": ("english_us", "en-US"),
    "hi": ("hindi", "hi"),
    "hi-en": ("hinglish", "hinglish"),
}
# Another call changes the same agent at the same moment.
_CONFLICTS = {
    "resource_key_conflict",
    "draft_conflict",
    "stale_revision",
    "idempotency_in_progress",
}
_PUBLISH_TRIES = 6
_RATE_LIMIT_WAIT_SECONDS = 3
_locks: dict[str, asyncio.Lock] = {}


class RasenAPIError(Exception):
    """A refusal whose message is safe to show to the configuration's owner."""

    def __init__(self, message: str, *, status: int | None = None, code: str = ""):
        super().__init__(message)
        self.status = status
        self.code = code


class RasenAgent(NamedTuple):
    id: str
    version: str


@dataclass(frozen=True)
class RasenAgentSpec:
    """A Dograh workflow, and the settings that only a Rasen agent can hold."""

    workflow: str
    workflow_name: str
    language: str
    voice: str | None
    recording: bool
    transcript: bool
    summary: bool

    @classmethod
    def from_config(cls, config, workflow: str, workflow_name: str) -> "RasenAgentSpec":
        return cls(
            workflow=workflow,
            workflow_name=workflow_name,
            language=config.language,
            voice=config.voice or None,
            recording=config.save_recording,
            transcript=config.save_transcript,
            summary=config.save_summary,
        )

    @property
    def digest(self) -> str:
        """The settings alone, without the workflow."""
        settings = asdict(self)
        del settings["workflow"], settings["workflow_name"]
        text = json.dumps(settings, sort_keys=True)
        return hashlib.sha256(text.encode()).hexdigest()[:16]

    @property
    def resource_key(self) -> str:
        return f"dograh-wf-{self.workflow}"

    @property
    def features(self) -> dict[str, bool]:
        return {
            "recording": self.recording,
            "transcript": self.transcript,
            "summary": self.summary,
            # Dograh does these itself.
            "extraction": False,
            "webhooks": False,
            "analysis": False,
        }

    def matches(self, version: dict[str, Any]) -> bool:
        """True when a published version has these settings. Rasen shows the
        voice it took for the default, so no voice here accepts any."""
        settings = version.get("settings") or {}
        features = settings.get("features") or {}
        return (
            self.voice in (None, (version.get("voice") or {}).get("voice_id"))
            and settings.get("language") == _LANGUAGES[self.language][1]
            and all(features.get(k) == v for k, v in self.features.items())
        )

    @property
    def create_body(self) -> dict[str, Any]:
        name = self.workflow_name.strip()[:80] or "Agent"
        return {
            "name": f"{name} (Dograh {self.workflow[:8]})",
            "description": (
                f"Created by Dograh for the agent '{name}'. Dograh publishes a new "
                "version when the language, the voice or the storage settings of "
                "that agent change in Dograh."
            ),
            "kind": "realtime",
            "resource_key": self.resource_key,
            "initial_draft": {
                "settings": {
                    "language": _LANGUAGES[self.language][0],
                    "features": self.features,
                },
                # None is the default voice of the language.
                "voice": {"voice_id": self.voice},
            },
        }

    @property
    def draft_patch(self) -> dict[str, Any]:
        return {
            "settings": {
                "language": _LANGUAGES[self.language][1],
                "features": self.features,
            },
            "voice": {"voice_id": self.voice},
        }


def _failure(response: httpx.Response) -> RasenAPIError:
    try:
        error = response.json()["error"]
        code, message = str(error["code"]), str(error["message"])
    except (ValueError, KeyError, TypeError):
        code, message = "", ""
    if response.status_code == 401:
        message = "The Rasen API key was rejected. Check the key."
    elif code == "realtime_agent_limit_reached":
        message = (
            "The Rasen workspace holds the most Realtime agents it can, so Dograh "
            "cannot add the one for this agent. Archive agents in Rasen that you no "
            "longer use, then try again."
        )
    elif not message:
        message = f"Rasen answered with HTTP {response.status_code}."
    return RasenAPIError(message, status=response.status_code, code=code)


class RasenAPI:
    def __init__(self, api_key: str, base_url: str):
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        body: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        for last in (False, True):
            try:
                async with user_http_client(timeout=15) as client:
                    response = await client.request(
                        method,
                        f"{self._base_url}{path}",
                        params=params,
                        json=body,
                        headers={
                            "Authorization": f"Bearer {self._api_key}",
                            **(headers or {}),
                        },
                    )
            except httpx.HTTPError as exc:
                raise RasenAPIError("Could not reach Rasen. Try again.") from exc
            # A short wait for Rasen's request limit, once.
            wait = response.headers.get("retry-after", "")
            if response.status_code != 429 or last or not wait.isdigit():
                break
            if int(wait) > _RATE_LIMIT_WAIT_SECONDS:
                break
            await asyncio.sleep(int(wait))
        if response.status_code >= 400:
            raise _failure(response)
        try:
            return response.json()
        except ValueError as exc:
            raise RasenAPIError("Rasen sent an answer that is not valid.") from exc

    async def agent_for_call(
        self, spec: RasenAgentSpec, publish: bool = False
    ) -> RasenAgent:
        """The workflow's Rasen agent, with these settings as its live version.

        ``publish`` is for a call that Rasen started with another version: it
        puts the settings on the agent again, whatever the cache says.
        """
        key = self._cache_key(spec)
        # Calls of one workflow that start together wait for the first one, so
        # they do not edit the same draft.
        async with _locks.setdefault(key, asyncio.Lock()):
            cached = (await _cache_get(key) or "").split()
            if len(cached) == 3 and cached[2] == spec.digest and not publish:
                return RasenAgent(cached[0], cached[1])
            # Other settings in the cache mean that they changed in Dograh.
            agent = await self._agent(spec, write=publish or len(cached) == 3)
            await _cache_set(key, " ".join((*agent, spec.digest)))
            return agent

    def _cache_key(self, spec: RasenAgentSpec) -> str:
        # The key belongs to one Rasen workspace, so it separates workspaces.
        owner = hashlib.sha256(f"{self._base_url}\n{self._api_key}".encode())
        return f"rasen:agent:{owner.hexdigest()[:32]}:{spec.resource_key}"

    async def _lookup(self, spec: RasenAgentSpec) -> dict[str, Any] | None:
        found = await self.request(
            "GET",
            "/agents",
            params={"kind": "realtime", "resource_key": spec.resource_key},
        )
        return found["items"][0] if found["items"] else None

    async def _agent(self, spec: RasenAgentSpec, write: bool) -> RasenAgent:
        """Each step leaves a state that the next try, or another call that does
        the same, continues from. Without ``write``, a live version that already
        has the settings is used as it is."""
        for attempt in range(_PUBLISH_TRIES):
            if attempt:
                # Callers that collided must not collide again in step.
                await asyncio.sleep(0.2 * attempt * (0.5 + random.random()))
            try:
                agent = await self._lookup(spec)
                if agent is None:
                    agent = await self._change("POST", "/agents", spec.create_body)
                if agent.get("state") not in ("draft", "live"):
                    raise RasenAPIError(
                        f"The Rasen agent '{agent.get('name')}' of this Dograh agent "
                        f"is {agent.get('state')}. Make it live in Rasen again."
                    )
                path = f"/agents/{agent['id']}"
                live = agent.get("live_version_id") if agent["state"] == "live" else ""
                # After a collision, the other call can have published these
                # settings already. No voice means the default one, which a
                # version does not name, so that case always goes on to the draft.
                if live and spec.voice and (attempt or not write):
                    version = await self.request("GET", f"{path}/versions/{live}")
                    if spec.matches(version):
                        return RasenAgent(agent["id"], live)
                draft = await self.request("GET", f"{path}/draft")
                draft = await self._change(
                    "PATCH", f"{path}/draft", spec.draft_patch, draft["revision"]
                )
                if live:
                    # Rasen compares the draft with the live version.
                    diff = await self.request("GET", f"{path}/draft/diff")
                    if diff["draft_revision"] != draft["revision"]:
                        continue  # another call edited the draft after this one
                    if not diff["changes"]:
                        return RasenAgent(agent["id"], diff["base_version_id"])
                published = await self._change(
                    "POST", f"{path}/publish", revision=draft["revision"]
                )
                return RasenAgent(agent["id"], published["live_version_id"])
            except RasenAPIError as exc:
                if exc.code not in _CONFLICTS:
                    raise
        raise RasenAPIError(
            "Rasen could not publish the settings of this Dograh agent. Another call "
            "changed the agent at the same moment. Try again."
        )

    async def _change(
        self, method: str, path: str, body: dict | None = None, revision: str = ""
    ) -> dict[str, Any]:
        # A fresh key for each request: the resource key and the revision already
        # keep a repeated request from doing something twice.
        headers = {"Idempotency-Key": uuid.uuid4().hex}
        if revision:
            headers["If-Match"] = revision
        return await self.request(method, path, body=body, headers=headers)


def _redis() -> Redis:
    return Redis.from_url(REDIS_URL, decode_responses=True, socket_timeout=1)


async def _cache_get(key: str) -> str | None:
    try:
        async with _redis() as redis:
            return await redis.get(key)
    except RedisError as exc:
        logger.warning(f"Rasen agent cache read failed: {type(exc).__name__}")
        return None


async def _cache_set(key: str, value: str) -> None:
    try:
        async with _redis() as redis:
            await redis.set(key, value, ex=_AGENT_CACHE_SECONDS)
    except RedisError as exc:
        logger.warning(f"Rasen agent cache write failed: {type(exc).__name__}")
