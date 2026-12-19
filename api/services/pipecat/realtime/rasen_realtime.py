"""Rasen Realtime: the OpenAI Realtime protocol plus Rasen's own session fields.

Differences from the OpenAI service:

- **The agent is resolved at connection time.** It is the Rasen agent of the
  call's Dograh workflow and settings; the first call with new settings makes it
  (see ``rasen_api``).
- **Sends are paced** below Rasen's limit of 200 messages a second.
- **A lost connection ends the call.** Rasen has no resume, so without this the
  caller would stay on a silent line. The end of the agent's call time
  (close 1000 ``max_duration_reached``) ends it as a normal duration end.
- **No voice in the session.** The Rasen agent owns the voice, and Rasen refuses
  a session that asks for a different one. The noise level and the patience go
  with each session.
- **The Dograh run id travels as call metadata** in ``session.rasen``, so a call
  can be found from either side.
- **The Rasen call id is reported** through ``on_rasen_call_started``.
- **The call is checked before anything is sent.** Rasen fixes the agent version
  and what it keeps of a call when the call starts. Dograh reads both from the
  call. If they are not the expected ones, for example after somebody changed the
  agent in Rasen, it looks at the agent again and opens one more call, or ends
  with the reason. Until the check passes nothing goes to Rasen; the last second
  of caller audio is held and then sent.
"""

import asyncio
import json
import time
from collections import deque
from typing import Any

from loguru import logger
from websockets.asyncio.client import connect as websocket_connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from api.services.pipecat.realtime.openai_realtime import DograhOpenAIRealtimeLLMService
from api.services.pipecat.realtime.rasen_api import (
    RasenAgent,
    RasenAgentSpec,
    RasenAPI,
    RasenAPIError,
)
from pipecat.frames.frames import CancelWorkerFrame
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.openai.realtime import events
from pipecat.services.openai.realtime.llm import OpenAIRealtimeLLMService
from pipecat.utils.enums import EndTaskReason

START_TIMEOUT = 15  # seconds to the checked session; Dograh waits 20 for it
CALL_CHECK_TIMEOUT = 5  # seconds for the read of the call, inside START_TIMEOUT
_HELD_AUDIO = 50  # caller audio kept while the call is checked: 1 s in 20 ms frames
# Rasen refuses more than 200 client messages in any second and ends the call.
# Caller audio held at the start of a call can come as one burst, so every send
# is paced below that limit, in order.
_SEND_CAP = 180
_now = time.monotonic
_sleep = asyncio.sleep
_DURATION_CLOSE = "1000 max_duration_reached"


class _WrongVersion(RasenAPIError):
    """Rasen did not start the call with the expected version of the agent."""


def _refusal(exc: InvalidStatus) -> RasenAPIError:
    status = exc.response.status_code
    try:
        error = json.loads(exc.response.body or b"")["error"]
        code, message = str(error["code"]), str(error["message"])
    except (ValueError, KeyError, TypeError):
        code, message = "", "Rasen refused the connection."
    return RasenAPIError(f"HTTP {status} {code}: {message}", status=status, code=code)


class _RasenConnection(OpenAIRealtimeLLMService):
    """The connection itself, below Dograh's background-connection handling."""

    def __init__(
        self,
        *,
        rasen_api: RasenAPI,
        agent_spec: RasenAgentSpec,
        rasen_session: dict[str, Any],
        noise_reduction: dict[str, Any] | None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._rasen_api = rasen_api
        self._agent_spec = agent_spec
        self._rasen_session = rasen_session
        self._noise_reduction = noise_reduction
        self._socket_url = self.base_url.split("?", 1)[0]
        self.rasen_call_id: str | None = None
        # Messages held until the call is checked; None once they may go.
        self._held: list[dict] | None = []
        self._sent_at: deque[float] = deque()
        self._send_lock = asyncio.Lock()
        self._register_event_handler("on_rasen_call_started")

    async def _open_call(self, publish: bool = False) -> str:
        """Open a checked call on the workflow's agent; returns its first event."""
        agent = await self._rasen_api.agent_for_call(self._agent_spec, publish)
        try:
            self._websocket = await websocket_connect(
                uri=f"{self._socket_url}?model=rasen-realtime-{agent.id}",
                additional_headers=await self._auth_headers(),
            )
        except InvalidStatus as exc:
            if exc.response.status_code in (404, 409):
                raise _WrongVersion(str(_refusal(exc))) from exc  # not live any more
            raise
        # The shared event models drop Rasen's fields, so the first event is read
        # here for the call id and then handled as usual.
        first = await self._websocket.recv()
        created = json.loads(first)
        if created.get("type") != "session.created":
            raise RasenAPIError(
                "Rasen did not start the session: "
                f"{(created.get('error') or {}).get('code') or created.get('type')}"
            )
        self.rasen_call_id = created["session"].get("rasen", {}).get("call_id")
        logger.info(f"{self}: Rasen call {self.rasen_call_id}")
        await self._check_call(agent)
        return first

    async def _connect(self):
        if self._websocket:
            return
        self._held = []  # every new socket is checked
        try:
            async with asyncio.timeout(START_TIMEOUT):
                try:
                    first = await self._open_call()
                except _WrongVersion:
                    # Another version went live: publish these settings again, once.
                    await self._close_socket()
                    first = await self._open_call(publish=True)
                await self._release_held()
            await self._call_event_handler("on_rasen_call_started", self.rasen_call_id)
            self._receive_task = self.create_task(self._receive_task_handler())
            await self._handle_evt_session_created(events.parse_server_event(first))
        except Exception as exc:  # noqa: BLE001 - every failure ends the call the same way
            if isinstance(exc, InvalidStatus):
                exc = _refusal(exc)
            elif isinstance(exc, TimeoutError):
                exc = RasenAPIError("Rasen did not start the call in time.")
            await self._close_socket()
            await self.push_error(
                error_msg=f"Error connecting to Rasen: {exc}",
                exception=exc,
                force_treat_as_permanent=True,
            )

    async def _close_socket(self):
        socket, self._websocket = self._websocket, None
        if socket:
            await socket.close()

    async def _check_call(self, agent: RasenAgent):
        """Refuse a call that Rasen started with other settings than the saved ones."""
        if not self.rasen_call_id:
            raise RasenAPIError("Rasen did not name the call, so it cannot be checked.")
        async with asyncio.timeout(CALL_CHECK_TIMEOUT):
            call = await self._rasen_api.request("GET", f"/calls/{self.rasen_call_id}")
        features = (call.get("realtime") or {}).get("features") or {}
        if call.get("published_version_id") != agent.version or any(
            features.get(name) is not self._agent_spec.features[name]
            for name in ("recording", "transcript", "summary")
        ):
            raise _WrongVersion(
                "Rasen did not start the call with the settings of this Dograh agent. "
                "Another call changed the agent at the same moment. Try again."
            )

    async def _release_held(self):
        # Audio that arrives during the release goes behind what is held.
        while self._held:
            await self._send(self._held.pop(0))
        self._held = None

    def _hold(self, realtime_message) -> None:
        held = self._held
        assert held is not None
        held.append(realtime_message)
        audio = [m for m in held if m.get("type") == "input_audio_buffer.append"]
        if len(audio) > _HELD_AUDIO:
            held.remove(audio[0])  # the oldest caller audio goes first

    async def _ws_send(self, realtime_message):
        if realtime_message.get("type") == "session.update":
            session = realtime_message["session"]
            (session.get("audio") or {}).pop("output", None)
            # Rasen takes the agent from the connection address.
            session.pop("model", None)
            if self._rasen_session:
                session["rasen"] = self._rasen_session
            if self._noise_reduction is not None:
                audio = session.setdefault("audio", {}).setdefault("input", {})
                # A strength of 0 is no filter.
                strength = self._noise_reduction["strength"]
                audio["noise_reduction"] = self._noise_reduction if strength else None
        if self._disconnecting or self._websocket is None:
            return
        if self._held is not None:
            self._hold(realtime_message)  # the call is not checked yet
            return
        await self._send(realtime_message)

    async def _send(self, realtime_message):
        async with self._send_lock:  # first come, first sent
            await self._pace()
            if self._disconnecting or self._websocket is None:
                return
            try:
                await self._websocket.send(json.dumps(realtime_message))
            except ConnectionClosed:
                pass  # the reader reports the end of the session, once

    async def _pace(self) -> None:
        """Wait until one more message stays under the limit of the last second."""
        while True:
            now = _now()
            while self._sent_at and self._sent_at[0] <= now - 1:
                self._sent_at.popleft()
            if len(self._sent_at) < _SEND_CAP:
                self._sent_at.append(now)
                return
            await _sleep(self._sent_at[0] + 1 - now)

    async def set_usable(self, is_usable: bool):
        # A failed session is not opened again, so the new prompt that Pipecat
        # sends next must not take back the verdict that ends the call.
        if not is_usable:
            await super().set_usable(False)


class DograhRasenRealtimeLLMService(DograhOpenAIRealtimeLLMService, _RasenConnection):
    """Rasen Realtime with Dograh engine integration. See module docstring."""

    async def _handle_evt_error(self, evt):
        # The reader ends after this event and reports it, once.
        self._session_error = f"{evt.error.code}: {evt.error.message}"

    async def _receive_task_handler(self):
        self._session_error = None
        reason = "no reason given"
        try:
            # Returns on a clean close and after an error event.
            await super()._receive_task_handler()
        except ConnectionClosed as exc:
            reason = str(exc)
        except Exception as exc:  # noqa: BLE001 - nobody reads the session any more
            logger.exception(f"{self}: reading the Rasen session failed")
            reason = type(exc).__name__
        socket = self._websocket
        if self._disconnecting or socket is None:
            return
        if self._session_error:
            reason = self._session_error
        elif getattr(socket, "close_code", None) is not None:
            reason = f"{socket.close_code} {socket.close_reason}".strip()
        self._websocket = None  # nothing more is sent
        try:
            if reason == _DURATION_CLOSE:
                # The agent's call time is over: a normal end, not a failure.
                await self.push_frame(
                    CancelWorkerFrame(
                        reason=EndTaskReason.CALL_DURATION_EXCEEDED.value
                    ),
                    FrameDirection.UPSTREAM,
                )
                return
            await self.push_error(
                error_msg=f"Rasen ended the session: {reason}",
                force_treat_as_permanent=True,
            )
        finally:
            await socket.close()
