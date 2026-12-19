"""Event retention (60 days after the actual end) and provenance pruning."""

import json
import os
from datetime import UTC, date, datetime, time, timedelta

import pytest

from app.models.ai_label_reuse import AiLabelReuse
from app.models.audit_log import AuditLog
from app.models.event import Event
from app.models.event_provenance import EventProvenance
from app.models.scheduler import SchedulerLeader
from app.models.suggestion import Suggestion
from app.models.user_engagement import AlertDelivery, SavedEvent
from app.services import retention
from app.services.retention import (
    ELIGIBLE,
    EXPIRED,
    NO_RELIABLE_END,
    RECENT,
    UPCOMING,
    EventDates,
    PlanError,
    effective_end,
    execute_events,
    execute_provenance,
    load_approved_plan,
    plan_event_retention,
    read_plan_ids,
    repeated_provenance_ids,
    retention_class,
    write_plan,
)

NOW = datetime(2027, 2, 19, 15, 0, tzinfo=UTC)
TODAY = NOW.date()


def _dates(start, end=None, start_time=None, tz="America/New_York"):
    return EventDates(1, start, end, start_time, False, tz, None)


# --- the policy's dates --------------------------------------------------------


def test_exhibition_counts_from_its_last_day_not_its_first():
    exhibit = _dates(date(2026, 10, 1), date(2026, 12, 20))
    on_feb_18 = datetime(2027, 2, 18, 15, 0, tzinfo=UTC)
    assert retention_class(exhibit, on_feb_18) == ELIGIBLE  # 60 days ended: kept
    assert retention_class(exhibit, NOW) == EXPIRED  # Feb 19: deletable
    assert retention_class(exhibit, datetime(2026, 12, 20, 15, tzinfo=UTC)) == UPCOMING


def test_multi_day_festival_is_protected_until_its_final_day_ends():
    festival = _dates(date(2026, 12, 1), date(2027, 2, 19))
    assert retention_class(festival, NOW) == UPCOMING
    assert retention_class(festival, NOW + timedelta(days=1)) == RECENT


def test_days_are_counted_in_the_event_own_timezone():
    # 03:00 UTC on Feb 19 is still Feb 18 in New York: 60 days, not 61.
    early = datetime(2027, 2, 19, 3, 0, tzinfo=UTC)
    exhibit = _dates(date(2026, 10, 1), date(2026, 12, 20))
    assert retention_class(exhibit, early) == ELIGIBLE
    utc_exhibit = _dates(date(2026, 10, 1), date(2026, 12, 20), tz="UTC")
    assert retention_class(utc_exhibit, early) == EXPIRED


@pytest.mark.parametrize(
    ("start", "end", "start_time", "expected"),
    [
        (date(2026, 9, 1), None, None, None),  # no end, no time: not reliable
        (date(2026, 9, 1), date(2026, 8, 1), None, None),  # end before start
        (date(2026, 9, 1), None, time(19, 0), date(2026, 9, 1)),  # timed one-day
        (None, None, None, None),
    ],
)
def test_effective_end(start, end, start_time, expected):
    assert effective_end(start, end, start_time) == expected


def test_all_day_listing_without_an_end_date_is_never_assumed_finished():
    row = EventDates(1, date(2026, 9, 1), None, None, True, "UTC", None)
    assert retention_class(row, NOW) == NO_RELIABLE_END


def test_thirty_to_sixty_days_is_eligible_but_not_deleted(db_session, make_city, make_event):
    city = make_city()
    make_event(city, start_date=TODAY - timedelta(days=45), start_time=time(10))
    plan = plan_event_retention(db_session, now=NOW)
    assert plan.classes[ELIGIBLE] == 1
    assert plan.deletable_ids == []


# --- protections ----------------------------------------------------------------


def _old(make_event, city, **values):
    values.setdefault("start_date", TODAY - timedelta(days=90))
    values.setdefault("start_time", time(18))
    values.setdefault("canonical_url", f"https://example.com/{len(values)}-{id(values)}")
    return make_event(city, **values)


def test_each_protection_keeps_an_expired_event(db_session, make_city, make_event, make_user,
                                                make_category):
    city = make_city()
    user = make_user(email="saver@example.com")
    category = make_category()
    plain = _old(make_event, city)
    saved = _old(make_event, city)
    db_session.add(SavedEvent(user_id=user.id, event_id=saved.id))
    override = _old(make_event, city, category_override_id=category.id)
    corrected = _old(make_event, city, corrected_venue="Main Hall")
    manual = _old(make_event, city, origin="manual")
    review = _old(make_event, city, review_status="needs_review")
    possible = _old(make_event, city, duplicate_status="possible_duplicate")
    preferred = _old(make_event, city)
    _old(make_event, city, duplicate_status="confirmed_duplicate",
         duplicate_preferred_event_id=preferred.id)
    reported = _old(make_event, city)
    db_session.add(
        Suggestion(kind="bug", title="t", status="new", page_url=f"/events/{reported.id}?x=1")
    )
    closed_report = _old(make_event, city)
    db_session.add(
        Suggestion(kind="bug", title="t", status="done", page_url=f"/events/{closed_report.id}")
    )
    audited = _old(make_event, city)
    db_session.add(AuditLog(action="event.hide", entity_type="event", entity_id=audited.id))
    reused = _old(make_event, city)
    db_session.add(AiLabelReuse(
        mode="shadow", kind="category", event_id=reused.id, city_id=city.id, website_id=0,
        content_digest="d", input_hash="h", category_id=category.id, support_count=2,
    ))
    listed = _old(make_event, city, scraped_at=NOW - timedelta(days=3))
    parent = _old(make_event, city, is_recurrence_parent=True)
    past_occurrence = _old(make_event, city, recurrence_parent_id="series-1")
    _old(make_event, city, recurrence_parent_id="series-1",
         start_date=TODAY + timedelta(days=7))
    finished_series = _old(make_event, city, recurrence_parent_id="series-2")
    db_session.add(Suggestion(kind="bug", title="t", status="new", page_url=None))
    db_session.commit()

    plan = plan_event_retention(db_session, now=NOW)

    assert set(plan.deletable_ids) == {plain.id, closed_report.id, finished_series.id}
    kept = {saved, override, corrected, manual, review, possible, preferred, reported,
            audited, reused, listed, parent, past_occurrence}
    assert not {e.id for e in kept} & set(plan.deletable_ids)
    assert plan.protected["series_still_active"] == 1
    assert plan.protected["open_suggestion_or_bug_report"] == 1


def test_a_null_in_any_protection_list_never_empties_the_result(db_session, make_city,
                                                                 make_event):
    # The Dec 18 read-only count printed 0 deletable because one NULL inside
    # NOT (a OR b ...) dropped every row. Sets of ids cannot do that.
    city = make_city()
    old = _old(make_event, city)
    db_session.add(AuditLog(action="x", entity_type="event", entity_id=None))
    db_session.add(Suggestion(kind="bug", title="t", status="new", page_url=None))
    db_session.commit()
    assert plan_event_retention(db_session, now=NOW).deletable_ids == [old.id]


# --- provenance pruning -------------------------------------------------------------


def _prov(db, event, website_id, run_id, record="a", history=("x",), paths=None):
    row = EventProvenance(
        event_id=event.id,
        extraction_run_id=None,
        website_id=website_id,
        source_page="https://example.com/feed",
        extraction_pattern="json_ld_event",
        pattern_version="1",
        raw_record_hash=record,
        source_response_hash=f"page-{run_id}",  # changes every run; not content
        field_source_paths=paths or {"title": "$.name", "start": "$.startDate"},
        transformation_history=list(history),
    )
    db.add(row)
    db.commit()
    return row


def test_pruning_keeps_first_every_change_and_latest(db_session, make_city, make_event,
                                                       make_website):
    city = make_city()
    site = make_website(city)
    event = make_event(city, website=site, start_date=TODAY)
    rows = [
        _prov(db_session, event, site.id, 1, "a"),  # first: kept
        _prov(db_session, event, site.id, 2, "a"),  # repeat
        _prov(db_session, event, site.id, 3, "a"),  # repeat
        _prov(db_session, event, site.id, 4, "b"),  # change: kept
        _prov(db_session, event, site.id, 5, "a"),  # change back: kept
        _prov(db_session, event, site.id, 6, "a", paths={"title": "$.title"}),  # lineage change
        _prov(db_session, event, site.id, 7, "a", paths={"title": "$.title"}),  # latest: kept
    ]
    recheck = [
        _prov(db_session, event, site.id, 8, "r", history=("recheck:confirmed",)),
        _prov(db_session, event, site.id, 9, "r", history=("recheck:confirmed",)),
    ]
    assert list(repeated_provenance_ids(db_session)) == [rows[1].id, rows[2].id]

    report = execute_provenance(db_session, [rows[1].id, rows[2].id, rows[3].id,
                                             rows[6].id, recheck[1].id])

    remaining = {r.id for r in db_session.query(EventProvenance)}
    assert remaining == {rows[0].id, rows[3].id, rows[4].id, rows[5].id, rows[6].id,
                         recheck[0].id, recheck[1].id}
    assert report.provenance_deleted == 2
    assert report.provenance_skipped == 3  # a change, the latest rows are refused


def test_pruning_skips_events_that_are_deleted_whole(db_session, make_city, make_event,
                                                      make_website):
    city = make_city()
    site = make_website(city)
    event = make_event(city, website=site, start_date=TODAY)
    for run in range(3):
        _prov(db_session, event, site.id, run)
    assert list(repeated_provenance_ids(db_session, exclude_event_ids={event.id})) == []


# --- plans and execution ---------------------------------------------------------------


@pytest.fixture
def frozen_now(monkeypatch):
    real = datetime

    class Frozen(real):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz else NOW.replace(tzinfo=None)

    monkeypatch.setattr(retention, "datetime", Frozen)


def test_plan_files_and_approved_execution(tmp_path, db_session, make_city, make_event,
                                           make_website, make_user, frozen_now):
    city = make_city()
    site = make_website(city)
    user = make_user(email="alerts@example.com")
    doomed = _old(make_event, city, website=site)
    kept = _old(make_event, city, website=site, duplicate_status="possible_duplicate")
    for run in range(3):
        _prov(db_session, doomed, site.id, run)
        _prov(db_session, kept, site.id, run)
    db_session.add(AlertDelivery(user_id=user.id, alert_key="a1", channel="email",
                                 event_id=doomed.id, title="t", body="b"))
    db_session.commit()

    summary = write_plan(db_session, tmp_path, now=NOW)
    assert summary["events"]["count"] == 1
    assert summary["events"]["their_provenance_rows"] == 3
    assert summary["provenance"]["count"] == 1  # kept's middle repeat
    assert json.loads((tmp_path / "summary.json").read_text())["ended_over_60_days"] == 2

    with pytest.raises(PlanError):
        load_approved_plan(tmp_path, "0" * 64)
    approved = load_approved_plan(tmp_path, summary["plan_sha256"])

    doomed_id, kept_id = doomed.id, kept.id
    report = execute_events(db_session, read_plan_ids(tmp_path, approved, "events"), now=NOW)
    assert (report.events_deleted, report.event_provenance_deleted,
            report.alert_deliveries_detached) == (1, 3, 1)
    db_session.expire_all()
    assert db_session.get(Event, doomed_id) is None
    delivery = db_session.query(AlertDelivery).one()
    assert delivery.event_id is None  # alert history kept, detached

    report = execute_provenance(db_session, read_plan_ids(tmp_path, approved, "provenance"))
    assert report.provenance_deleted == 1
    assert db_session.query(EventProvenance).filter_by(event_id=kept_id).count() == 2


def test_a_changed_list_is_refused(tmp_path, db_session, make_city, make_event, frozen_now):
    _old(make_event, make_city())
    summary = write_plan(db_session, tmp_path, now=NOW, include_provenance=False)
    (tmp_path / "events.txt").write_text("1\n2\n3\n")
    with pytest.raises(PlanError):
        load_approved_plan(tmp_path, summary["plan_sha256"])


def test_execution_rechecks_each_batch(db_session, make_city, make_event, make_user):
    city = make_city()
    user = make_user(email="late-saver@example.com")
    event = _old(make_event, city)
    # Saved after the plan was approved: the batch re-check keeps it.
    db_session.add(SavedEvent(user_id=user.id, event_id=event.id))
    db_session.commit()
    report = execute_events(db_session, [event.id], now=NOW)
    assert report.events_deleted == 0 and report.events_skipped_now_protected == 1
    assert db_session.get(Event, event.id) is not None


def test_scheduler_must_be_idle(db_session):
    assert retention.scheduler_is_idle(db_session, now=NOW)
    db_session.add(SchedulerLeader(id=1, holder="h", heartbeat_at=NOW - timedelta(minutes=1)))
    db_session.commit()
    assert not retention.scheduler_is_idle(db_session, now=NOW)
    assert retention.scheduler_is_idle(db_session, now=NOW + timedelta(minutes=10))


# --- write only on change, past any number of rechecks ------------------------------


def test_many_rechecks_never_hide_the_previous_import_row(db_session, make_city, make_event,
                                                          make_website):
    from app.models.extraction_run import ExtractionRun
    from app.repositories.event_provenance import record_import_provenance

    city = make_city()
    site = make_website(city)
    event = make_event(city, website=site, start_date=TODAY)

    def run(kind):
        r = ExtractionRun(website_id=site.id, run_type=kind, status="success",
                          source_url="", started_at=NOW)
        db_session.add(r)
        db_session.commit()
        return r

    fields = dict(
        website_id=site.id, source_page="https://example.com/feed",
        extraction_pattern="json_ld_event", pattern_version="1", raw_record_hash="a",
        source_response_hash="p", field_source_paths={"title": "$.name"},
        transformation_history=["x"],
    )
    first = record_import_provenance(db_session, event_id=event.id,
                                     extraction_run_id=run("manual").id, **fields)
    db_session.commit()
    assert first is not None
    for _ in range(120):  # far more than one page of rechecks since that import
        db_session.add(EventProvenance(
            event_id=event.id, extraction_run_id=run("recheck").id, website_id=site.id,
            source_page="https://example.com/e/1", extraction_pattern="json_ld_event",
            pattern_version="1", raw_record_hash="r", source_response_hash="b",
            field_source_paths={"venue": "$.v"}, transformation_history=["recheck:confirmed"],
        ))
    db_session.commit()

    again = record_import_provenance(db_session, event_id=event.id,
                                     extraction_run_id=run("manual").id, **fields)
    assert again is None  # still a repeat of the import row 120 rechecks back
    changed = record_import_provenance(
        db_session, event_id=event.id, extraction_run_id=run("manual").id,
        **{**fields, "raw_record_hash": "b"},
    )
    assert changed is not None


def _retention_cli():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "retention_cli", Path(__file__).resolve().parents[1] / "scripts" / "retention.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_execute_refused_unless_imports_are_paused(
    tmp_path, db_session, make_city, make_event, monkeypatch, capsys
):
    from app.config import get_settings

    _old(make_event, make_city())
    plan_dir = tmp_path / "plan"
    summary = write_plan(db_session, plan_dir, now=NOW, include_provenance=False)
    pause = tmp_path / "bulletin-scheduler.pause"
    monkeypatch.setattr(get_settings(), "scheduler_pause_file", str(pause))
    lock = tmp_path / "maintenance.lock"
    monkeypatch.setattr(get_settings(), "maintenance_lock_file", str(lock))
    argv = ["retention.py", "execute", "--out", str(plan_dir),
            "--confirm", summary["plan_sha256"], "--part", "events"]
    monkeypatch.setattr("sys.argv", argv)
    cli = _retention_cli()

    assert cli.main() == 2
    assert "imports are not paused" in capsys.readouterr().out

    pause.touch()
    lock.write_text("1\n")  # another cleanup is running
    assert cli.main() == 3
    assert "another cleanup" in capsys.readouterr().out
    lock.unlink()

    assert cli.main() == 0
    out = capsys.readouterr().out
    assert "refused" not in out
    if db_session.get_bind().dialect.name == "sqlite":
        assert "checkpoint:" in out
    assert not lock.exists()


# --- imports must stay stopped for the whole run (review of 217b0c4) -------------------


def _fake_proc(root, processes):
    root.mkdir(parents=True, exist_ok=True)
    processes = {1: ["/sbin/init"], **processes}
    for pid, argv in processes.items():
        if (root / str(pid)).exists():
            continue
        (root / str(pid)).mkdir(parents=True)
        (root / str(pid) / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    (root / "self").mkdir(exist_ok=True)
    return str(root)


def test_scheduler_processes_are_found_in_proc(tmp_path):
    proc = _fake_proc(tmp_path / "proc", {
        101: ["python", "-m", "app.scheduler"],
        102: ["gunicorn", "app.main:app"],
        103: ["bash", "-c", "grep app.scheduler log"],
    })
    assert retention.scheduler_process_ids(proc) == [101]


def test_process_inspection_fails_closed(tmp_path, db_session):
    with pytest.raises(retention.ProcessCheckError):
        retention.scheduler_process_ids(str(tmp_path / "missing"))
    (tmp_path / "empty").mkdir()
    with pytest.raises(retention.ProcessCheckError):
        retention.scheduler_process_ids(str(tmp_path / "empty"))
    # A process whose command line cannot be read is not assumed harmless.
    proc = _fake_proc(tmp_path / "proc", {})
    (tmp_path / "proc" / "202").mkdir()
    (tmp_path / "proc" / "202" / "cmdline").mkdir()
    with pytest.raises(retention.ProcessCheckError, match="202"):
        retention.scheduler_process_ids(proc)
    # One that exited between the listing and the read is skipped.
    (tmp_path / "proc" / "202" / "cmdline").rmdir()
    assert retention.scheduler_process_ids(proc) == []
    pause = tmp_path / "pause"
    pause.touch()
    problems = retention.quiescence_problems(
        db_session, pause_file=str(pause), proc_root=str(tmp_path / "missing"), now=NOW
    )
    assert problems and "cannot list processes" in problems[0]


def test_quiescence_needs_switch_no_process_and_no_heartbeat(tmp_path, db_session):
    pause = tmp_path / "pause"
    empty_proc = _fake_proc(tmp_path / "proc", {})
    busy_proc = _fake_proc(tmp_path / "proc2", {7: ["python", "-m", "app.scheduler"]})

    problems = retention.quiescence_problems(db_session, pause_file=str(pause),
                                             proc_root=empty_proc, now=NOW)
    assert len(problems) == 1 and "pause file" in problems[0]

    pause.touch()
    assert retention.quiescence_problems(db_session, pause_file=str(pause),
                                         proc_root=empty_proc, now=NOW) == []
    # A draining scheduler is still a writer, whatever its heartbeat says.
    problems = retention.quiescence_problems(db_session, pause_file=str(pause),
                                             proc_root=busy_proc, now=NOW)
    assert problems == ["scheduler process still running: [7]"]

    db_session.add(SchedulerLeader(id=1, holder="h", heartbeat_at=NOW - timedelta(minutes=2)))
    db_session.commit()
    problems = retention.quiescence_problems(db_session, pause_file=str(pause),
                                             proc_root=empty_proc, now=NOW)
    assert problems and "heartbeat" in problems[0]
    assert retention.quiescence_problems(db_session, pause_file="", proc_root=empty_proc,
                                         now=NOW + timedelta(minutes=10))


def _three_old_events(make_event, make_city):
    city = make_city()
    return [_old(make_event, city, canonical_url=f"https://example.com/q{i}").id
            for i in range(3)]


def test_removing_the_pause_file_stops_the_run_before_the_next_batch(
    tmp_path, db_session, make_city, make_event, frozen_now
):
    ids = _three_old_events(make_event, make_city)
    pause = tmp_path / "pause"
    pause.touch()
    guard = retention.quiescence_guard(
        db_session, pause_file=str(pause), proc_root=_fake_proc(tmp_path / "proc", {})
    )
    calls = 0

    def guard_then_remove_marker():
        nonlocal calls
        guard()
        calls += 1
        if calls == 1:
            pause.unlink()  # someone resumes imports during the cleanup

    with pytest.raises(PlanError, match="no longer paused"):
        execute_events(db_session, ids, batch_size=1, now=NOW, guard=guard_then_remove_marker)
    db_session.expire_all()
    remaining = [i for i in ids if db_session.get(Event, i) is not None]
    assert remaining == ids[1:]


def test_a_scheduler_restart_mid_run_stops_it(tmp_path, db_session, make_city, make_event,
                                             frozen_now):
    ids = _three_old_events(make_event, make_city)
    pause = tmp_path / "pause"
    pause.touch()
    proc_root = tmp_path / "proc"
    guard = retention.quiescence_guard(db_session, pause_file=str(pause),
                                       proc_root=_fake_proc(proc_root, {}))
    calls = 0

    def guard_then_restart():
        nonlocal calls
        guard()
        calls += 1
        if calls == 1:
            # start.sh started a scheduler again: a process and a fresh heartbeat.
            _fake_proc(proc_root, {55: ["python", "-m", "app.scheduler"]})
            db_session.add(SchedulerLeader(id=1, holder="new", heartbeat_at=NOW))
            db_session.commit()

    with pytest.raises(PlanError, match="scheduler process still running"):
        execute_events(db_session, ids, batch_size=1, now=NOW, guard=guard_then_restart)
    db_session.expire_all()
    assert [i for i in ids if db_session.get(Event, i) is not None] == ids[1:]


def test_provenance_run_checks_the_guard_before_every_batch(db_session):
    seen = []

    def guard():
        seen.append(len(seen))
        if len(seen) == 2:
            raise PlanError("imports are no longer paused: test")

    with pytest.raises(PlanError):
        execute_provenance(db_session, [1, 2, 3], batch_size=1, guard=guard)
    assert seen == [0, 1]


def test_room_to_write_uses_the_actual_checkpoint_result(db_session):
    done = retention.CheckpointResult(busy=0, log_frames=40, checkpointed_frames=40)
    stuck = retention.CheckpointResult(busy=1, log_frames=40, checkpointed_frames=12)
    partial = retention.CheckpointResult(busy=0, log_frames=40, checkpointed_frames=12)
    small, large = 1024, 1024 ** 3
    retention.require_room_to_write(db_session, done, free=small)
    retention.require_room_to_write(db_session, stuck, free=large)
    retention.require_room_to_write(db_session, None, free=small)
    for result in (stuck, partial):
        with pytest.raises(PlanError, match="checkpoint did not finish"):
            retention.require_room_to_write(db_session, result, free=small)


def test_checkpoint_reports_sqlite_result(db_session):
    result = retention.checkpoint(db_session)
    if db_session.get_bind().dialect.name == "sqlite":
        assert result is not None and result.busy == 0
    else:
        assert result is None


def test_each_batch_holds_the_write_lock_while_it_checks_and_deletes(
    tmp_path, db_session, make_city, make_event, frozen_now
):
    """A writer that starts during a batch (a scheduler restarted by hand, the web
    app, a shell) cannot write until the batch commits: the check and the deletes
    happen under one write lock, so nothing can slip in between them."""
    import sqlite3

    if db_session.get_bind().dialect.name != "sqlite":
        pytest.skip("SQLite write lock")
    ids = _three_old_events(make_event, make_city)
    db_path = retention.database_path(db_session)
    blocked = []

    def guard():
        other = sqlite3.connect(db_path, timeout=0)
        try:
            other.execute(
                "INSERT INTO scheduler_leader (id, holder, heartbeat_at) "
                "VALUES (99, 'intruder', CURRENT_TIMESTAMP)"
            )
            other.commit()
        except sqlite3.OperationalError as exc:
            blocked.append(str(exc))
        finally:
            other.close()

    report = execute_events(db_session, ids, batch_size=1, now=NOW, guard=guard)
    assert report.events_deleted == 3
    assert len(blocked) == 3 and all("locked" in b for b in blocked)
    # Once the run is over, other writers work again.
    other = sqlite3.connect(db_path, timeout=5)
    other.execute("DELETE FROM scheduler_leader WHERE id = 99")
    other.commit()
    other.close()


def test_a_failed_guard_releases_the_write_lock(tmp_path, db_session, make_city, make_event,
                                                frozen_now):
    import sqlite3

    if db_session.get_bind().dialect.name != "sqlite":
        pytest.skip("SQLite write lock")
    ids = _three_old_events(make_event, make_city)

    def guard():
        raise PlanError("imports are no longer paused: test")

    with pytest.raises(PlanError):
        execute_events(db_session, ids, batch_size=1, now=NOW, guard=guard)
    other = sqlite3.connect(retention.database_path(db_session), timeout=0)
    other.execute("UPDATE scheduler_leader SET id = id WHERE 0")
    other.commit()
    other.close()


def test_maintenance_lock_is_exclusive_and_removed_on_exit(tmp_path):
    path = str(tmp_path / "maintenance.lock")
    with retention.MaintenanceLock(path):
        assert os.path.exists(path)
        with pytest.raises(PlanError, match="another cleanup"), retention.MaintenanceLock(path):
            pass
        assert os.path.exists(path)
    assert not os.path.exists(path)
    with pytest.raises(RuntimeError), retention.MaintenanceLock(path):
        raise RuntimeError("batch failed")
    assert not os.path.exists(path)
    with pytest.raises(PlanError), retention.MaintenanceLock(""):
        pass


# --- low disk space: measured batch budget, interruption, partial reports -------------


def test_budget_is_unlimited_with_room_and_measured_without(db_session, monkeypatch):
    free = {"bytes": 1024 ** 3}
    monkeypatch.setattr(retention, "free_bytes", lambda db: free["bytes"])
    monkeypatch.setattr(retention, "wal_bytes", lambda db: 4_000_000)
    monkeypatch.setattr(retention, "page_size", lambda db: 4096)
    budget = retention._Budget(200)
    assert budget.next_size(db_session) == 200

    free["bytes"] = 1024
    assert budget.next_size(db_session) == 1  # nothing measured yet: one id
    # That id wrote 25 frames: about 103 KB. Half of a 4 MB WAL fits 19 more.
    budget.observe(db_session, 1, retention.CheckpointResult(0, 25, 25))
    assert budget.next_size(db_session) == 19
    # A costlier batch later raises the estimate (never lowers it).
    budget.observe(db_session, 19, retention.CheckpointResult(0, 19 * 50, 19 * 50))
    assert budget.next_size(db_session) == 9
    budget.observe(db_session, 9, retention.CheckpointResult(0, 9, 9))
    assert budget.next_size(db_session) == 9

    monkeypatch.setattr(retention, "wal_bytes", lambda db: 100_000)
    with pytest.raises(PlanError, match="stopping before the disk fills"):
        budget.next_size(db_session)


def test_low_space_run_starts_with_one_id_and_grows_from_measurements(
    db_session, make_city, make_event, frozen_now, monkeypatch
):
    ids = _three_old_events(make_event, make_city)
    monkeypatch.setattr(retention, "free_bytes", lambda db: 1024)
    monkeypatch.setattr(retention, "wal_bytes", lambda db: 10_000_000)
    monkeypatch.setattr(retention, "checkpoint",
                        lambda db: retention.CheckpointResult(0, 10, 10))
    sizes = []
    real = retention._Budget.next_size

    def spy(self, db):
        size = real(self, db)
        sizes.append(size)
        return size

    monkeypatch.setattr(retention._Budget, "next_size", spy)
    report = execute_events(db_session, ids, batch_size=200, now=NOW)
    assert report.events_deleted == 3
    # One id first; then 10 frames (about 41 KB) per id against half of a
    # 10 MB WAL allows 121, capped to the 2 ids left by the list itself.
    assert sizes == [1, 121]


def test_disk_full_mid_batch_rolls_it_back_and_reports_what_was_committed(
    db_session, make_city, make_event, make_website, frozen_now, monkeypatch
):
    from sqlalchemy.exc import OperationalError

    city = make_city()
    site = make_website(city)
    ids = [_old(make_event, city, canonical_url=f"https://example.com/f{i}").id
           for i in range(3)]
    for event_id in ids:
        _prov(db_session, db_session.get(Event, event_id), site.id, 1)
    real_execute = db_session.execute
    deletes = {"n": 0}

    def execute(statement, *args, **kwargs):
        if getattr(statement, "is_delete", False) and statement.table.name == "events":
            deletes["n"] += 1
            if deletes["n"] == 2:
                raise OperationalError("DELETE", {}, Exception("database or disk is full"))
        return real_execute(statement, *args, **kwargs)

    monkeypatch.setattr(db_session, "execute", execute)
    with pytest.raises(PlanError, match="disk is full") as stopped:
        execute_events(db_session, ids, batch_size=1, now=NOW)
    monkeypatch.undo()

    assert stopped.value.report.events_deleted == 1
    assert stopped.value.report.event_provenance_deleted == 1
    db_session.expire_all()
    # The failed batch left no half-deleted event: event 2 and its history stay.
    assert db_session.get(Event, ids[0]) is None
    for event_id in ids[1:]:
        assert db_session.get(Event, event_id) is not None
        assert db_session.query(EventProvenance).filter_by(event_id=event_id).count() == 1


def test_a_failed_checkpoint_after_commit_reports_the_committed_batch(
    db_session, make_city, make_event, frozen_now, monkeypatch
):
    ids = _three_old_events(make_event, make_city)
    monkeypatch.setattr(retention, "free_bytes", lambda db: 1024)
    monkeypatch.setattr(retention, "wal_bytes", lambda db: 10_000_000)
    monkeypatch.setattr(retention, "checkpoint",
                        lambda db: retention.CheckpointResult(1, 10, 3))
    with pytest.raises(PlanError, match="batch committed, then stopped") as stopped:
        execute_events(db_session, ids, batch_size=200, now=NOW)
    assert stopped.value.report.events_deleted == 1
    db_session.expire_all()
    assert db_session.get(Event, ids[0]) is None
    assert db_session.get(Event, ids[1]) is not None
