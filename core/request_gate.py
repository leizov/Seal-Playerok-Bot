from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from contextlib import asynccontextmanager, contextmanager
from typing import AsyncIterator, Iterator


_now = time.monotonic
_sleep = asyncio.sleep


class _Waiter:
    __slots__ = ("event", "loop", "future", "granted", "cancelled")

    def __init__(self, loop: asyncio.AbstractEventLoop | None = None):
        self.loop = loop
        self.event = None if loop is not None else threading.Event()
        self.future: asyncio.Future | None = None
        self.granted = False
        self.cancelled = False


def _running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


class RequestGate:
    """
    Общий лимит запросов к Playerok между всеми потоками и event loop'ами.
    Запросы получают слот по очереди; при 429/502/503 от Playerok все клиенты
    встают на общую паузу вместо параллельных повторных ударов.

    Синхронный `hold()` реентерабелен в пределах одного потока.
    """

    def __init__(self, max_concurrent_requests: int = 1, min_interval: float = 0.0):
        if max_concurrent_requests < 1:
            raise ValueError("max_concurrent_requests должен быть не меньше 1")
        if min_interval < 0:
            raise ValueError("min_interval не может быть отрицательным")
        self.max_concurrent_requests = max_concurrent_requests
        self.min_interval = float(min_interval)
        self._lock = threading.Lock()
        self._waiters: deque[_Waiter] = deque()
        self._active = 0
        self._pause_until = 0.0
        self._next_start = 0.0
        self._sync_holders: dict[int, int] = {}
        self._loop_holders: dict[int, int] = {}

    @property
    def active(self) -> int:
        return self._active

    def _delay(self, now: float) -> float:
        return max(self._pause_until - now, self._next_start - now, 0.0)

    def _take(self, now: float) -> None:
        self._active += 1
        self._next_start = now + self.min_interval

    def _free_now(self, now: float) -> bool:
        return not self._waiters and self._active < self.max_concurrent_requests and self._delay(now) == 0.0

    def _dispatch(self) -> None:
        wake: list[_Waiter] = []
        with self._lock:
            now = _now()
            while self._waiters and self._active < self.max_concurrent_requests and self._delay(now) == 0.0:
                waiter = self._waiters.popleft()
                if waiter.cancelled:
                    continue
                self._take(now)
                waiter.granted = True
                wake.append(waiter)
            if self._waiters and self._active < self.max_concurrent_requests:
                wake.append(self._waiters[0])
        for waiter in wake:
            self._wake(waiter)

    def _wake(self, waiter: _Waiter) -> None:
        if waiter.event is not None:
            waiter.event.set()
            return
        try:
            waiter.loop.call_soon_threadsafe(self._resolve, waiter)
        except RuntimeError:
            with self._lock:
                granted, waiter.cancelled = waiter.granted, True
            if granted:
                self._release_slot()

    @staticmethod
    def _resolve(waiter: _Waiter) -> None:
        if waiter.future is not None and not waiter.future.done():
            waiter.future.set_result(None)

    def _release_slot(self) -> None:
        with self._lock:
            if self._active > 0:
                self._active -= 1
        self._dispatch()

    def pause(self, seconds: float) -> None:
        """Ставит все запросы через шлюз на общую паузу (например, при 429/502/503)."""
        with self._lock:
            self._pause_until = max(self._pause_until, _now() + max(float(seconds), 0.0))

    def remaining_pause(self) -> float:
        """Сколько секунд осталось до конца общей паузы."""
        return max(self._pause_until - _now(), 0.0)

    def acquire(self) -> None:
        tid = threading.get_ident()
        with self._lock:
            if tid in self._sync_holders:
                self._sync_holders[tid] += 1
                return
            loop = _running_loop()
            if loop is not None and self._loop_holders.get(id(loop)):
                raise RuntimeError(
                    "RequestGate.hold() вызван из event loop, который уже держит слот этого шлюза."
                )
            now = _now()
            if self._free_now(now):
                self._take(now)
                self._sync_holders[tid] = 1
                return
            waiter = _Waiter()
            self._waiters.append(waiter)
        try:
            while True:
                with self._lock:
                    if waiter.granted:
                        break
                    delay = self._delay(_now())
                    waiter.event.clear()
                waiter.event.wait(delay if delay > 0 else None)
                self._dispatch()
        except BaseException:
            with self._lock:
                granted, waiter.cancelled = waiter.granted, True
            if granted:
                self._release_slot()
            raise
        with self._lock:
            self._sync_holders[tid] = 1

    def release(self) -> None:
        tid = threading.get_ident()
        with self._lock:
            depth = self._sync_holders.get(tid)
            if depth is None:
                return
            if depth > 1:
                self._sync_holders[tid] = depth - 1
                return
            del self._sync_holders[tid]
        self._release_slot()

    @contextmanager
    def hold(self) -> Iterator[None]:
        self.acquire()
        try:
            yield
        finally:
            self.release()

    async def acquire_async(self) -> None:
        loop = asyncio.get_running_loop()
        with self._lock:
            now = _now()
            if self._free_now(now):
                self._take(now)
                self._loop_holders[id(loop)] = self._loop_holders.get(id(loop), 0) + 1
                return
            waiter = _Waiter(loop)
            self._waiters.append(waiter)
        try:
            while True:
                with self._lock:
                    if waiter.granted:
                        break
                    delay = self._delay(_now())
                    waiter.future = loop.create_future()
                if delay > 0:
                    await _sleep(delay)
                else:
                    await waiter.future
                self._dispatch()
        except BaseException:
            with self._lock:
                granted, waiter.cancelled = waiter.granted, True
            if granted:
                self._release_slot()
            raise
        with self._lock:
            self._loop_holders[id(loop)] = self._loop_holders.get(id(loop), 0) + 1

    def release_async(self) -> None:
        loop = _running_loop()
        key = id(loop) if loop is not None else None
        with self._lock:
            if key in self._loop_holders:
                self._loop_holders[key] -= 1
                if self._loop_holders[key] <= 0:
                    del self._loop_holders[key]
        self._release_slot()

    @asynccontextmanager
    async def hold_async(self) -> AsyncIterator[None]:
        await self.acquire_async()
        try:
            yield
        finally:
            self.release_async()


_default_gate: RequestGate | None = None
_default_gate_lock = threading.Lock()


def get_default_request_gate() -> RequestGate:
    global _default_gate
    if _default_gate is None:
        with _default_gate_lock:
            if _default_gate is None:
                _default_gate = RequestGate(max_concurrent_requests=1, min_interval=0.0)
    return _default_gate
