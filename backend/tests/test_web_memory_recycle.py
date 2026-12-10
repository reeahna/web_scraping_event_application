"""The web worker's memory watch: hourly log line, and a self-restart over the
cap that only start.sh (gunicorn) turns on."""

from __future__ import annotations

import logging
from pathlib import Path

from app.config import Settings
from app.core.web_memory import WebMemoryWatch


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _watch(rss, *, cap=200, min_uptime=600, log_seconds=3600):
    clock = _Clock()
    ended: list[bool] = []
    watch = WebMemoryWatch(
        log_seconds=log_seconds,
        recycle_rss_mb=cap,
        min_uptime_seconds=min_uptime,
        rss_reader=lambda: rss[0],
        clock=clock,
        end_worker=lambda: ended.append(True),
    )
    return watch, clock, ended


def test_recycling_is_off_by_default_so_plain_uvicorn_never_ends_itself():
    assert Settings(_env_file=None).web_recycle_rss_mb == 0
    watch, clock, ended = _watch([900.0], cap=0)
    clock.now += 10_000
    watch.check()
    assert ended == []


def test_worker_over_the_cap_ends_itself_once():
    rss = [250.0]
    watch, clock, ended = _watch(rss)
    clock.now += 600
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
    clock.now += 599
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
    clock.now += 600
    with caplog.at_level(logging.INFO):
        watch.check()
    assert any("recycling the web worker" in r.getMessage() for r in caplog.records)


def test_watch_is_off_when_both_settings_are_zero():
    watch, _, _ = _watch([100.0], cap=0, log_seconds=0)
    assert not watch.enabled


def test_start_sh_runs_one_gunicorn_uvicorn_worker_with_the_cap_on():
    start = (Path(__file__).resolve().parents[1] / "start.sh").read_text()
    assert "exec gunicorn app.main:app" in start
    assert "uvicorn_worker.UvicornWorker" in start
    assert "--workers 1" in start
    assert "--timeout 0" in start
    assert 'WEB_RECYCLE_RSS_MB="${WEB_RECYCLE_RSS_MB:-200}"' in start
