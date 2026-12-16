"""The web worker's memory watch: hourly log line, and a self-restart over the
cap that only start.sh (gunicorn) turns on."""

from __future__ import annotations

import logging
from pathlib import Path

from app.config import Settings
from app.core import web_memory
from app.core.web_memory import DrainCappedWorker, InFlightRequests, WebMemoryWatch


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _watch(rss, *, cap=200, min_uptime=120, log_seconds=3600, busy=None):
    clock = _Clock()
    busy = busy if busy is not None else [0]
    ended: list[bool] = []
    watch = WebMemoryWatch(
        log_seconds=log_seconds,
        recycle_rss_mb=cap,
        min_uptime_seconds=min_uptime,
        rss_reader=lambda: rss[0],
        in_flight=lambda: busy[0],
        clock=clock,
        end_worker=lambda: ended.append(True),
    )
    return watch, clock, ended


def test_recycling_is_off_by_default_so_plain_uvicorn_never_ends_itself():
    settings = Settings(_env_file=None)
    assert settings.web_recycle_rss_mb == 0
    assert settings.web_recycle_min_uptime_seconds == 120
    watch, clock, ended = _watch([900.0], cap=0)
    clock.now += 10_000
    watch.check()
    assert ended == []


def test_worker_over_the_cap_ends_itself_once():
    rss = [250.0]
    watch, clock, ended = _watch(rss)
    clock.now += 120
    watch.check()
    watch.check()
    assert ended == [True]
    assert watch.recycling


def test_worker_under_the_cap_keeps_running():
    watch, clock, ended = _watch([199.0])
    clock.now += 10_000
    watch.check()
    assert ended == []


def test_a_new_worker_is_not_ended_before_its_minimum_uptime():
    watch, clock, ended = _watch([250.0])
    clock.now += 119
    watch.check()
    assert ended == []
    clock.now += 1
    watch.check()
    assert ended == [True]


def test_unknown_memory_never_ends_the_worker():
    watch, clock, ended = _watch([None])
    clock.now += 10_000
    watch.check()
    assert ended == []


def test_memory_line_is_logged_at_start_and_then_hourly(caplog):
    watch, clock, _ = _watch([150.0])
    with caplog.at_level(logging.INFO):
        watch.check()
        clock.now += 60
        watch.check()
        clock.now += 3540
        watch.check()
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("memory web")]
    assert lines == ["memory web: rss=150MB", "memory web: rss=150MB"]


def test_recycle_is_logged(caplog):
    watch, clock, _ = _watch([260.0])
    clock.now += 120
    with caplog.at_level(logging.INFO):
        watch.check()
    assert any("recycling the web worker" in r.getMessage() for r in caplog.records)


def test_watch_is_off_when_both_settings_are_zero():
    watch, _, _ = _watch([100.0], cap=0, log_seconds=0)
    assert not watch.enabled


def test_start_sh_runs_one_gunicorn_uvicorn_worker_with_the_cap_on():
    start = (Path(__file__).resolve().parents[1] / "start.sh").read_text()
    assert "exec gunicorn app.main:app" in start
    assert "app.core.web_memory.DrainCappedWorker" in start
    assert "--workers 1" in start
    assert "--timeout 0" in start
    assert "--config python:app.core.gunicorn_conf" in start
    assert 'WEB_RECYCLE_RSS_MB="${WEB_RECYCLE_RSS_MB:-180}"' in start


def test_restart_waits_for_requests_in_flight_to_finish():
    busy = [2]
    watch, clock, ended = _watch([250.0], busy=busy)
    clock.now += 120
    watch.check()
    clock.now += 15
    watch.check()
    assert ended == []
    busy[0] = 0
    clock.now += 15
    watch.check()
    assert ended == [True]


def test_restart_goes_ahead_when_never_idle_for_the_idle_wait():
    watch, clock, ended = _watch([250.0], busy=[1])
    clock.now += 120
    watch.check()
    clock.now += web_memory.IDLE_WAIT_SECONDS - 1
    watch.check()
    assert ended == []
    clock.now += 1
    watch.check()
    assert ended == [True]


def test_dropping_under_the_cap_resets_the_idle_wait():
    rss, busy = [250.0], [1]
    watch, clock, ended = _watch(rss, busy=busy)
    clock.now += 120
    watch.check()
    rss[0] = 150.0
    clock.now += 100
    watch.check()
    rss[0] = 250.0
    clock.now += 100
    watch.check()
    assert ended == []


def test_drain_is_capped_so_one_slow_request_cannot_hold_the_queue():
    assert DrainCappedWorker.CONFIG_KWARGS["timeout_graceful_shutdown"] == web_memory.DRAIN_SECONDS
    assert web_memory.DRAIN_SECONDS <= 10


def test_memory_restart_shortens_the_drain_to_stay_under_the_health_check(monkeypatch):
    """Render fails a health check that takes over 5 s. A memory restart
    drains for RECYCLE_DRAIN_SECONDS, plus a sub-second fork."""
    assert web_memory.RECYCLE_DRAIN_SECONDS <= 3

    class _Config:
        timeout_graceful_shutdown = web_memory.DRAIN_SECONDS

    class _Worker:
        config = _Config()

    signals = []
    monkeypatch.setattr(web_memory, "_worker", _Worker())
    monkeypatch.setattr(web_memory.os, "kill", lambda pid, sig: signals.append(sig))
    web_memory._end_this_worker()
    assert _Worker.config.timeout_graceful_shutdown == web_memory.RECYCLE_DRAIN_SECONDS
    assert signals == [web_memory.signal.SIGTERM]


def test_gunicorn_preloads_the_app_and_drops_the_db_pool_in_each_worker(monkeypatch):
    from app import database
    from app.core import gunicorn_conf

    assert gunicorn_conf.preload_app is True
    disposed = []
    monkeypatch.setattr(database.engine, "dispose", lambda close=True: disposed.append(close))
    gunicorn_conf.post_fork(None, None)
    assert disposed == [False]


def test_in_flight_counter_counts_http_requests_only():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    seen = []
    app = FastAPI()

    @app.get("/x")
    def x():
        seen.append(InFlightRequests.count)
        return {}

    app.add_middleware(InFlightRequests)
    with TestClient(app) as client:
        assert client.get("/x").status_code == 200
    assert seen == [1]
    assert InFlightRequests.count == 0


# Run in a fresh interpreter: import the app the way the gunicorn master does,
# with Sentry switched on, then fork a worker the way gunicorn does and check
# what the child inherits. The DSN points at a closed local port and the
# PostgreSQL URL at nothing, so no real credentials or network are involved.
_FORK_CHECK = """
import gc, os, socket, sqlite3, sys, threading, traceback

import app.main  # noqa: F401
import sentry_sdk
from app.database import engine

check_queries = sys.argv[1] == "query"
assert sentry_sdk.get_client().is_active(), "Sentry should be on"
assert [t.name for t in threading.enumerate()] == ["MainThread"], threading.enumerate()
objs = gc.get_objects()
assert not any(isinstance(o, sqlite3.Connection) for o in objs)
assert not any(isinstance(o, socket.socket) for o in objs)
assert engine.pool.checkedin() == 0 and engine.pool.checkedout() == 0
parent_pool = engine.pool

pid = os.fork()
if pid == 0:
    try:
        from app.core import gunicorn_conf

        gunicorn_conf.pre_fork(None, None)
        gunicorn_conf.post_fork(None, None)
        assert engine.pool is not parent_pool, "child must get its own pool"
        assert engine.pool.checkedin() == 0 and engine.pool.checkedout() == 0
        if check_queries:
            with engine.connect() as conn:
                assert conn.exec_driver_sql("select 1").scalar() == 1
        sentry_sdk.capture_message("fork check")
        names = [t.name for t in threading.enumerate()]
        assert "sentry-sdk.BackgroundWorker" in names, names
        os._exit(0)
    except BaseException:
        traceback.print_exc()
        os._exit(1)

_, status = os.waitpid(pid, 0)
assert os.waitstatus_to_exitcode(status) == 0, "child checks failed"
assert engine.pool is parent_pool, "the child must not change the parent's pool"
assert engine.pool.checkedin() == 0 and engine.pool.checkedout() == 0
if check_queries:
    with engine.connect() as conn:
        assert conn.exec_driver_sql("select 1").scalar() == 1
print("ok")
"""


def _run_fork_check(database_url: str, mode: str) -> None:
    import os
    import subprocess
    import sys

    env = {
        **os.environ,
        "DATABASE_URL": database_url,
        "SENTRY_DSN": "https://public@127.0.0.1:9/1",
    }
    result = subprocess.run(
        [sys.executable, "-c", _FORK_CHECK, mode],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip().endswith("ok")


def test_forked_worker_inherits_no_connection_thread_or_socket_on_sqlite(tmp_path):
    """Production's database (SQLite on the disk), with Sentry on."""
    _run_fork_check(f"sqlite:///{tmp_path / 'fork.db'}", "query")


def test_forked_worker_inherits_no_connection_on_a_postgresql_config():
    """A PostgreSQL URL with Sentry on: the import and the fork must not
    connect. Nothing listens at the address, so no query is made."""
    import pytest

    pytest.importorskip("psycopg")
    _run_fork_check("postgresql+psycopg://bulletin:unused@127.0.0.1:9/bulletin", "no-query")
