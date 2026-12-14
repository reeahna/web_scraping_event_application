"""The web process's memory watch: the hourly memory log line, and a restart
of the web worker when it has grown past a cap.

Under start.sh the web app runs as one worker under a gunicorn master. The
master holds the listening socket, so when the worker exits it starts a fresh
one, forked from the preloaded master in well under a second
(app/core/gunicorn_conf.py), while new requests wait in the socket's queue
instead of failing. The worker ends itself the way a deploy ends it (SIGTERM).

While the old worker drains, new requests wait, so the restart prefers a
moment with no request in flight. If none comes within `IDLE_WAIT_SECONDS`
it restarts anyway and cancels whatever is still running after
`RECYCLE_DRAIN_SECONDS`, so the whole pause stays under Render's 5-second
health-check timeout. A deploy stop allows `DRAIN_SECONDS`.
Run any other way (plain uvicorn in development) the cap is 0 and nothing is
ever restarted.

This caps the web worker only. The scheduler has its own cap
(SCHEDULER_RECYCLE_RSS_MB) and the gunicorn master stays about 30 MB; the
budget is in docs/scheduler.md.
"""

from __future__ import annotations

import asyncio
import os
import signal
import time
from collections.abc import Callable

from uvicorn_worker import UvicornWorker

from app.core.logging import get_logger
from app.core.process_memory import current_rss_mb, memory_log_line

logger = get_logger("web_memory")

CHECK_INTERVAL_SECONDS = 15
IDLE_WAIT_SECONDS = 120
# How long a stopping worker lets running requests finish before cancelling
# them: on a deploy, and on a memory restart (kept short, see above).
DRAIN_SECONDS = 10
RECYCLE_DRAIN_SECONDS = 3

# The DrainCappedWorker running in this process, if any.
_worker: DrainCappedWorker | None = None


class DrainCappedWorker(UvicornWorker):
    """The gunicorn worker start.sh runs: uvicorn's worker, but a shutdown
    cancels requests still running after DRAIN_SECONDS instead of waiting
    for them however long they take."""

    CONFIG_KWARGS = {**UvicornWorker.CONFIG_KWARGS, "timeout_graceful_shutdown": DRAIN_SECONDS}

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        global _worker
        _worker = self


class InFlightRequests:
    """ASGI middleware counting HTTP requests that are being handled."""

    count = 0

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        InFlightRequests.count += 1
        try:
            await self.app(scope, receive, send)
        finally:
            InFlightRequests.count -= 1


def _end_this_worker() -> None:
    if _worker is not None:
        # uvicorn reads this when the shutdown starts.
        _worker.config.timeout_graceful_shutdown = RECYCLE_DRAIN_SECONDS
    os.kill(os.getpid(), signal.SIGTERM)


class WebMemoryWatch:
    def __init__(
        self,
        *,
        log_seconds: int,
        recycle_rss_mb: int,
        min_uptime_seconds: int,
        rss_reader: Callable[[], float | None] = current_rss_mb,
        in_flight: Callable[[], int] = lambda: InFlightRequests.count,
        clock: Callable[[], float] = time.monotonic,
        end_worker: Callable[[], None] = _end_this_worker,
    ) -> None:
        self.log_seconds = log_seconds
        self.recycle_rss_mb = recycle_rss_mb
        self.min_uptime_seconds = min_uptime_seconds
        self._rss_reader = rss_reader
        self._in_flight = in_flight
        self._clock = clock
        self._end_worker = end_worker
        self._started_at = clock()
        self._last_log: float | None = None
        self._over_since: float | None = None
        self.recycling = False

    @property
    def enabled(self) -> bool:
        return self.log_seconds > 0 or self.recycle_rss_mb > 0

    def check(self) -> None:
        """One look at memory: log it when log_seconds have passed, and end
        this worker once it is over the cap, preferring an idle moment."""
        if self.recycling:
            return
        now = self._clock()
        rss = self._rss_reader()
        if self.log_seconds > 0 and (
            self._last_log is None or now - self._last_log >= self.log_seconds
        ):
            logger.info(memory_log_line("web", rss))
            self._last_log = now
        over = (
            self.recycle_rss_mb > 0
            and rss is not None
            and rss > self.recycle_rss_mb
            and now - self._started_at >= self.min_uptime_seconds
        )
        if not over:
            self._over_since = None
            return
        if self._over_since is None:
            self._over_since = now
        busy = self._in_flight()
        waited = now - self._over_since
        if busy > 0 and waited < IDLE_WAIT_SECONDS:
            return
        self.recycling = True
        logger.info(
            "memory web: rss=%.0fMB is over %dMB; recycling the web worker"
            " (%d request(s) in flight, waited %.0fs for idle)",
            rss,
            self.recycle_rss_mb,
            busy,
            waited,
        )
        self._end_worker()

    async def run_forever(self) -> None:
        while True:
            self.check()
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)
