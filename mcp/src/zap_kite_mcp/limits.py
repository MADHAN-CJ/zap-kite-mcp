"""Limits that keep one user, or one address, from holding up the others."""

from __future__ import annotations

import math
import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from weakref import WeakValueDictionary

import anyio

WINDOW_S = 60.0


class Busy(RuntimeError):
    """No place to run a script became free in time."""


class CallLimit:
    """At most `per_minute` calls per user in any 60 seconds."""

    def __init__(self, per_minute: int) -> None:
        self.per_minute = per_minute
        self._calls: dict[str, deque[float]] = {}

    def take(self, user_id: str) -> int:
        """Count a call. 0 when it may go ahead, otherwise the seconds until the next one may."""
        now = time.monotonic()
        for user, calls in list(self._calls.items()):
            while calls and calls[0] <= now - WINDOW_S:
                calls.popleft()
            if not calls:
                del self._calls[user]
        calls = self._calls.setdefault(user_id, deque())
        if len(calls) >= self.per_minute:
            return max(1, math.ceil(calls[0] + WINDOW_S - now))
        calls.append(now)
        return 0


class RunSlots:
    """Places for scripts that run at the same time: `total` for everyone together and, with
    `per_user`, that many for one user. Waiting longer than `max_wait_s` raises Busy."""

    def __init__(
        self, total: int, per_user: int | None = None, max_wait_s: float | None = None
    ) -> None:
        self._total = anyio.Semaphore(total)
        self._per_user = per_user
        self._max_wait_s = max_wait_s
        # An entry disappears when none of the user's calls runs or waits any more.
        self._own: WeakValueDictionary[str, anyio.Semaphore] = WeakValueDictionary()

    @asynccontextmanager
    async def slot(self, user_id: str) -> AsyncIterator[float]:
        """Hold a place; gives the seconds spent waiting for it."""
        started = anyio.current_time()
        async with AsyncExitStack() as held:
            with anyio.move_on_after(self._max_wait_s) as waiting:
                if self._per_user is not None:
                    own = self._own.get(user_id)
                    if own is None:
                        own = self._own[user_id] = anyio.Semaphore(self._per_user)
                    # First the user's own place, so that a second script of the same user does
                    # not take a shared one while it waits.
                    await held.enter_async_context(own)
                await held.enter_async_context(self._total)
            if waiting.cancelled_caught:
                raise Busy
            yield anyio.current_time() - started
