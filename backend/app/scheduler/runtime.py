"""APScheduler-backed scheduler runtime.

Two recurring ticks:

* ``_heartbeat_tick`` — refresh the leader row's heartbeat and reclaim any
  stale per-site locks left by a dead process.
* ``_dispatch_tick`` — if we still hold leadership, find every eligible site
  whose ``next_run_at`` has arrived and is not already running, and launch its
  extraction as a bounded-concurrency task.

Per-site timing and locking live in the database (``scheduler_job_state``), so
this process holds no durable state of its own and a restart simply resumes.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select

from app.core.logging import get_logger
from app.core.monitoring import report_exception, scheduler_checkin
from app.core.process_memory import current_rss_mb, memory_log_line
from app.database import SessionLocal
from app.models.scheduler import SchedulerJobState
from app.services.scheduler import (
    MAX_CONCURRENT_RUNS,
    leader_heartbeat,
    reclaim_stale_locks,
    reconcile,
    release_leadership,
    try_become_leader,
)
from app.services.scheduler_runner import run_scheduled_extraction

logger = get_logger("scheduler.runtime")

DEFAULT_DISPATCH_INTERVAL_SECONDS = 60
DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 30
# How often the memory job checks whether to log and whether to recycle.
MEMORY_CHECK_INTERVAL_SECONDS = 600
# Shared with the manual bulk-import runner (app.services.scheduler).
DEFAULT_MAX_CONCURRENT_RUNS = MAX_CONCURRENT_RUNS


def default_holder() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


class SchedulerRuntime:
    def __init__(
        self,
        *,
        holder: str | None = None,
        session_factory=SessionLocal,
        dispatch_interval_seconds: int = DEFAULT_DISPATCH_INTERVAL_SECONDS,
        heartbeat_interval_seconds: int = DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
        max_concurrent_runs: int = DEFAULT_MAX_CONCURRENT_RUNS,
        on_recycle: Callable[[], None] | None = None,
        rss_reader: Callable[[], float | None] = current_rss_mb,
        on_pause: Callable[[], None] | None = None,
        pause_file: str | None = None,
        maintenance_lock_file: str | None = None,
    ) -> None:
        self.holder = holder or default_holder()
        self._session_factory = session_factory
        self._dispatch_interval = dispatch_interval_seconds
        self._heartbeat_interval = heartbeat_interval_seconds
        self._semaphore = asyncio.Semaphore(max_concurrent_runs)
        self._scheduler = AsyncIOScheduler(timezone="UTC")
        self._is_leader = False
        self._active_tasks: set[asyncio.Task] = set()
        # Websites with a run task already created (running or waiting for a
        # slot), so a slow import is not queued again on every dispatch tick.
        self._queued_website_ids: set[int] = set()
        # Full reconcile runs every N heartbeats so eligibility changes (e.g. a
        # city deactivated through the web app) are picked up without a restart.
        self._heartbeats_between_reconciles = 10
        self._heartbeat_count = 0
        self._geocoder = None  # built in start() when geocoding is enabled
        # AI categorization backs off for a while after the free-tier quota is
        # hit, then resumes on its own; the daily quota resets independently.
        self._categorization_cooldown_until: datetime | None = None
        self._categorization_cooldown = timedelta(hours=1)
        # Any other failure (Google's 503 "overloaded" in practice) waits this
        # long instead of retrying on the next one-minute tick, since a failed
        # request still counts against the 20-a-day free quota. The wait doubles
        # with each failure in a row, up to the cap, and resets on a success, so
        # a day when the model stays overloaded spends a few requests, not all 20.
        self._categorization_error_cooldown = timedelta(minutes=15)
        self._categorization_error_cooldown_max = timedelta(hours=4)
        self._categorization_failures = 0
        # The home-town and attendability sweeps each read every active event.
        # They take turns under this lock, so a deploy (which schedules both
        # for the same moment) never has two of them in memory at once.
        self._sweep_lock = asyncio.Lock()
        # Memory: a long-lived scheduler keeps the memory its busiest imports
        # reached, so the container total climbs a step each scrape window.
        # When it is idle and over the cap it asks __main__ to stop; start.sh
        # starts a fresh process, which hands back that memory.
        self._on_recycle = on_recycle
        self._rss_reader = rss_reader
        self._started_at = time.monotonic()
        self._last_memory_log: float | None = None
        self._recycle_requested = False
        # Pause switch: when the pause file appears, the process asks
        # __main__ to stop (a graceful drain); start.sh then waits for the
        # file to go away before starting a new one.
        self._on_pause = on_pause
        self._pause_file = pause_file
        self._maintenance_lock_file = maintenance_lock_file
        self._pause_requested = False
        # Scheduler jobs (ticks) running right now, including any thread work
        # they await. Recycling waits for none, and a stopping process starts
        # no new tick, so nothing overlaps the next process.
        self._running_jobs = 0
        self._jobs_done = asyncio.Event()
        self._jobs_done.set()
        self._stopping = False

    def start(self) -> None:
        db = self._session_factory()
        try:
            self._is_leader = try_become_leader(db, self.holder)
            if self._is_leader:
                summary = reconcile(db)
                logger.info(
                    "scheduler leader %s: %d eligible, %d paused, %d stale locks reclaimed",
                    self.holder,
                    len(summary.eligible_website_ids),
                    len(summary.paused_website_ids),
                    len(summary.reclaimed_website_ids),
                )
            else:
                logger.info("scheduler %s started as standby (another leader holds the lock)",
                            self.holder)
        finally:
            db.close()

        # The frequent ticks may start up to one interval late and still run.
        # APScheduler's default grace is 1 second: once the process is busy
        # enough that every start slips by a second or two, a tick with that
        # default is skipped every time, and the work it does silently stops
        # (AI labeling stopped for hours this way while sources kept running).
        # coalesce=True still folds a backlog of missed starts into one run.
        frequent = self._dispatch_interval
        self._scheduler.add_job(
            self._tracked(self._heartbeat_tick), "interval", seconds=self._heartbeat_interval,
            id="heartbeat", max_instances=1, coalesce=True,
            misfire_grace_time=self._heartbeat_interval,
        )
        self._scheduler.add_job(
            self._tracked(self._dispatch_tick), "interval", seconds=self._dispatch_interval,
            id="dispatch", max_instances=1, coalesce=True,
            misfire_grace_time=frequent,
        )
        # The Phase 8C onboarding queue is drained from this same dedicated
        # process rather than from a web worker.
        self._scheduler.add_job(
            self._tracked(self._onboarding_tick), "interval", seconds=self._dispatch_interval,
            id="onboarding", max_instances=1, coalesce=True,
            misfire_grace_time=frequent,
        )
        # Async geocoding (Phase 11) drains from this process too, and only when
        # a provider is actually enabled — the default makes no live call.
        from app.config import get_settings
        from app.services.geocoding import get_geocoder

        settings = get_settings()
        if settings.geocoding_enabled:
            self._geocoder = get_geocoder(settings)
            self._scheduler.add_job(
                self._tracked(self._geocoding_tick), "interval", seconds=self._dispatch_interval,
                id="geocoding", max_instances=1, coalesce=True,
                misfire_grace_time=frequent,
            )
        # Registered-user alert maintenance (Phase 13): saved-event reminders
        # and batched email digests. Runs from this process too.
        self._scheduler.add_job(
            self._tracked(self._alerts_tick), "interval", seconds=self._dispatch_interval,
            id="alerts", max_instances=1, coalesce=True,
            misfire_grace_time=frequent,
        )
        # Admin "import all active websites" operations are enqueued by the web
        # app and drained here, so a browser-heavy bulk import runs in this
        # isolated process under the shared concurrency ceiling — never inside a
        # web request, and never altering any site's next_run_at.
        self._scheduler.add_job(
            self._tracked(self._bulk_import_tick), "interval", seconds=self._dispatch_interval,
            id="bulk_import", max_instances=1, coalesce=True,
            misfire_grace_time=frequent,
        )
        # Background AI categorization (opt-in): label events the daily scrape
        # adds so they get an accurate category without a manual script run.
        # Only when a Gemini key is configured — otherwise this tick never runs.
        from app.services.ai_categorization import scheduled_categorization_enabled

        if scheduled_categorization_enabled():
            self._scheduler.add_job(
                self._tracked(self._categorization_tick), "interval",
                seconds=self._dispatch_interval,
                id="categorization", max_instances=1, coalesce=True,
                misfire_grace_time=frequent,
            )
        # Placeholder photos for imageless events: refill the pool from
        # Unsplash when it is small. Only with an Access Key configured; checks
        # hourly, and a full pool is left alone.
        if settings.unsplash_access_key:
            self._scheduler.add_job(
                self._tracked(self._category_photos_tick), "interval", hours=1,
                id="category_photos", max_instances=1, coalesce=True, misfire_grace_time=None,
                next_run_time=datetime.now(UTC),
            )
        # Events the home-town filter now leaves out (another town, an away
        # game) but that were imported before it, or before a rule was added:
        # taken down once on start, so a deploy that tightens the filter clears
        # them without a manual script run, then daily.
        if settings.home_town_filter_enabled:
            self._scheduler.add_job(
                self._tracked(self._home_town_sweep_tick), "interval", hours=24,
                id="home_town_sweep", max_instances=1, coalesce=True, misfire_grace_time=None,
                next_run_time=datetime.now(UTC) + self._ON_START_DELAYS["home_town_sweep"],
            )
        # The same for the attendability filter (online-only, conferences,
        # internal business, class lectures, ...): a rule added after an event
        # was imported takes it down without waiting for its source to re-list it.
        if settings.attendability_filter_enabled:
            self._scheduler.add_job(
                self._tracked(self._attendability_sweep_tick), "interval", hours=24,
                id="attendability_sweep", max_instances=1, coalesce=True, misfire_grace_time=None,
                next_run_time=datetime.now(UTC) + self._ON_START_DELAYS["attendability_sweep"],
            )
        # College towns and their sources committed under data/college_towns/:
        # imported on start, so a deploy that adds a day's file onboards it,
        # then daily. The onboarding tick processes the queued jobs.
        if settings.college_town_import_enabled:
            self._scheduler.add_job(
                self._tracked(self._college_towns_tick), "interval", hours=24,
                id="college_towns", max_instances=1, coalesce=True, misfire_grace_time=None,
                next_run_time=datetime.now(UTC),
            )
        # Sign-in history retention (and expired email codes and limit
        # counters): hourly, so the retention period holds whether or not
        # anyone asks for an email code. A cheap indexed delete.
        self._scheduler.add_job(
            self._tracked(self._sign_in_retention_tick), "interval", hours=1,
            id="sign_in_retention", max_instances=1, coalesce=True, misfire_grace_time=None,
            next_run_time=datetime.now(UTC) + timedelta(minutes=10),
        )
        if self._on_recycle is not None or settings.memory_log_seconds > 0:
            self._scheduler.add_job(
                self._memory_tick, "interval", seconds=MEMORY_CHECK_INTERVAL_SECONDS,
                id="memory", max_instances=1, coalesce=True,
            )
        self._scheduler.start()

    def pause_file(self) -> str:
        if self._pause_file is not None:
            return self._pause_file
        from app.config import get_settings

        return get_settings().scheduler_pause_file

    def maintenance_lock_file(self) -> str:
        if self._maintenance_lock_file is not None:
            return self._maintenance_lock_file
        from app.config import get_settings

        return get_settings().maintenance_lock_file

    def pause_switch_on(self) -> bool:
        """The pause file, a running cleanup's maintenance lock, or database
        offline mode."""
        from app.core.maintenance import database_offline

        return database_offline() or any(
            path and os.path.exists(path)
            for path in (self.pause_file(), self.maintenance_lock_file())
        )

    def _stop_if_paused(self) -> bool:
        """Ask the process to stop when the pause file exists. Returns True
        once a stop was requested, so the tick does no more work."""
        if self._pause_requested:
            return True
        if self._on_pause is None or not self.pause_switch_on():
            return False
        self._pause_requested = True
        logger.info(
            "scheduler %s pausing: %s or %s exists; finishing in-flight work, then "
            "stopping until both are gone",
            self.holder, self.pause_file(), self.maintenance_lock_file(),
        )
        self._on_pause()
        return True

    async def _heartbeat_tick(self) -> None:
        if self._stop_if_paused():
            return
        db = self._session_factory()
        try:
            # Re-claim leadership if it was vacant/stale, then heartbeat.
            was_leader = self._is_leader
            self._is_leader = try_become_leader(db, self.holder)
            if self._is_leader and not was_leader:
                logger.info("scheduler %s took over as leader", self.holder)
                self._run_on_start_jobs_now()
            if self._is_leader:
                leader_heartbeat(db, self.holder)
                # Sentry's cron monitor alerts when these stop arriving, which
                # is the only sign of a scheduler that has died outright.
                scheduler_checkin()
                reclaim_stale_locks(db)
                self._heartbeat_count += 1
                if self._heartbeat_count % self._heartbeats_between_reconciles == 0:
                    reconcile(db)
        except Exception as exc:  # noqa: BLE001 - a tick must never kill the loop
            logger.warning("heartbeat tick failed: %s", exc)
            report_exception(exc, job="heartbeat")
        finally:
            db.close()

    # Jobs that run "once on start, then daily". On a deploy the new process
    # starts while the old one still holds the leader row, so it starts as a
    # standby and these first runs would see no leadership and wait a whole day.
    # They run again as soon as this process takes over instead.
    _ON_START_JOB_IDS = (
        "category_photos",
        "home_town_sweep",
        "attendability_sweep",
        "college_towns",
    )
    # How long after start (or takeover) each on-start job waits. The two
    # sweeps read the whole events table, so they wait until the new process
    # has settled (the web worker, the first dispatch and AI ticks) and start
    # five minutes apart; the sweep lock still keeps them from overlapping
    # when one runs long.
    _ON_START_DELAYS: dict[str, timedelta] = {
        "category_photos": timedelta(0),
        "college_towns": timedelta(0),
        "home_town_sweep": timedelta(minutes=2),
        "attendability_sweep": timedelta(minutes=7),
    }

    def _run_on_start_jobs_now(self) -> None:
        now = datetime.now(UTC)
        for job_id in self._ON_START_JOB_IDS:
            if self._scheduler.get_job(job_id) is not None:
                delay = self._ON_START_DELAYS.get(job_id, timedelta(0))
                # No misfire grace: a busy loop right after takeover can start a
                # job a second late, and the default (1 s) would skip that run.
                self._scheduler.modify_job(
                    job_id, next_run_time=now + delay, misfire_grace_time=None
                )

    def _due_website_ids(self, now: datetime) -> list[int]:
        db = self._session_factory()
        try:
            rows = db.scalars(
                select(SchedulerJobState.website_id).where(
                    SchedulerJobState.paused.is_(False),
                    SchedulerJobState.running.is_(False),
                    SchedulerJobState.next_run_at.is_not(None),
                    SchedulerJobState.next_run_at <= now,
                )
            ).all()
            return list(rows)
        finally:
            db.close()

    async def _dispatch_tick(self) -> None:
        if not self._is_leader or self._pause_requested:
            return
        try:
            due = self._due_website_ids(datetime.now(UTC))
        except Exception as exc:  # noqa: BLE001
            logger.warning("dispatch query failed: %s", exc)
            report_exception(exc, job="dispatch")
            return
        for website_id in due:
            if website_id in self._queued_website_ids:
                continue
            self._queued_website_ids.add(website_id)
            task = asyncio.create_task(self._run_one(website_id))
            self._active_tasks.add(task)
            task.add_done_callback(self._active_tasks.discard)

    async def _onboarding_tick(self) -> None:
        if not self._is_leader:
            return
        from app.services.bulk_onboarding import drain_onboarding_queue

        db = self._session_factory()
        try:
            processed = await drain_onboarding_queue(db)
            if processed:
                logger.info("drained %d onboarding job(s)", processed)
        except Exception as exc:  # noqa: BLE001
            logger.warning("onboarding drain failed: %s", exc)
            report_exception(exc, job="onboarding")
        finally:
            db.close()

    async def _geocoding_tick(self) -> None:
        if not self._is_leader or self._geocoder is None:
            return
        from app.config import get_settings
        from app.services.geocoding import drain_geocoding_queue

        db = self._session_factory()
        try:
            processed = await drain_geocoding_queue(
                db, self._geocoder, limit=get_settings().geocoding_batch_size
            )
            if processed:
                logger.info("geocoded %d event(s)", processed)
        except Exception as exc:  # noqa: BLE001
            logger.warning("geocoding drain failed: %s", exc)
            report_exception(exc, job="geocoding")
        finally:
            db.close()

    async def _alerts_tick(self) -> None:
        if not self._is_leader:
            return
        from app.services.alerts import send_pending_digests, send_saved_event_reminders

        db = self._session_factory()
        try:
            send_saved_event_reminders(db)
            send_pending_digests(db)
        except Exception as exc:  # noqa: BLE001
            logger.warning("alerts tick failed: %s", exc)
            report_exception(exc, job="alerts")
        finally:
            db.close()

    async def _bulk_import_tick(self) -> None:
        if not self._is_leader:
            return
        from app.services.bulk_import import drain_bulk_import_queue

        try:
            processed = await drain_bulk_import_queue(self._session_factory)
            if processed:
                logger.info("executed %d bulk import operation(s)", processed)
        except Exception as exc:  # noqa: BLE001
            logger.warning("bulk import tick failed: %s", exc)
            report_exception(exc, job="bulk_import")

    async def _categorization_tick(self) -> None:
        if not self._is_leader:
            return
        # A model evaluation an administrator started takes the tick's one
        # request while it runs (it keeps its own per-model cooldowns), so the
        # label queue pauses until it finishes.
        from app.services.ai_label_eval import run_evaluation_step

        step = await asyncio.to_thread(run_evaluation_step, self._session_factory)
        if step is not None:
            return
        now = datetime.now(UTC)
        if self._categorization_cooldown_until and now < self._categorization_cooldown_until:
            # Category reuse costs no model quota, so it keeps working while
            # the model waits (it does nothing unless AI_LABEL_REUSE_MODE is
            # set; it never raises).
            from app.services.ai_categorization import reuse_maintenance

            await asyncio.to_thread(reuse_maintenance, self._session_factory)
            return
        from app.services.ai_categorization import batch_size as categorization_batch_size
        from app.services.ai_categorization import drain_categorization_queue
        from app.services.ai_categorizer import GeminiQuotaExceeded

        try:
            # The Gemini client is synchronous (blocking httpx + sleeps); run it
            # off the event loop so a tick never stalls the scheduler.
            labeled = await asyncio.to_thread(
                drain_categorization_queue,
                self._session_factory,
                limit=categorization_batch_size(),
            )
            self._categorization_failures = 0
            if labeled:
                logger.info("AI-categorized %d event(s)", labeled)
        except GeminiQuotaExceeded as exc:
            # Wait as long as Google says (until the daily reset for the daily
            # quota) rather than re-asking every hour and spending requests.
            wait = self._categorization_cooldown
            if exc.retry_after_seconds:
                wait = timedelta(seconds=exc.retry_after_seconds + 60)
            self._categorization_cooldown_until = now + wait
            logger.info(
                "AI categorization quota reached; pausing until %s",
                self._categorization_cooldown_until.isoformat(),
            )
        except Exception as exc:  # noqa: BLE001 - a tick must never kill the loop
            wait = min(
                self._categorization_error_cooldown * 2 ** min(self._categorization_failures, 8),
                self._categorization_error_cooldown_max,
            )
            self._categorization_failures += 1
            self._categorization_cooldown_until = now + wait
            logger.warning(
                "categorization tick failed: %s; pausing until %s",
                exc,
                self._categorization_cooldown_until.isoformat(),
            )
            report_exception(exc, job="categorization")

    async def _category_photos_tick(self) -> None:
        if not self._is_leader:
            return
        from app.config import get_settings
        from app.services.category_photos import fetch_and_store, pool_needs_refill

        def refill() -> int:
            db = self._session_factory()
            try:
                if not pool_needs_refill(db):
                    return 0
                settings = get_settings()
                stored = fetch_and_store(
                    db, settings.unsplash_access_key, app_name=settings.app_name
                )
                return sum(stored.values())
            finally:
                db.close()

        try:
            stored = await asyncio.to_thread(refill)
            if stored:
                logger.info("refilled category photo pool with %d photo(s)", stored)
        except Exception as exc:  # noqa: BLE001 - a tick must never kill the loop
            logger.warning("category photo refill failed: %s", exc)
            report_exception(exc, job="category_photos")

    async def _sign_in_retention_tick(self) -> None:
        if not self._is_leader:
            return
        from app.config import get_settings
        from app.services.email_sign_in import purge_expired

        db = self._session_factory()
        try:
            deleted = purge_expired(db, get_settings())
            if any(deleted.values()):
                logger.info("sign-in retention removed %s", deleted)
        except Exception as exc:  # noqa: BLE001 - a tick must never kill the loop
            logger.warning("sign-in retention failed: %s", exc)
            report_exception(exc, job="sign_in_retention")
        finally:
            db.close()

    async def _home_town_sweep_tick(self) -> None:
        if not self._is_leader:
            return
        from app.services.home_town import hide_out_of_town_events

        def sweep() -> int:
            db = self._session_factory()
            try:
                return len(hide_out_of_town_events(db, apply=True))
            finally:
                db.close()

        try:
            async with self._sweep_lock:
                hidden = await asyncio.to_thread(sweep)
            if hidden:
                logger.info("took down %d out-of-town event(s)", hidden)
        except Exception as exc:  # noqa: BLE001 - a tick must never kill the loop
            logger.warning("home-town sweep failed: %s", exc)
            report_exception(exc, job="home_town_sweep")

    async def _attendability_sweep_tick(self) -> None:
        if not self._is_leader:
            return
        from app.services.attendability import hide_unattendable_events

        def sweep() -> tuple[list[tuple[str, str]], list[int]]:
            db = self._session_factory()
            try:
                cleaned: list = []
                found = hide_unattendable_events(db, apply=True, cleaned=cleaned)
                return [(event.title, reason) for event, reason in found], [
                    event.id for event, _ in cleaned
                ]
            finally:
                db.close()

        try:
            async with self._sweep_lock:
                hidden, cleaned_ids = await asyncio.to_thread(sweep)
            if cleaned_ids:
                logger.info(
                    "removed meeting links from the venue of %d event(s): %s",
                    len(cleaned_ids),
                    ", ".join(str(event_id) for event_id in cleaned_ids),
                )
            for title, reason in hidden:
                logger.info("took down %s event: %s", reason, title)
            if hidden:
                logger.info("took down %d event(s) that are not attendable", len(hidden))
        except Exception as exc:  # noqa: BLE001 - a tick must never kill the loop
            logger.warning("attendability sweep failed: %s", exc)
            report_exception(exc, job="attendability_sweep")

    async def _college_towns_tick(self) -> None:
        if not self._is_leader:
            return
        from app.services.college_towns import import_college_towns

        def load():
            db = self._session_factory()
            try:
                return import_college_towns(db)
            finally:
                db.close()

        try:
            summary = await asyncio.to_thread(load)
            if summary.cities_created or summary.files_queued:
                logger.info(
                    "college towns: created %s, queued %s",
                    ", ".join(summary.cities_created) or "no cities",
                    ", ".join(summary.files_queued) or "no files",
                )
        except Exception as exc:  # noqa: BLE001 - a tick must never kill the loop
            logger.warning("college town import failed: %s", exc)
            report_exception(exc, job="college_towns")

    async def _run_one(self, website_id: int) -> None:
        try:
            async with self._semaphore:
                try:
                    outcome = await run_scheduled_extraction(
                        website_id, holder=self.holder, session_factory=self._session_factory
                    )
                    logger.info("scheduled run website %s: %s", website_id, outcome.status)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("scheduled run website %s crashed: %s", website_id, exc)
                    report_exception(exc, job="scheduled_run")
        finally:
            self._queued_website_ids.discard(website_id)

    def _tracked(self, tick: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
        """Wrap a scheduler job so the runtime knows while it runs, and so a
        stopping process starts no new run of it."""

        async def run() -> None:
            if self._stopping:
                return
            self._running_jobs += 1
            self._jobs_done.clear()
            try:
                await tick()
            finally:
                self._running_jobs -= 1
                if self._running_jobs == 0:
                    self._jobs_done.set()

        run.__name__ = getattr(tick, "__name__", "tick")
        return run

    def _is_idle(self) -> bool:
        """No scheduler job running (imports, onboarding, bulk import,
        geocoding, AI labels, sweeps, ...), no import running or waiting for a
        slot, and no sweep in progress."""
        return (
            self._running_jobs == 0
            and not self._active_tasks
            and not self._queued_website_ids
            and not self._sweep_lock.locked()
        )

    def _should_recycle(self, rss_mb: float | None) -> bool:
        from app.config import get_settings

        settings = get_settings()
        cap = settings.scheduler_recycle_rss_mb
        if self._on_recycle is None or self._recycle_requested or cap <= 0 or rss_mb is None:
            return False
        uptime = time.monotonic() - self._started_at
        if uptime < settings.scheduler_recycle_min_uptime_seconds:
            return False
        return rss_mb > cap and self._is_idle()

    async def _memory_tick(self) -> None:
        from app.config import get_settings

        try:
            rss_mb = self._rss_reader()
            interval = get_settings().memory_log_seconds
            now = time.monotonic()
            if interval > 0 and (
                self._last_memory_log is None or now - self._last_memory_log >= interval
            ):
                logger.info(memory_log_line("scheduler", rss_mb))
                self._last_memory_log = now
            if self._should_recycle(rss_mb):
                self._recycle_requested = True
                logger.info(
                    "scheduler %s recycling: idle at rss=%.0fMB, over the %dMB cap; "
                    "start.sh starts a fresh process",
                    self.holder, rss_mb, get_settings().scheduler_recycle_rss_mb,
                )
                self._on_recycle()
        except Exception as exc:  # noqa: BLE001 - a tick must never kill the loop
            logger.warning("memory tick failed: %s", exc)
            report_exception(exc, job="memory")

    def _release_leadership(self) -> None:
        if not self._is_leader:
            return
        db = self._session_factory()
        try:
            if release_leadership(db, self.holder):
                logger.info("scheduler %s released leadership", self.holder)
            self._is_leader = False
        except Exception as exc:  # noqa: BLE001 - shutting down regardless
            logger.warning("could not release leadership: %s", exc)
        finally:
            db.close()

    async def _renew_lease_while_draining(self) -> None:
        """Holder-checked heartbeat only, every heartbeat interval."""
        while True:
            await asyncio.sleep(self._heartbeat_interval)
            db = self._session_factory()
            try:
                if not leader_heartbeat(db, self.holder):
                    logger.warning("scheduler %s lost leadership while draining", self.holder)
                    return
            except Exception as exc:  # noqa: BLE001 - keep trying until drained
                logger.warning("lease renewal while draining failed: %s", exc)
            finally:
                db.close()

    async def shutdown(self) -> None:
        """Graceful: start no new work, let every in-flight job and import
        finish, then stop APScheduler and give up the leader row so the next
        process takes over at once (and never while this one is still busy)."""
        self._stopping = True
        if self._scheduler.running:
            self._scheduler.pause()
        # The paused heartbeat no longer renews the leader row, so a drain
        # longer than the stale threshold would let a replacement take over
        # while this process still runs a job. Keep renewing it (nothing else:
        # no dispatch, no lock reclaim) until the drain is over.
        renewal = (
            asyncio.create_task(self._renew_lease_while_draining())
            if self._is_leader
            else None
        )
        try:
            while self._running_jobs or self._active_tasks:
                if self._active_tasks:
                    await asyncio.gather(*self._active_tasks, return_exceptions=True)
                await self._jobs_done.wait()
        finally:
            if renewal is not None:
                renewal.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await renewal
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)
        self._release_leadership()
        logger.info("scheduler %s shut down", self.holder)
