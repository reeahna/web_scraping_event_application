"""The scheduler logs its memory and restarts itself when idle and over a cap.

A long-lived scheduler keeps the memory its busiest imports reached, so the
container total climbed a step every scrape window (Dec 2026). Each process now
logs its resident size, and an idle scheduler over the cap stops so start.sh can
start a fresh one, releasing the leader row so the new one takes over at once.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import pytest

from app.config import get_settings
from app.core.process_memory import current_rss_mb, memory_log_line
from app.models import SchedulerLeader
from app.scheduler.runtime import SchedulerRuntime
from app.services.scheduler import LEADER_ROW_ID, release_leadership, try_become_leader


@pytest.fixture
def recycle_settings(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "scheduler_recycle_rss_mb", 250)
    monkeypatch.setattr(settings, "scheduler_recycle_min_uptime_seconds", 0)
    monkeypatch.setattr(settings, "memory_log_seconds", 3600)
    return settings


def _runtime(rss: float | None, calls: list[str]) -> SchedulerRuntime:
    return SchedulerRuntime(
        holder="test-holder",
        on_recycle=lambda: calls.append("recycle"),
        rss_reader=lambda: rss,
    )


def test_current_rss_mb_reads_vmrss(tmp_path):
    status = tmp_path / "status"
    status.write_text("Name:\tpython\nVmRSS:\t  262144 kB\nThreads:\t4\n")
    assert current_rss_mb(status) == 256


def test_current_rss_mb_none_without_proc(tmp_path):
    assert current_rss_mb(tmp_path / "missing") is None
    assert memory_log_line("web", None) == "memory web: rss unavailable"
    assert memory_log_line("web", 301.4) == "memory web: rss=301MB"


@pytest.mark.asyncio
async def test_idle_over_cap_recycles_once(recycle_settings):
    calls: list[str] = []
    runtime = _runtime(300, calls)
    await runtime._memory_tick()
    await runtime._memory_tick()
    assert calls == ["recycle"]


@pytest.mark.asyncio
async def test_under_cap_does_not_recycle(recycle_settings):
    calls: list[str] = []
    runtime = _runtime(200, calls)
    await runtime._memory_tick()
    assert calls == []


@pytest.mark.asyncio
async def test_busy_does_not_recycle(recycle_settings):
    calls: list[str] = []
    runtime = _runtime(300, calls)
    runtime._queued_website_ids.add(7)
    await runtime._memory_tick()
    assert calls == []
    runtime._queued_website_ids.clear()
    async with runtime._sweep_lock:
        await runtime._memory_tick()
    assert calls == []
    await runtime._memory_tick()
    assert calls == ["recycle"]


@pytest.mark.asyncio
async def test_min_uptime_and_switches(recycle_settings, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(recycle_settings, "scheduler_recycle_min_uptime_seconds", 3600)
    await _runtime(300, calls)._memory_tick()
    assert calls == []

    monkeypatch.setattr(recycle_settings, "scheduler_recycle_min_uptime_seconds", 0)
    monkeypatch.setattr(recycle_settings, "scheduler_recycle_rss_mb", 0)
    await _runtime(300, calls)._memory_tick()
    await _runtime(None, calls)._memory_tick()
    assert calls == []

    monkeypatch.setattr(recycle_settings, "scheduler_recycle_rss_mb", 250)
    no_callback = SchedulerRuntime(holder="x", rss_reader=lambda: 300)
    await no_callback._memory_tick()  # nothing to call; must not raise


@pytest.mark.asyncio
async def test_memory_line_logged_hourly(recycle_settings, caplog):
    runtime = _runtime(120, [])
    with caplog.at_level(logging.INFO):
        await runtime._memory_tick()
        await runtime._memory_tick()
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("memory ")]
    assert lines == ["memory scheduler: rss=120MB"]


def test_release_leadership_only_by_holder(db_session):
    assert try_become_leader(db_session, "a") is True
    assert release_leadership(db_session, "b") is False
    assert db_session.get(SchedulerLeader, LEADER_ROW_ID) is not None
    assert release_leadership(db_session, "a") is True
    db_session.expire_all()
    assert db_session.get(SchedulerLeader, LEADER_ROW_ID) is None
    # The next process takes over at once rather than waiting for staleness.
    assert try_become_leader(db_session, "b") is True


@pytest.mark.asyncio
async def test_shutdown_releases_leadership(db_session):
    db_session.add(SchedulerLeader(id=LEADER_ROW_ID, holder="old", heartbeat_at=datetime.now(UTC)))
    db_session.commit()
    runtime = SchedulerRuntime(holder="old")
    runtime._is_leader = True
    runtime._scheduler.start(paused=True)
    await runtime.shutdown()
    db_session.expire_all()
    assert db_session.get(SchedulerLeader, LEADER_ROW_ID) is None
    assert try_become_leader(db_session, "new") is True


@pytest.mark.asyncio
async def test_running_non_extraction_job_blocks_recycle(recycle_settings):
    """A bulk import, onboarding drain, AI label batch or any other tick still
    running keeps the scheduler from recycling."""
    calls: list[str] = []
    runtime = _runtime(300, calls)
    release = asyncio.Event()

    async def slow_bulk_import() -> None:
        await release.wait()

    job = asyncio.create_task(runtime._tracked(slow_bulk_import)())
    await asyncio.sleep(0)
    assert runtime._is_idle() is False
    await runtime._memory_tick()
    assert calls == []

    release.set()
    await job
    assert runtime._is_idle() is True
    await runtime._memory_tick()
    assert calls == ["recycle"]


@pytest.mark.asyncio
async def test_shutdown_waits_for_running_job_and_starts_no_new_one(db_session):
    db_session.add(SchedulerLeader(id=LEADER_ROW_ID, holder="old", heartbeat_at=datetime.now(UTC)))
    db_session.commit()
    runtime = SchedulerRuntime(holder="old")
    runtime._is_leader = True
    release = asyncio.Event()
    finished: list[str] = []

    async def slow_onboarding() -> None:
        await release.wait()
        finished.append("onboarding")

    async def later_tick() -> None:
        finished.append("should not run")

    job = asyncio.create_task(runtime._tracked(slow_onboarding)())
    await asyncio.sleep(0)
    stopping = asyncio.create_task(runtime.shutdown())
    await asyncio.sleep(0.05)

    # Still waiting on the job: leadership is held and no new tick starts.
    assert stopping.done() is False
    db_session.expire_all()
    assert db_session.get(SchedulerLeader, LEADER_ROW_ID).holder == "old"
    await runtime._tracked(later_tick)()

    release.set()
    await job
    await stopping
    assert finished == ["onboarding"]
    db_session.expire_all()
    assert db_session.get(SchedulerLeader, LEADER_ROW_ID) is None


def test_release_never_deletes_a_new_holders_row(db_session):
    """Old holder 'a' still has its row loaded when 'b' takes it over from
    another connection: a's release must leave b's row alone."""
    from app.database import SessionLocal

    stale = datetime(2026, 1, 1, tzinfo=UTC)
    db_session.add(SchedulerLeader(id=LEADER_ROW_ID, holder="a", heartbeat_at=stale))
    db_session.commit()
    loaded = db_session.get(SchedulerLeader, LEADER_ROW_ID)  # a's view, still in memory
    assert loaded.holder == "a"

    other = SessionLocal()
    try:
        assert try_become_leader(other, "b") is True  # takeover of the stale row
    finally:
        other.close()

    assert release_leadership(db_session, "a") is False
    db_session.expire_all()
    row = db_session.get(SchedulerLeader, LEADER_ROW_ID)
    assert row is not None and row.holder == "b"


@pytest.mark.asyncio
async def test_draining_leader_keeps_its_lease_past_the_stale_threshold(db_session, monkeypatch):
    """A SIGTERM during a long job: the old process keeps renewing the leader
    row while it drains, so a second runtime cannot take over until it is done."""
    import app.services.scheduler as scheduler_service

    monkeypatch.setattr(scheduler_service, "STALE_LEADER_SECONDS", 0.3)
    old = SchedulerRuntime(holder="old", heartbeat_interval_seconds=0.05)
    new = SchedulerRuntime(holder="new")
    assert try_become_leader(db_session, "old") is True
    old._is_leader = True

    release = asyncio.Event()

    async def slow_import() -> None:
        await release.wait()

    job = asyncio.create_task(old._tracked(slow_import)())
    await asyncio.sleep(0)
    stopping = asyncio.create_task(old.shutdown())

    await asyncio.sleep(0.8)  # well past the stale threshold
    await new._heartbeat_tick()
    assert new._is_leader is False
    db_session.expire_all()
    assert db_session.get(SchedulerLeader, LEADER_ROW_ID).holder == "old"

    release.set()
    await job
    await stopping
    new._run_on_start_jobs_now = lambda: None
    await new._heartbeat_tick()
    assert new._is_leader is True
