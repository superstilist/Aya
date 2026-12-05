"""Bridge synchronous call sites onto one shared asyncio event loop.

Aya mixes a blocking TDLib thread (``aya.telegram.autoreply``) and background
worker threads (``aya.media.telegram_import``) with async I/O such as the
embedding client. Calling ``asyncio.run`` from those threads creates a brand
new loop — and therefore a brand new ``httpx`` connection pool — for every
single call, and raises ``RuntimeError`` outright if the thread happens to be
inside a running loop.

``run_coroutine_sync`` funnels every such call through a single lazily created
background loop so connections are reused and ordering is deterministic.
"""

from __future__ import annotations

import asyncio
import atexit
import threading
from collections.abc import Coroutine
from typing import Any, TypeVar

_T = TypeVar("_T")

_loop: asyncio.AbstractEventLoop | None = None
_loop_thread: threading.Thread | None = None
_lock = threading.RLock()


def _ensure_loop() -> asyncio.AbstractEventLoop:
    global _loop, _loop_thread
    with _lock:
        if _loop is not None and _loop_thread is not None and _loop_thread.is_alive():
            return _loop
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def _run() -> None:
            asyncio.set_event_loop(loop)
            loop.call_soon(ready.set)
            loop.run_forever()

        thread = threading.Thread(
            target=_run, name="aya-async-bridge", daemon=True
        )
        thread.start()
        ready.wait(timeout=5.0)
        _loop = loop
        _loop_thread = thread
        return loop


def run_coroutine_sync(coro: Coroutine[Any, Any, _T], *, timeout: float | None = None) -> _T:
    """Run ``coro`` to completion from synchronous code, on the shared loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        in_running_loop = False
    else:
        in_running_loop = True

    if in_running_loop:
        # A loop already owns this thread, so blocking on it would deadlock.
        # Run in a short-lived thread instead.
        result: list[_T] = []
        error: list[BaseException] = []

        def _runner() -> None:
            try:
                result.append(asyncio.run(coro))
            except BaseException as exc:  # noqa: BLE001 - re-raised below
                error.append(exc)

        thread = threading.Thread(target=_runner, daemon=True)
        thread.start()
        thread.join(timeout)
        if error:
            raise error[0]
        return result[0]

    loop = _ensure_loop()
    future = asyncio.run_coroutine_threadsafe(coro, loop)
    return future.result(timeout)


def _shutdown() -> None:
    global _loop, _loop_thread
    with _lock:
        loop, thread = _loop, _loop_thread
        _loop = None
        _loop_thread = None
    if loop is not None and thread is not None and thread.is_alive():
        loop.call_soon_threadsafe(loop.stop)


atexit.register(_shutdown)

__all__ = ["run_coroutine_sync"]
