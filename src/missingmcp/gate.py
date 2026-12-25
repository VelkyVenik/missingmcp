from __future__ import annotations
import asyncio


class HeavyCallGate:
    """Queue for tool calls that burn CPU for seconds (FIT parsing in the garmin
    worker): at most `per_key` at once for one account and `total` across the
    node. On 2026-12-24 a handful of accounts ran up to 69 of them at the same
    time; workers could no longer boot within their startup budget and the
    gateway went down.

    An account takes its own slot before it queues for a shared one, so it holds
    at most `per_key` places in the shared (FIFO) queue and a burst from one
    account can't push the others back. A limit of 0 means no limit."""

    def __init__(self, per_key: int, total: int, wait_s: float):
        self._per_key = per_key
        self._total = asyncio.Semaphore(total) if total > 0 else None
        self._wait_s = wait_s
        self._keys: dict[str, list] = {}   # key -> [semaphore, holders + waiters]

    async def acquire(self, key: str) -> bool:
        """Wait for a slot. False when none came free in time; True obliges the
        caller to `release(key)` exactly once."""
        entry = self._keys.setdefault(key, [asyncio.Semaphore(self._per_key or 1), 0])
        entry[1] += 1
        acquired = False
        try:
            async with asyncio.timeout(self._wait_s):
                if self._per_key > 0:
                    await entry[0].acquire()
                try:
                    if self._total is not None:
                        await self._total.acquire()
                except BaseException:
                    if self._per_key > 0:
                        entry[0].release()
                    raise
            acquired = True
            return True
        except TimeoutError:
            return False
        finally:
            if not acquired:
                self._forget(key)

    def release(self, key: str) -> None:
        if self._total is not None:
            self._total.release()
        if self._per_key > 0:
            self._keys[key][0].release()
        self._forget(key)

    def _forget(self, key: str) -> None:
        entry = self._keys[key]
        entry[1] -= 1
        if entry[1] == 0:
            del self._keys[key]


class ReleasingResponse:
    """ASGI wrapper that calls `release` once the response is over, however it
    ends. A StreamingResponse's own generator can't be trusted with that: when
    the client is gone before the first chunk it never starts, so its `finally`
    never runs — and a lost slot would lock the account out until a restart."""

    def __init__(self, response, release):
        self._response = response
        self._release = release

    async def __call__(self, scope, receive, send) -> None:
        try:
            await self._response(scope, receive, send)
        finally:
            self._release()
