"""Imports can be paused without a restart or a setting change.

Disk recovery (docs/disk-recovery.md) needs the scheduler stopped while the
retention cleanup runs. Killing the process does not work, because start.sh
starts it again within seconds, and a setting change restarts the container.
While the pause file exists the scheduler stops itself gracefully and start.sh
waits; removing the file resumes imports.
"""

from __future__ import annotations

import os
import signal
import subprocess
import textwrap
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.config import get_settings
from app.models import SchedulerLeader
from app.scheduler.runtime import SchedulerRuntime
from app.services.scheduler import LEADER_ROW_ID, try_become_leader

START_SH = Path(__file__).resolve().parents[1] / "start.sh"


def _runtime(pause_file: Path, calls: list[str]) -> SchedulerRuntime:
    return SchedulerRuntime(
        holder="test-holder",
        on_pause=lambda: calls.append("pause"),
        pause_file=str(pause_file),
        maintenance_lock_file=str(pause_file.parent / "maintenance.lock"),
    )


@pytest.mark.asyncio
async def test_a_cleanup_lock_alone_pauses_the_scheduler(tmp_path, db_session):
    calls: list[str] = []
    runtime = _runtime(tmp_path / "pause", calls)
    (tmp_path / "maintenance.lock").write_text("123\n")
    assert runtime.pause_switch_on() is True
    await runtime._heartbeat_tick()
    assert calls == ["pause"]


def test_default_pause_file_is_in_tmp():
    # /tmp is container-local: the switch needs no space on the database disk,
    # and a container restart clears it, so imports never stay paused by accident.
    assert get_settings().scheduler_pause_file == "/tmp/bulletin-scheduler.pause"


@pytest.mark.asyncio
async def test_heartbeat_requests_stop_once_when_file_exists(tmp_path, db_session):
    calls: list[str] = []
    pause = tmp_path / "pause"
    runtime = _runtime(pause, calls)

    await runtime._heartbeat_tick()
    assert calls == []
    assert runtime._is_leader is True

    pause.touch()
    await runtime._heartbeat_tick()
    await runtime._heartbeat_tick()
    assert calls == ["pause"]


@pytest.mark.asyncio
async def test_paused_heartbeat_does_not_renew_leadership(tmp_path, db_session):
    calls: list[str] = []
    pause = tmp_path / "pause"
    pause.touch()
    old = datetime(2026, 1, 1, tzinfo=UTC)
    db_session.add(SchedulerLeader(id=LEADER_ROW_ID, holder="test-holder", heartbeat_at=old))
    db_session.commit()
    runtime = _runtime(pause, calls)
    runtime._is_leader = True

    await runtime._heartbeat_tick()

    db_session.expire_all()
    row = db_session.get(SchedulerLeader, LEADER_ROW_ID)
    assert row.heartbeat_at.replace(tzinfo=UTC) == old


@pytest.mark.asyncio
async def test_no_dispatch_after_pause_requested(tmp_path, monkeypatch):
    calls: list[str] = []
    pause = tmp_path / "pause"
    pause.touch()
    runtime = _runtime(pause, calls)
    runtime._is_leader = True
    assert runtime._stop_if_paused() is True

    def fail(_now):
        raise AssertionError("dispatch must not look for due sites while pausing")

    monkeypatch.setattr(runtime, "_due_website_ids", fail)
    await runtime._dispatch_tick()


@pytest.mark.asyncio
async def test_pause_then_shutdown_releases_leadership(tmp_path, db_session):
    calls: list[str] = []
    pause = tmp_path / "pause"
    db_session.add(
        SchedulerLeader(id=LEADER_ROW_ID, holder="test-holder", heartbeat_at=datetime.now(UTC))
    )
    db_session.commit()
    runtime = _runtime(pause, calls)
    runtime._is_leader = True
    runtime._scheduler.start(paused=True)

    pause.touch()
    await runtime._heartbeat_tick()
    assert calls == ["pause"]
    await runtime.shutdown()

    db_session.expire_all()
    assert db_session.get(SchedulerLeader, LEADER_ROW_ID) is None
    assert try_become_leader(db_session, "after-resume") is True


def test_empty_setting_turns_switch_off(tmp_path):
    calls: list[str] = []
    runtime = SchedulerRuntime(holder="h", on_pause=lambda: calls.append("pause"),
                               pause_file="", maintenance_lock_file="")
    assert runtime.pause_switch_on() is False
    assert runtime._stop_if_paused() is False
    assert calls == []


def test_without_callback_the_switch_does_nothing(tmp_path):
    pause = tmp_path / "pause"
    pause.touch()
    runtime = SchedulerRuntime(holder="h", pause_file=str(pause),
                               maintenance_lock_file=str(tmp_path / "lock"))
    assert runtime.pause_switch_on() is True
    assert runtime._stop_if_paused() is False


def _supervisor_script(tmp_path: Path) -> Path:
    """start.sh's scheduler loop, cut out and pointed at a fake scheduler."""
    text = START_SH.read_text()
    start = text.index('SCHEDULER_PAUSE_FILE="${SCHEDULER_PAUSE_FILE')
    end = text.index(") &", start) + len(")")
    loop = text[start:end].replace("python -m app.scheduler", f"echo run >> {tmp_path}/runs")
    loop = loop.replace("sleep 5", "sleep 0.1")
    script = tmp_path / "loop.sh"
    script.write_text("set -u\n" + textwrap.dedent(loop) + "\n")
    return script


def _wait_for(predicate, timeout=5.0):
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_start_sh_waits_while_paused_and_resumes(tmp_path):
    pause = tmp_path / "pause"
    pause.touch()
    runs = tmp_path / "runs"
    script = _supervisor_script(tmp_path)
    lock = tmp_path / "maintenance.lock"
    offline = tmp_path / "db-offline"
    env = {**os.environ, "SCHEDULER_PAUSE_FILE": str(pause), "MAINTENANCE_LOCK_FILE": str(lock),
           "DB_OFFLINE_FILE": str(offline)}
    proc = subprocess.Popen(
        ["bash", str(script)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        assert not _wait_for(runs.exists, timeout=1.0), "started while paused"
        # A running cleanup's lock keeps it paused when the pause file goes.
        lock.write_text("123\n")
        pause.unlink()
        assert not _wait_for(runs.exists, timeout=1.0), "started while a cleanup holds the lock"
        # Database offline mode (a file swap in progress) keeps it paused too.
        offline.touch()
        lock.unlink()
        assert not _wait_for(runs.exists, timeout=1.0), "started while the database is offline"
        offline.unlink()
        assert _wait_for(runs.exists), "did not resume after every file was removed"
    finally:
        # The loop runs in a subshell: stop the whole group, not just bash.
        os.killpg(proc.pid, signal.SIGKILL)
        out, _ = proc.communicate(timeout=10)
    assert "scheduler paused" in out
    assert "scheduler resuming" in out


@pytest.mark.asyncio
async def test_heartbeat_stays_fresh_through_a_long_drain(tmp_path, db_session):
    """A paused scheduler that is still finishing an import keeps renewing its
    heartbeat until the import ends, so a long drain (minutes, in production)
    never looks idle to the cleanup's heartbeat check."""
    import asyncio

    from app.services.retention import scheduler_is_idle

    start = datetime(2026, 1, 1, tzinfo=UTC)
    db_session.add(SchedulerLeader(id=LEADER_ROW_ID, holder="test-holder", heartbeat_at=start))
    db_session.commit()
    calls: list[str] = []
    pause = tmp_path / "pause"
    runtime = SchedulerRuntime(
        holder="test-holder", on_pause=lambda: calls.append("pause"),
        pause_file=str(pause), heartbeat_interval_seconds=1,
        maintenance_lock_file=str(tmp_path / "maintenance.lock"),
    )
    runtime._is_leader = True
    runtime._scheduler.start(paused=True)
    release = asyncio.Event()

    async def long_import():
        await release.wait()

    task = asyncio.create_task(long_import())
    runtime._active_tasks.add(task)
    task.add_done_callback(runtime._active_tasks.discard)

    pause.touch()
    await runtime._heartbeat_tick()
    assert calls == ["pause"]
    drain = asyncio.create_task(runtime.shutdown())
    await asyncio.sleep(2.5)

    db_session.expire_all()
    beat = db_session.get(SchedulerLeader, LEADER_ROW_ID).heartbeat_at.replace(tzinfo=UTC)
    assert beat > start
    assert not scheduler_is_idle(db_session, now=beat)
    assert not drain.done()

    release.set()
    await drain
    db_session.expire_all()
    assert db_session.get(SchedulerLeader, LEADER_ROW_ID) is None


def test_database_offline_mode_pauses_the_scheduler(tmp_path, monkeypatch):
    from app.core import maintenance

    offline = tmp_path / "db-offline"
    monkeypatch.setattr(maintenance, "offline_file", lambda: str(offline))
    runtime = SchedulerRuntime(holder="h", pause_file=str(tmp_path / "pause"),
                               maintenance_lock_file=str(tmp_path / "lock"))
    assert runtime.pause_switch_on() is False
    offline.touch()
    assert runtime.pause_switch_on() is True
