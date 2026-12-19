"""Event retention and provenance pruning: plan first, delete only an
approved plan.

Policy (ahna, 2026-12-18): an event is kept for 60 days after it actually
ended. Under 30 days it is kept; 30 to 60 days it is eligible but still kept
(deleting that tier needs its own approval, which this module does not
offer); over 60 days it is deleted only when no protection applies. Upcoming
and running events are never deleted.

* The effective end is the stored end_date. With no end_date, it is the
  start_date only for a timed one-day event (it has a start time). Anything
  else has no reliable end and is protected: no end date and no start time,
  an all-day listing with no end date (it may be an open-ended exhibit), and
  an end date before the start date.
* Days are counted in the event's own timezone (its town's when it has
  none), so an exhibit ending Dec 20 is 60 days ended on Feb 18 and
  deletable from Feb 19.
* Recurring events are one row per occurrence and each is judged by its own
  dates. A recurrence parent, and every occurrence of a series that still
  has an occurrence ended within 60 days (or with no reliable end), is kept.
* Protections are computed as Python sets of ids (never SQL `NOT (a OR b)`,
  where one NULL would silently drop every row).

Deletion never relies on ON DELETE CASCADE: every table that points at
events is handled by name, in one transaction per batch, and the counts are
checked before the commit.

Provenance pruning keeps, for each event and each lineage (one website's
imports, or its rechecks), the first row, every row whose content differs
from the row before it, and the latest row. Only exact repeats go.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.timezones import local_date
from app.models.ai_label_reuse import AiLabelReuse, AiReuseCheck
from app.models.audit_log import AuditLog
from app.models.city import City
from app.models.event import Event
from app.models.event_provenance import EventProvenance
from app.models.scheduler import SchedulerLeader
from app.models.suggestion import Suggestion
from app.models.user_engagement import AlertDelivery, SavedEvent
from app.repositories.event_provenance import is_recheck_row, provenance_signature

RETENTION_DAYS = 60
ELIGIBLE_DAYS = 30
# Days since the source last listed an event within which it is kept even if
# its stored dates say it ended (wrong end date, or it would be re-imported).
RECENTLY_LISTED_DAYS = 60
OPEN_SUGGESTION_STATUSES = ("new", "needs_info", "planned")
SCHEDULER_IDLE_MINUTES = 5

UPCOMING = "upcoming_or_running"
RECENT = "ended_under_30_days"
ELIGIBLE = "ended_30_to_60_days"
EXPIRED = "ended_over_60_days"
NO_RELIABLE_END = "no_reliable_end"

PROTECTIONS = (
    "saved",
    "admin_override_or_correction",
    "review_pending",
    "duplicate_relationship",
    "preferred_copy_of_another_event",
    "open_suggestion_or_bug_report",
    "audit_log_entry",
    "ai_label_reuse",
    "recurrence_parent",
    "series_still_active",
    "source_listed_recently",
)


@dataclass(frozen=True)
class EventDates:
    id: int
    start_date: date | None
    end_date: date | None
    start_time: object | None
    all_day: bool
    timezone: str | None
    city_timezone: str | None


def effective_end(start_date: date | None, end_date: date | None, start_time) -> date | None:
    """The day the event actually ends, or None when that is not reliable."""
    if end_date is not None:
        if start_date is not None and end_date < start_date:
            return None
        return end_date
    if start_date is not None and start_time is not None:
        return start_date
    return None


def retention_class(row: EventDates, now: datetime) -> str:
    end = effective_end(row.start_date, row.end_date, row.start_time)
    if end is None:
        return NO_RELIABLE_END
    today = local_date(row.timezone or row.city_timezone, now)
    days_ended = (today - end).days
    if days_ended <= 0:
        return UPCOMING
    if days_ended < ELIGIBLE_DAYS:
        return RECENT
    if days_ended <= RETENTION_DAYS:
        return ELIGIBLE
    return EXPIRED


def _event_dates(db: Session) -> Iterator[tuple[EventDates, str | None, bool]]:
    stmt = (
        select(
            Event.id,
            Event.start_date,
            Event.end_date,
            Event.start_time,
            Event.all_day,
            Event.timezone,
            City.timezone,
            Event.recurrence_parent_id,
            Event.is_recurrence_parent,
        )
        .outerjoin(City, City.id == Event.city_id)
        .order_by(Event.id)
        .execution_options(yield_per=2000)
    )
    for r in db.execute(stmt):
        yield (
            EventDates(r[0], r[1], r[2], r[3], bool(r[4]), r[5], r[6]),
            r[7],
            bool(r[8]),
        )


def _ids(db: Session, stmt) -> set[int]:
    return {int(v) for (v,) in db.execute(stmt) if v is not None}


def _suggested_event_ids(db: Session) -> set[int]:
    """Events named in the page address of an open suggestion or bug report
    (/events/<id>, with or without a query or a trailing path)."""
    ids: set[int] = set()
    rows = db.execute(
        select(Suggestion.page_url).where(
            Suggestion.status.in_(OPEN_SUGGESTION_STATUSES), Suggestion.page_url.is_not(None)
        )
    )
    for (url,) in rows:
        path = str(url).split("?", 1)[0].split("#", 1)[0]
        parts = [p for p in path.split("/") if p]
        for i, part in enumerate(parts[:-1]):
            if part == "events" and parts[i + 1].isdigit():
                ids.add(int(parts[i + 1]))
    return ids


def protected_ids(db: Session, candidates: set[int], *, active_series: set[str],
                  candidate_series: dict[int, str], now: datetime) -> dict[str, set[int]]:
    """For each protection, the candidate ids it keeps."""
    listed_since = now - timedelta(days=RECENTLY_LISTED_DAYS)
    sets: dict[str, set[int]] = {
        "saved": _ids(db, select(SavedEvent.event_id)),
        "admin_override_or_correction": _ids(
            db,
            select(Event.id).where(
                (Event.category_override_id.is_not(None))
                | (Event.corrected_venue.is_not(None))
                | (Event.corrected_address.is_not(None))
                | (Event.corrected_latitude.is_not(None))
                | (Event.corrected_longitude.is_not(None))
                | (Event.location_corrected_at.is_not(None))
                | (Event.visibility_set_by_admin_at.is_not(None))
                | (Event.origin != "extracted")
                | (Event.origin.is_(None))
            ),
        ),
        "review_pending": _ids(
            db, select(Event.id).where(Event.review_status == "needs_review")
        ),
        "duplicate_relationship": _ids(
            db,
            select(Event.id).where(
                Event.duplicate_status.in_(("possible_duplicate", "confirmed_duplicate"))
                | Event.duplicate_preferred_event_id.is_not(None)
            ),
        ),
        "preferred_copy_of_another_event": _ids(
            db, select(Event.duplicate_preferred_event_id)
        ),
        "open_suggestion_or_bug_report": _suggested_event_ids(db),
        "audit_log_entry": _ids(
            db, select(AuditLog.entity_id).where(AuditLog.entity_type == "event")
        ),
        "ai_label_reuse": _ids(db, select(AiLabelReuse.event_id))
        | _ids(db, select(AiReuseCheck.event_id)),
        "recurrence_parent": _ids(db, select(Event.id).where(Event.is_recurrence_parent)),
        "series_still_active": {
            i for i, series in candidate_series.items() if series in active_series
        },
        "source_listed_recently": _ids(
            db, select(Event.id).where(Event.scraped_at >= listed_since)
        ),
    }
    return {name: ids & candidates for name, ids in sets.items()}


@dataclass
class EventPlan:
    now: datetime
    classes: dict[str, int] = field(default_factory=dict)
    expired: int = 0
    protected: dict[str, int] = field(default_factory=dict)
    deletable_ids: list[int] = field(default_factory=list)


def plan_event_retention(db: Session, *, now: datetime | None = None) -> EventPlan:
    now = now or datetime.now(UTC)
    plan = EventPlan(now=now)
    expired: set[int] = set()
    candidate_series: dict[int, str] = {}
    active_series: set[str] = set()
    for row, series, _is_parent in _event_dates(db):
        cls = retention_class(row, now)
        plan.classes[cls] = plan.classes.get(cls, 0) + 1
        if cls == EXPIRED:
            expired.add(row.id)
            if series:
                candidate_series[row.id] = series
        elif series:
            active_series.add(series)
    plan.expired = len(expired)
    reasons = protected_ids(
        db, expired, active_series=active_series, candidate_series=candidate_series, now=now
    )
    plan.protected = {name: len(ids) for name, ids in reasons.items()}
    kept = set().union(*reasons.values()) if reasons else set()
    plan.deletable_ids = sorted(expired - kept)
    return plan


def _canonical(row) -> tuple:
    return provenance_signature(
        website_id=row.website_id,
        source_page=row.source_page,
        extraction_pattern=row.extraction_pattern,
        pattern_version=row.pattern_version,
        raw_record_hash=row.raw_record_hash,
        field_source_paths=row.field_source_paths,
        transformation_history=row.transformation_history,
    )


def repeated_provenance_ids(
    db: Session, *, exclude_event_ids: Iterable[int] = ()
) -> Iterator[int]:
    """Ids of provenance rows that only repeat the row before them in the same
    event and lineage, and are not that lineage's latest row. Streams in
    (event, id) order, so memory stays at one event's rows."""
    excluded = set(exclude_event_ids)
    stmt = (
        select(
            EventProvenance.id,
            EventProvenance.event_id,
            EventProvenance.website_id,
            EventProvenance.source_page,
            EventProvenance.extraction_pattern,
            EventProvenance.pattern_version,
            EventProvenance.raw_record_hash,
            EventProvenance.field_source_paths,
            EventProvenance.transformation_history,
        )
        .order_by(EventProvenance.event_id, EventProvenance.id)
        .execution_options(yield_per=5000)
    )
    current_event: int | None = None
    lineages: dict[tuple, list] = {}

    def flush() -> Iterator[int]:
        for rows in lineages.values():
            previous = None
            for index, (row_id, signature) in enumerate(rows):
                last = index == len(rows) - 1
                if previous is not None and signature == previous and not last:
                    yield row_id
                previous = signature

    for row in db.execute(stmt):
        if row.event_id != current_event:
            if current_event is not None and current_event not in excluded:
                yield from flush()
            current_event, lineages = row.event_id, {}
        lineage = (row.website_id, is_recheck_row(row.transformation_history))
        lineages.setdefault(lineage, []).append((row.id, _canonical(row)))
    if current_event is not None and current_event not in excluded:
        yield from flush()


# --- plan files ---------------------------------------------------------------


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_plan(db: Session, out_dir: Path, *, now: datetime | None = None,
               include_provenance: bool = True) -> dict:
    """Write a reviewable plan: events.txt (event ids, A), provenance.txt
    (repeated provenance row ids of the events that stay, B) and
    summary.json (counts and the sha256 of each list). Reads only."""
    out_dir.mkdir(parents=True, exist_ok=True)
    plan = plan_event_retention(db, now=now)
    events_path = out_dir / "events.txt"
    events_path.write_text("".join(f"{i}\n" for i in plan.deletable_ids))
    deletable = set(plan.deletable_ids)
    history_of_deletable = 0
    for chunk in _chunks(plan.deletable_ids, 900):
        history_of_deletable += db.scalar(
            select(func.count()).select_from(EventProvenance).where(
                EventProvenance.event_id.in_(chunk)
            )
        ) or 0
    summary: dict = {
        "generated_at": plan.now.isoformat(),
        "policy": {"retention_days": RETENTION_DAYS, "eligible_days": ELIGIBLE_DAYS},
        "events_by_class": plan.classes,
        "ended_over_60_days": plan.expired,
        "kept_by_protection": plan.protected,
        "events": {
            "file": "events.txt",
            "count": len(plan.deletable_ids),
            "their_provenance_rows": history_of_deletable,
            "sha256": _sha256_file(events_path),
        },
    }
    if include_provenance:
        prov_path = out_dir / "provenance.txt"
        count = 0
        with prov_path.open("w") as fh:
            for row_id in repeated_provenance_ids(db, exclude_event_ids=deletable):
                fh.write(f"{row_id}\n")
                count += 1
        summary["provenance"] = {
            "file": "provenance.txt",
            "count": count,
            "sha256": _sha256_file(prov_path),
        }
    summary_path = out_dir / "summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    summary["plan_sha256"] = _sha256_file(summary_path)
    return summary


def _chunks(items: list[int], size: int) -> Iterator[list[int]]:
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _read_ids(path: Path) -> list[int]:
    return [int(line) for line in path.read_text().split() if line.strip()]


class PlanError(RuntimeError):
    """Refused or stopped. `report` holds what was already committed (earlier
    batches stay deleted) when a run stops part way."""

    def __init__(self, message: str, report: ExecutionReport | None = None) -> None:
        super().__init__(message)
        self.report = report


def load_approved_plan(out_dir: Path, confirm_sha256: str) -> dict:
    """The plan in out_dir, only if summary.json hashes to the approved value
    and every list still hashes to what the summary records."""
    summary_path = out_dir / "summary.json"
    if _sha256_file(summary_path) != confirm_sha256:
        raise PlanError("summary.json does not match the approved plan hash")
    summary = json.loads(summary_path.read_text())
    for part in ("events", "provenance"):
        if part in summary:
            path = out_dir / summary[part]["file"]
            if _sha256_file(path) != summary[part]["sha256"]:
                raise PlanError(f"{path.name} changed since the plan was approved")
    return summary


def scheduler_is_idle(db: Session, *, now: datetime | None = None) -> bool:
    now = now or datetime.now(UTC)
    beat = db.scalar(select(func.max(SchedulerLeader.heartbeat_at)))
    if beat is None:
        return True
    if beat.tzinfo is None:
        beat = beat.replace(tzinfo=UTC)
    return now - beat > timedelta(minutes=SCHEDULER_IDLE_MINUTES)


@dataclass
class ExecutionReport:
    events_deleted: int = 0
    event_provenance_deleted: int = 0
    alert_deliveries_detached: int = 0
    events_skipped_now_protected: int = 0
    provenance_deleted: int = 0
    provenance_skipped: int = 0
    batches: int = 0


def _still_deletable(db: Session, ids: list[int], now: datetime) -> set[int]:
    """Re-check a batch against the whole policy at execution time."""
    plan_ids = set(ids)
    rows = db.execute(
        select(
            Event.id, Event.start_date, Event.end_date, Event.start_time, Event.all_day,
            Event.timezone, City.timezone, Event.recurrence_parent_id,
        )
        .outerjoin(City, City.id == Event.city_id)
        .where(Event.id.in_(ids))
    ).all()
    expired = {
        r[0] for r in rows
        if retention_class(EventDates(r[0], r[1], r[2], r[3], bool(r[4]), r[5], r[6]), now)
        == EXPIRED
    }
    series = {r[0]: r[7] for r in rows if r[7] and r[0] in expired}
    active: set[str] = set()
    if series:
        for (sid, start, end, st, ad, tz, ctz, rp) in db.execute(
            select(
                Event.id, Event.start_date, Event.end_date, Event.start_time, Event.all_day,
                Event.timezone, City.timezone, Event.recurrence_parent_id,
            )
            .outerjoin(City, City.id == Event.city_id)
            .where(Event.recurrence_parent_id.in_(set(series.values())))
        ):
            if retention_class(EventDates(sid, start, end, st, bool(ad), tz, ctz), now) != EXPIRED:
                active.add(rp)
    reasons = protected_ids(
        db, expired, active_series=active, candidate_series=series, now=now
    )
    kept = set().union(*reasons.values()) if reasons else set()
    return (expired - kept) & plan_ids


# Below this much free space on the database's filesystem, a batch may only
# start when the last checkpoint copied every WAL frame back (so the next
# transaction reuses the WAL file instead of growing it).
MIN_FREE_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class CheckpointResult:
    busy: int
    log_frames: int
    checkpointed_frames: int

    @property
    def complete(self) -> bool:
        # -1/-1 means the database is not in WAL mode: nothing to reuse or grow.
        return self.busy == 0 and self.log_frames == self.checkpointed_frames


def checkpoint(db: Session) -> CheckpointResult | None:
    """PRAGMA wal_checkpoint(PASSIVE) and its actual result (SQLite only)."""
    if db.get_bind().dialect.name != "sqlite":
        return None
    busy, log, done = db.execute(text("PRAGMA wal_checkpoint(PASSIVE)")).one()
    return CheckpointResult(int(busy), int(log), int(done))


def database_path(db: Session) -> str | None:
    if db.get_bind().dialect.name != "sqlite":
        return None
    for _seq, name, path in db.execute(text("PRAGMA database_list")).all():
        if name == "main" and path:
            return path
    return None


def free_bytes(db: Session) -> int | None:
    path = database_path(db)
    if path is None:
        return None
    return shutil.disk_usage(os.path.dirname(path) or ".").free


def require_room_to_write(db: Session, result: CheckpointResult | None,
                          *, min_free: int = MIN_FREE_BYTES,
                          free: int | None = None) -> None:
    """Fail closed when the disk is nearly full and the WAL cannot be reused."""
    if result is None:
        return
    free = free_bytes(db) if free is None else free
    if free is not None and free < min_free and not result.complete:
        raise PlanError(
            f"only {free} bytes free and the checkpoint did not finish "
            f"(busy={result.busy}, log={result.log_frames}, "
            f"checkpointed={result.checkpointed_frames}); the next batch could not be written"
        )


class ProcessCheckError(PlanError):
    """The running processes could not be inspected, so imports cannot be
    shown to be stopped."""


def scheduler_process_ids(proc_root: str = "/proc") -> list[int]:
    """Process ids of running `python -m app.scheduler` processes in this
    container (Linux /proc). The cleanup runs in the same container.

    Fails closed: an unreadable /proc, or a process whose command line cannot
    be read for any reason but having just exited, raises ProcessCheckError.
    """
    try:
        entries = os.listdir(proc_root)
    except OSError as exc:
        raise ProcessCheckError(f"cannot list processes in {proc_root}: {exc}") from exc
    if not any(entry.isdigit() for entry in entries):
        raise ProcessCheckError(f"no processes visible in {proc_root}")
    found: list[int] = []
    for entry in entries:
        if not entry.isdigit() or int(entry) == os.getpid():
            continue
        try:
            with open(os.path.join(proc_root, entry, "cmdline"), "rb") as fh:
                argv = fh.read().split(b"\0")
        except (FileNotFoundError, ProcessLookupError):
            continue  # exited between the listing and the read
        except OSError as exc:
            raise ProcessCheckError(f"cannot read process {entry}: {exc}") from exc
        if b"app.scheduler" in argv and b"-m" in argv:
            found.append(int(entry))
    return sorted(found)


def quiescence_problems(db: Session, *, pause_file: str, proc_root: str = "/proc",
                        now: datetime | None = None) -> list[str]:
    """Why imports are not known to be stopped (empty when they are): the pause
    switch must be on, so start.sh cannot start the scheduler again; no
    scheduler process may be running (a draining one still writes); and no
    scheduler heartbeat in the last few minutes."""
    problems: list[str] = []
    if not pause_file or not os.path.exists(pause_file):
        problems.append(f"the pause file {pause_file or '(unset)'} does not exist")
    try:
        pids = scheduler_process_ids(proc_root)
    except ProcessCheckError as exc:
        problems.append(str(exc))
    else:
        if pids:
            problems.append(f"scheduler process still running: {pids}")
    db.expire_all()
    if not scheduler_is_idle(db, now=now):
        problems.append(
            f"a scheduler heartbeat arrived in the last {SCHEDULER_IDLE_MINUTES} minutes"
        )
    return problems


def lock_for_writing(db: Session) -> None:
    """Take the database's write lock now, for the rest of this transaction.

    On SQLite an UPDATE that matches nothing still opens a write transaction,
    so from here until commit or rollback no other connection (a scheduler
    that started anyway, the web app, a shell) can write. The quiescence
    check and the policy re-check then run under that lock, so nothing can
    change between the check and the batch's deletes."""
    if db.get_bind().dialect.name == "sqlite":
        db.execute(text("UPDATE scheduler_leader SET id = id WHERE 0"))


class MaintenanceLock:
    """An exclusive marker file for the whole run. While it exists start.sh
    and the scheduler treat imports as paused, even if someone removes the
    pause file; a second cleanup refuses to start. Removed on exit; /tmp is
    cleared by a container restart if the run is killed."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._held = False

    def __enter__(self) -> MaintenanceLock:
        if not self.path:
            raise PlanError("no maintenance lock file is configured")
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError as exc:
            raise PlanError(
                f"{self.path} exists: another cleanup is running, or one was killed "
                "(remove the file only after checking no cleanup process is running)"
            ) from exc
        with os.fdopen(fd, "w") as fh:
            fh.write(f"{os.getpid()}\n")
        self._held = True
        return self

    def __exit__(self, *exc_info) -> None:
        if self._held:
            with contextlib.suppress(FileNotFoundError):
                os.remove(self.path)
            self._held = False


def quiescence_guard(db: Session, *, pause_file: str,
                     proc_root: str = "/proc") -> Callable[[], None]:
    """Checked before every batch: stops the run (nothing of that batch
    written) the moment imports could be running again."""

    def guard() -> None:
        problems = quiescence_problems(db, pause_file=pause_file, proc_root=proc_root)
        if problems:
            raise PlanError("imports are no longer paused: " + "; ".join(problems))

    return guard


def wal_bytes(db: Session) -> int | None:
    path = database_path(db)
    if path is None:
        return None
    try:
        return os.path.getsize(path + "-wal")
    except FileNotFoundError:
        return 0


def page_size(db: Session) -> int:
    if db.get_bind().dialect.name != "sqlite":
        return 4096  # only used to size SQLite WAL budgets
    return int(db.execute(text("PRAGMA page_size")).scalar() or 4096)


@dataclass
class _Budget:
    """How many ids the next batch may hold.

    With room on the disk (MIN_FREE_BYTES or more) every batch has the
    requested size. Below that, a batch must fit in half of the WAL file that
    already exists, measured: the first low-space batch holds one id, each
    committed batch's WAL frames (read from the checkpoint result just after
    its commit) give the bytes one id costs, and the next batch is sized so
    its expected frames take at most half of the current WAL file. A batch
    that still runs out of space is rolled back whole by SQLite; the run
    stops and reports what was committed before it."""

    requested: int
    bytes_per_id: float | None = None

    def next_size(self, db: Session) -> int:
        free = free_bytes(db)
        if free is None or free >= MIN_FREE_BYTES:
            return self.requested
        if self.bytes_per_id is None:
            return 1
        room = (wal_bytes(db) or 0) // 2
        fits = int(room // max(self.bytes_per_id, 1.0))
        if fits < 1:
            raise PlanError(
                f"only {free} bytes free and one more id needs about "
                f"{int(self.bytes_per_id)} WAL bytes, more than half the "
                f"{wal_bytes(db)}-byte WAL; stopping before the disk fills"
            )
        return min(self.requested, fits)

    def observe(self, db: Session, ids_in_batch: int,
                result: CheckpointResult | None) -> None:
        if result is None or result.log_frames <= 0 or ids_in_batch <= 0:
            return
        cost = result.log_frames * (page_size(db) + 24) / ids_in_batch
        self.bytes_per_id = max(cost, self.bytes_per_id or 0.0)


def _run_batches(db: Session, ids: list[int], *, batch_size: int,
                 guard: Callable[[], None] | None, report: ExecutionReport,
                 delete_batch: Callable[[list[int]], Callable[[], None] | None],
                 ) -> ExecutionReport:
    """Shared batch loop. Each batch: take the write lock, run the guard under
    it, let `delete_batch` re-check and delete, commit, checkpoint and check
    the result. `delete_batch` returns None when nothing in the batch may go,
    else a function that adds its counts to the report, called only once the
    commit succeeded. Any error rolls the batch back and raises PlanError
    carrying the report of what was committed."""
    budget = _Budget(max(batch_size, 1))
    position = 0
    while position < len(ids):
        try:
            size = budget.next_size(db)
            chunk = ids[position:position + size]
            lock_for_writing(db)
            if guard is not None:
                guard()
            count = delete_batch(chunk)
        except (PlanError, OperationalError) as exc:
            db.rollback()
            raise PlanError(_stop_message(exc), report) from exc
        position += len(chunk)
        report.batches += 1
        if count is None:
            db.rollback()  # releases the write lock
            continue
        try:
            db.commit()
        except OperationalError as exc:
            db.rollback()
            raise PlanError(_stop_message(exc), report) from exc
        count()
        try:
            result = checkpoint(db)
            budget.observe(db, len(chunk), result)
            require_room_to_write(db, result)
        except (PlanError, OperationalError) as exc:
            raise PlanError(
                f"batch committed, then stopped: {_stop_message(exc)}", report
            ) from exc
    return report


def _stop_message(exc: Exception) -> str:
    if isinstance(exc, OperationalError):
        return f"database error, batch rolled back: {exc.orig}"
    return str(exc)


def execute_events(db: Session, ids: list[int], *, batch_size: int = 200,
                   now: datetime | None = None,
                   guard: Callable[[], None] | None = None) -> ExecutionReport:
    """Delete the approved events, batch by batch. Each batch: re-check the
    policy, refuse if any must-keep row points at them, detach alert
    deliveries, delete their provenance rows, delete the events, check the
    counts, commit, checkpoint. `guard` runs under the write lock before each
    batch writes anything; when it raises, the run stops there."""
    now = now or datetime.now(UTC)
    report = ExecutionReport()

    def delete_batch(chunk: list[int]) -> Callable[[], None] | None:
        ok = sorted(_still_deletable(db, chunk, now))
        report.events_skipped_now_protected += len(chunk) - len(ok)
        if not ok:
            return None
        for model, column in (
            (SavedEvent, SavedEvent.event_id),
            (AiLabelReuse, AiLabelReuse.event_id),
            (AiReuseCheck, AiReuseCheck.event_id),
            (Event, Event.duplicate_preferred_event_id),
        ):
            hits = db.scalar(select(func.count()).select_from(model).where(column.in_(ok)))
            if hits:
                raise PlanError(f"{hits} {model.__tablename__} rows point at batch events")
        detached = db.execute(
            AlertDelivery.__table__.update()
            .where(AlertDelivery.event_id.in_(ok))
            .values(event_id=None)
        ).rowcount
        expected_prov = db.scalar(
            select(func.count()).select_from(EventProvenance)
            .where(EventProvenance.event_id.in_(ok))
        )
        prov = db.execute(
            EventProvenance.__table__.delete().where(EventProvenance.event_id.in_(ok))
        ).rowcount
        deleted = db.execute(Event.__table__.delete().where(Event.id.in_(ok))).rowcount
        if prov != expected_prov or deleted != len(ok):
            raise PlanError(
                f"count mismatch: provenance {prov}/{expected_prov}, events {deleted}/{len(ok)}"
            )

        def count() -> None:
            report.alert_deliveries_detached += detached
            report.event_provenance_deleted += prov
            report.events_deleted += deleted

        return count

    return _run_batches(db, ids, batch_size=batch_size, guard=guard, report=report,
                        delete_batch=delete_batch)


def execute_provenance(db: Session, ids: list[int], *, batch_size: int = 2000,
                       guard: Callable[[], None] | None = None) -> ExecutionReport:
    """Delete the approved repeated provenance rows. Each row is re-checked:
    an earlier row of the same event with the same content must still exist,
    and a newer row of the same event must exist, so the first, every change
    and the latest row are never touched."""
    report = ExecutionReport()

    def delete_batch(chunk: list[int]) -> Callable[[], None] | None:
        rows = db.execute(
            select(EventProvenance).where(EventProvenance.id.in_(chunk))
        ).scalars().all()
        by_event: dict[int, list[EventProvenance]] = {}
        for row in rows:
            by_event.setdefault(row.event_id, []).append(row)
        safe: list[int] = []
        for event_id, targets in by_event.items():
            context = db.execute(
                select(EventProvenance).where(
                    EventProvenance.event_id == event_id,
                )
                .order_by(EventProvenance.id)
            ).scalars().all()
            target_ids = {r.id for r in targets}
            for lineage_rows in _by_lineage(context).values():
                previous_kept = None
                for index, row in enumerate(lineage_rows):
                    last = index == len(lineage_rows) - 1
                    sig = _canonical(row)
                    if row.id in target_ids and not last and previous_kept == sig:
                        safe.append(row.id)
                    else:
                        previous_kept = sig
        report.provenance_skipped += len(chunk) - len(safe)
        if not safe:
            return None
        deleted = db.execute(
            EventProvenance.__table__.delete().where(EventProvenance.id.in_(safe))
        ).rowcount
        if deleted != len(safe):
            raise PlanError(f"count mismatch: provenance {deleted}/{len(safe)}")

        def count() -> None:
            report.provenance_deleted += deleted

        return count

    return _run_batches(db, ids, batch_size=batch_size, guard=guard, report=report,
                        delete_batch=delete_batch)


def _by_lineage(rows: list[EventProvenance]) -> dict[tuple, list[EventProvenance]]:
    out: dict[tuple, list[EventProvenance]] = {}
    for row in rows:
        out.setdefault((row.website_id, is_recheck_row(row.transformation_history)), []).append(
            row
        )
    return out


def read_plan_ids(out_dir: Path, summary: dict, part: str) -> list[int]:
    return _read_ids(out_dir / summary[part]["file"])
