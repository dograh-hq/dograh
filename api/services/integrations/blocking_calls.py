"""Run synchronous third-party SDK calls without sharing the event loop's executor.

``asyncio.to_thread`` uses the loop's default executor, which also resolves
every hostname (``loop.getaddrinfo``). A third-party SDK that blocks for hours
(for example by honouring a long ``Retry-After``) therefore occupies a slot that
DNS needs, and enough of them stop every new Redis, Postgres and HTTP
connection in the process. Default-executor threads are also joined at
interpreter exit, so a dying worker hangs until the call returns.

Calls made here run on their own daemon threads, capped per event loop. A slot
is released only when the thread actually finishes, so a caller that times out
cannot leak threads past the cap; while the cap is reached, further calls wait
for a slot instead of starting another thread.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import threading
import weakref
from collections.abc import Callable
from typing import Any, TypeVar

T = TypeVar("T")

# Bounds the threads a degraded third party can hold. It is a per-process cap
# shared by every integration call, sized above one completion's own fan-out.
MAX_CONCURRENT_INTEGRATION_CALLS = 16

_slots: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


def _loop_slots(loop: asyncio.AbstractEventLoop) -> asyncio.Semaphore:
    slots = _slots.get(loop)
    if slots is None:
        slots = asyncio.Semaphore(MAX_CONCURRENT_INTEGRATION_CALLS)
        _slots[loop] = slots
    return slots


async def run_integration_call(
    func: Callable[..., T], /, *args: Any, **kwargs: Any
) -> T:
    """Run ``func`` on a daemon thread and await its result.

    Context variables are copied, as ``asyncio.to_thread`` does, so log records
    keep their run and organization ids.
    """
    loop = asyncio.get_running_loop()
    slots = _loop_slots(loop)
    await slots.acquire()
    future: asyncio.Future[T] = loop.create_future()
    call = functools.partial(contextvars.copy_context().run, func, *args, **kwargs)

    def settle(result: Any, error: BaseException | None) -> None:
        slots.release()
        if future.done():
            return
        if error is None:
            future.set_result(result)
        else:
            future.set_exception(error)

    def deliver(result: Any, error: BaseException | None) -> None:
        try:
            loop.call_soon_threadsafe(settle, result, error)
        except RuntimeError:
            # The loop is closed: the worker is exiting and nobody is waiting.
            pass

    def run() -> None:
        try:
            result = call()
        except BaseException as error:  # noqa: BLE001 - handed to the awaiting task
            deliver(None, error)
        else:
            deliver(result, None)

    try:
        threading.Thread(target=run, name="integration-call", daemon=True).start()
    except BaseException:
        slots.release()
        raise
    return await future
