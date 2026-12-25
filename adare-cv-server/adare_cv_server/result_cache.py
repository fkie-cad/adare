"""Per-frame cache of what a detection returned."""

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Executor
from typing import Any

log = logging.getLogger(__name__)


class ResultCache:
    """LRU of results per key, single-flight.

    The key must cover everything that determines the result (image bytes, engine,
    parameters), so that a hit returns exactly what a fresh run would. Concurrent
    requests for the same key await one computation. Results are shared with the
    cache: callers must not mutate them.
    """

    def __init__(self, name: str, maxsize: int, executor: Executor | None = None):
        self.name = name
        self.maxsize = maxsize
        self.executor = executor  # None: the default one of the event loop
        self._results: OrderedDict[str, Any] = OrderedDict()
        self._inflight: dict[str, asyncio.Future] = {}
        self.hits = 0
        self.misses = 0

    def clear(self) -> None:
        self._results.clear()
        self._inflight.clear()

    async def get_or_compute(
        self, key: str, compute: Callable[[], Any], keep: Callable[[Any], bool] = lambda _result: True
    ) -> Any:
        """The result for *key*, computed on the executor unless known; *keep* tells whether to store a new one."""
        if key in self._results:
            self._results.move_to_end(key)
            self.hits += 1
            log.info(f"{self.name} cache hit ({self.hits} hits / {self.misses} misses)")
            return self._results[key]

        loop = asyncio.get_running_loop()
        pending = self._inflight.get(key)
        # A future from another (finished) event loop - e.g. an earlier asyncio.run()
        # by an in-process caller - can never complete here; recompute instead.
        if pending is not None and pending.get_loop() is loop:
            self.hits += 1
            log.info(f"{self.name} cache: awaiting identical in-flight request")
            return await asyncio.shield(pending)

        self.misses += 1
        future = loop.run_in_executor(self.executor, compute)
        self._inflight[key] = future
        try:
            result = await asyncio.shield(future)
        finally:
            if self._inflight.get(key) is future:
                del self._inflight[key]
        if not keep(result):
            return result
        self._results[key] = result
        self._results.move_to_end(key)
        while len(self._results) > self.maxsize:
            self._results.popitem(last=False)
        return result
