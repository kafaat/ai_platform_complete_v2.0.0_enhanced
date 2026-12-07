"""Finish the current claimed unit and its settlement before honoring shutdown."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from contextvars import ContextVar
from threading import Event
from typing import TypeVar

_STOP: ContextVar[Event | None] = ContextVar("cdse_recovery_stop", default=None)
_T = TypeVar("_T")


def stop_requested() -> bool:
    signal = _STOP.get()
    return signal is not None and signal.is_set()


class RecoveryStopped(Exception):
    """The current unit is settled; leave the unstarted remainder recoverable."""


def checkpoint() -> None:
    if stop_requested():
        raise RecoveryStopped()


async def finish_claim(work: Awaitable[_T]) -> _T:
    """Keep the caller's DB ownership until work has recorded its outcome.

    Cancellation of an asyncio task cannot stop native processing in to_thread.
    Shield the claimed operation, signal a stop between units, and drain its
    result/hold settlement. Repeated cancellation must not cancel that drain.
    The ContextVar copies the same thread-safe event into native worker threads.
    """
    signal = Event()

    async def bound():
        token = _STOP.set(signal)
        try:
            return await work
        finally:
            _STOP.reset(token)

    task = asyncio.create_task(bound())
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
            signal.set()
            if task.cancelled():
                raise
        except BaseException as exc:
            if cancelled:
                # Do not turn a requested shutdown into another polling cycle if
                # settlement itself failed; reclaim still belongs to the DB owner.
                raise asyncio.CancelledError() from exc
            raise
        else:
            if cancelled:
                raise asyncio.CancelledError()
            return result
