"""Entry point for the dedicated scheduler process: ``python -m app.scheduler``.

Runs exactly one scheduler. Installs signal handlers so SIGINT/SIGTERM trigger
a graceful shutdown (in-flight runs finish; no new work starts). This process
is separate from the web server on purpose — see app.scheduler.__init__.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal

from app.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.core.monitoring import init_monitoring
from app.scheduler.runtime import SchedulerRuntime

logger = get_logger("scheduler.main")


async def _run() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    init_monitoring(settings, component="scheduler")
    stop = asyncio.Event()
    # A memory recycle stops the process the same way a signal does; start.sh
    # then starts a fresh one.
    # The pause switch (settings.scheduler_pause_file) stops it the same way.
    runtime = SchedulerRuntime(on_recycle=stop.set, on_pause=stop.set)

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        # add_signal_handler is unavailable on Windows event loops; there we
        # fall back to the default KeyboardInterrupt handling for SIGINT.
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)

    if runtime.pause_switch_on():
        # start.sh checks first, but the file can appear in between.
        logger.info(
            "scheduler paused (%s or %s exists); not starting",
            runtime.pause_file(), runtime.maintenance_lock_file(),
        )
        return
    runtime.start()
    logger.info("scheduler process running; waiting for shutdown signal")
    try:
        await stop.wait()
    finally:
        await runtime.shutdown()


def main() -> None:
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_run())


if __name__ == "__main__":
    main()
