"""The web process's memory watch: the hourly memory log line, and a restart
of the web worker when it has grown past a cap.

Under start.sh the web app runs as one worker under a gunicorn master. The
master holds the listening socket, so when the worker exits it starts a fresh
one while new requests wait in the socket's queue instead of failing. The
worker ends itself the same way a deploy ends it (SIGTERM): requests already
in flight finish first. Run any other way (plain uvicorn in development) the
cap is 0 and nothing is ever restarted.
"""

from __future__ import annotations

import asyncio
import os
import signal
import time
from collections.abc import Callable

from app.core.logging import get_logger
from app.core.process_memory import current_rss_mb, memory_log_line

logger = get_logger("web_memory")

CHECK_INTERVAL_SECONDS = 60


def _end_this_worker() -> None:
    os.kill(os.getpid(), signal.SIGTERM)


class WebMemoryWatch:
    def __init__(
        self,
        *,
        log_seconds: int,
        recycle_rss_mb: int,
        min_uptime_seconds: int,
        rss_reader: Callable[[], float | None] = current_rss_mb,
        clock: Callable[[], float] = time.monotonic,
        end_worker: Callable[[], None] = _end_this_worker,
    ) -> None:
        self.log_seconds = log_seconds
        self.recycle_rss_mb = recycle_rss_mb
        self.min_uptime_seconds = min_uptime_seconds
        self._rss_reader = rss_reader
        self._clock = clock
        self._end_worker = end_worker
        self._started_at = clock()
        self._last_log: float | None = None
        self.recycling = False

    @property
    def enabled(self) -> bool:
        return self.log_seconds > 0 or self.recycle_rss_mb > 0

    def check(self) -> None:
        """One look at memory: log it when an hour (or log_seconds) has
        passed, and end this worker once it is over the cap."""
        if self.recycling:
            return
        now = self._clock()
        rss = self._rss_reader()
        if self.log_seconds > 0 and (
            self._last_log is None or now - self._last_log >= self.log_seconds
        ):
            logger.info(memory_log_line("web", rss))
            self._last_log = now
        if (
            self.recycle_rss_mb > 0
            and rss is not None
            and rss > self.recycle_rss_mb
            and now - self._started_at >= self.min_uptime_seconds
        ):
            self.recycling = True
            logger.info(
                "memory web: rss=%.0fMB is over %dMB; recycling the web worker",
                rss,
                self.recycle_rss_mb,
            )
            self._end_worker()

    async def run_forever(self) -> None:
        while True:
            self.check()
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)
