"""Category reuse for AI labeling: give a waiting event the category that
genuine main-model labels already agree on for the very same words, in the
same town and from the same source, instead of asking the model again.

Off unless AI_LABEL_REUSE_MODE is "shadow" (decide and record only; every
event still goes to the model and no event changes) or "on".

The policy (approved 2026-12-03):

* Key: identical category-relevant content (the model's own payload without
  the event id, see ai_categorizer.content_digest) + same town + same source.
  Towns and sources are never mixed; an event without either is never reused.
* History: reuse needs at least MIN_HISTORY_SUPPORT eligible labels, all with
  the same category. Any disagreement means the model is asked (no majority).
* Queue: copies of a text waiting together are sent to the model once; when
  its fresh answer is "keep" and the event is still visible, the copies get
  its category, provided every other eligible label in the group agrees.
* Category only. A reused label never changes is_active or any other
  visibility field, so the model's keep/hide answer is never copied.
* G1: no reuse from a group with a hidden supporting event, a needs-review
  event or an administrator override. G2: a fresh answer is copied only when
  it said "keep" and the event is still visible. G3: reused labels are never
  sources; only labels the model itself gave count.
* Reused labels are re-checked daily against their whole group and sent back
  to the model (marked stale) when the group no longer supports them.

Concurrency: every decision is made and written inside one write-locked
transaction per group. On SQLite that is BEGIN IMMEDIATE (taken before any
row is read, see lock_for_write); on PostgreSQL the group's rows are read
with SELECT ... FOR UPDATE. Every check is repeated inside that transaction,
so an administrator's override or a re-scrape cannot slip in between the
final checks and the write. A failed group rolls back alone and never touches
the model's own labels, which are committed before reuse runs.
"""

from __future__ import annotations

import hashlib
import logging
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models.ai_label_reuse import AiLabelReuse, AiReuseCheck
from app.models.event import Event
from app.models.event_category import EventCategory
from app.services.ai_categorizer import PROMPT_VERSION
from app.services.ai_label_state import (
    LABELED,
    NEEDS_REVIEW,
    STALE,
    ai_input_hash,
    content_digest_for,
)
from app.services.event_freshness import mark_if_changed, visitor_snapshot

logger = logging.getLogger(__name__)

OFF = "off"
SHADOW = "shadow"
ON = "on"
MODES = (OFF, SHADOW, ON)

HISTORY = "history"
QUEUE = "queue"
ORIGINS = {HISTORY: "reused_history", QUEUE: "reused_queue"}
APPLIED = "applied"

# Hard-coded on purpose: weakening it is a code change and a review, never a
# setting.
MIN_HISTORY_SUPPORT = 3
# Waiting events the historical sweep looks at per scheduler tick.
SWEEP_SIZE = 100
# With reuse on, the model's batch is picked from this many times the batch
# size, keeping one event per identical-words group.
SELECT_FACTOR = 4
# Source ids kept on an audit row, for display only.
SOURCE_SAMPLE = 50
# A group with more rows than this is never reused (fail safe).
GROUP_ROW_LIMIT = 2000
REVALIDATE_AFTER = timedelta(hours=24)
REVALIDATE_PER_TICK = 200


def reuse_mode() -> str:
    """The configured mode; anything unrecognised counts as off."""
    mode = (get_settings().ai_label_reuse_mode or OFF).strip().lower()
    return mode if mode in MODES else OFF


@dataclass(frozen=True)
class GroupKey:
    city_id: int
    website_id: int
    digest: str


def key_for(event: Event) -> GroupKey | None:
    """The event's reuse key from its current words, or None when it has no
    town or no source (such events are never reused)."""
    if event.city_id is None or event.website_id is None:
        return None
    return GroupKey(event.city_id, event.website_id, content_digest_for(event))


# --- Write lock -------------------------------------------------------------------


def _is_sqlite(db: Session) -> bool:
    return db.get_bind().dialect.name == "sqlite"


def lock_for_write(db: Session) -> None:
    """Start the group's transaction holding the database's write lock before
    anything is read.

    SQLite: the driver only starts a transaction (a DEFERRED one) at the first
    write, so the reads that make the decision would otherwise run without
    any lock, and another connection could change a row between those reads
    and the write. BEGIN IMMEDIATE takes the write lock up front: from here
    until commit or rollback no other connection can write, so nothing the
    checks read can change before the write. Raises if a transaction is
    already open on the connection, because then the lock would not cover
    what was read before.

    PostgreSQL: nothing to do here; the group's rows are read with
    SELECT ... FOR UPDATE (see _group_rows and _targets)."""
    if not _is_sqlite(db):
        return
    connection = db.connection()
    if connection.connection.dbapi_connection.in_transaction:
        raise RuntimeError("lock_for_write needs a fresh transaction")
    connection.exec_driver_sql("BEGIN IMMEDIATE")


def _locked(query, db: Session):
    return query if _is_sqlite(db) else query.with_for_update()


def _lock_group_key(db: Session, key: GroupKey) -> None:
    """PostgreSQL: a transaction-scoped advisory lock on the group's key, so a
    decision about the group and the forgetting of its checks after a new
    label (forget_checks) never interleave, even when the newly labeled event
    was not yet among the group's stored rows. SQLite needs nothing more:
    BEGIN IMMEDIATE already serializes every writer."""
    if _is_sqlite(db):
        return
    raw = f"{key.city_id}:{key.website_id}:{key.digest}".encode()
    lock_id = int.from_bytes(hashlib.sha256(raw).digest()[:8], "big", signed=True)
    db.execute(select(func.pg_advisory_xact_lock(lock_id)))


# --- Eligibility ------------------------------------------------------------------


def _is_genuine_label(event: Event, main_model: str) -> bool:
    """A final, current label the main model itself gave (rules 1 to 3)."""
    return (
        event.category_source == "ai"
        and event.ai_prompt_version == PROMPT_VERSION
        and event.ai_label_status == LABELED
        and event.ai_model == main_model
        and event.ai_label_origin is None
        and event.category_id is not None
    )


def _words_unchanged(event: Event, key: GroupKey) -> bool:
    """The label was given for exactly these words (rule 5), recomputed now
    rather than trusted from storage."""
    return (
        event.ai_input_hash is not None
        and ai_input_hash(event) == event.ai_input_hash
        and content_digest_for(event) == key.digest
    )


@dataclass
class Decision:
    category_id: int | None = None
    sources: list[Event] = field(default_factory=list)
    reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.reason is None and self.category_id is not None

    @property
    def support(self) -> int:
        return len(self.sources)


def evaluate_group(
    rows: Iterable[Event],
    key: GroupKey,
    *,
    main_model: str,
    category_ids: set[int],
    exclude_ids: set[int],
    min_support: int,
    fresh_id: int | None = None,
) -> Decision:
    """Decide whether the group's labels support reusing one category.

    `rows` are the group's events (same town, source and stored digest).
    `exclude_ids` are the waiting events being decided about. With
    `fresh_id` (queue reuse) that just-labeled event must itself be an
    eligible source; otherwise at least `min_support` sources are needed.
    Reasons a group is not reused: an override, a needs-review event or a
    hidden source (G1), a source whose category is no longer offered,
    disagreement, or too few sources."""
    sources: list[Event] = []
    for event in rows:
        if event.id in exclude_ids:
            continue
        if event.city_id != key.city_id or event.website_id != key.website_id:
            continue
        if event.archived_at is not None or event.is_recurrence_parent:
            continue
        if event.ai_label_origin is not None:
            continue  # G3: reused labels are never sources
        if event.category_override_id is not None:
            return Decision(reason="administrator override in group")
        if event.ai_label_status == NEEDS_REVIEW:
            return Decision(reason="needs-review event in group")
        if not _is_genuine_label(event, main_model):
            continue
        if not _words_unchanged(event, key):
            continue
        if event.category_id not in category_ids:
            return Decision(reason="source category no longer offered")
        if not event.is_active:
            return Decision(reason="hidden source in group")  # G1
        sources.append(event)
    categories = {event.category_id for event in sources}
    if not sources:
        return Decision(reason="no eligible label")
    if len(categories) > 1:
        return Decision(reason="labels disagree")
    if fresh_id is not None:
        if fresh_id not in {event.id for event in sources}:
            return Decision(reason="fresh label not eligible")
    elif len(sources) < min_support:
        return Decision(reason="too few labels")
    return Decision(category_id=next(iter(categories)), sources=sources)


def _group_rows(db: Session, key: GroupKey) -> list[Event] | None:
    """Every stored event of the group (the whole group, never a sample),
    locked on PostgreSQL. None when the group is too large to judge."""
    query = (
        db.query(Event)
        .filter(
            Event.city_id == key.city_id,
            Event.website_id == key.website_id,
            Event.ai_content_digest == key.digest,
        )
        .order_by(Event.id)
        .limit(GROUP_ROW_LIMIT + 1)
        .populate_existing()
    )
    rows = _locked(query, db).all()
    return None if len(rows) > GROUP_ROW_LIMIT else rows


def _targets(db: Session, key: GroupKey, ids: Iterable[int]) -> list[Event]:
    """The waiting events among `ids` that still have exactly this key,
    re-read (and locked on PostgreSQL) inside the transaction."""
    from app.services.ai_categorization import pending_events

    ids = list(ids)
    if not ids:
        return []
    query = (
        pending_events(db)
        .order_by(None)
        .order_by(Event.id)
        .filter(Event.id.in_(ids))
        .populate_existing()
    )
    rows = _locked(query, db).all()
    return [event for event in rows if key_for(event) == key]


# --- Applying a decision ----------------------------------------------------------


def _open_shadow_exists(db: Session, event: Event, input_hash: str) -> bool:
    return (
        db.query(AiLabelReuse.id)
        .filter(
            AiLabelReuse.event_id == event.id,
            AiLabelReuse.mode == SHADOW,
            AiLabelReuse.input_hash == input_hash,
            AiLabelReuse.model_outcome_category_id.is_(None),
        )
        .first()
        is not None
    )


def _audit_row(
    event: Event, key: GroupKey, decision: Decision, *, mode: str, kind: str, input_hash: str
) -> AiLabelReuse:
    return AiLabelReuse(
        mode=mode,
        kind=kind,
        event_id=event.id,
        city_id=key.city_id,
        website_id=key.website_id,
        content_digest=key.digest,
        input_hash=input_hash,
        category_id=decision.category_id,
        support_count=decision.support,
        source_event_ids=[source.id for source in decision.sources[:SOURCE_SAMPLE]],
        prev_category_id=event.category_id,
        prev_category_source=event.category_source,
        prev_ai_prompt_version=event.ai_prompt_version,
        prev_ai_label_status=event.ai_label_status,
        prev_ai_model=event.ai_model,
    )


def _apply(
    db: Session,
    event: Event,
    key: GroupKey,
    decision: Decision,
    category: EventCategory,
    *,
    kind: str,
    main_model: str,
) -> None:
    """Write a reused category onto a waiting event. Category bookkeeping
    only: is_active, visibility_set_by_admin_at and the override are never
    touched."""
    input_hash = ai_input_hash(event)
    db.add(_audit_row(event, key, decision, mode=APPLIED, kind=kind, input_hash=input_hash))
    before = visitor_snapshot(event)
    event.category_id = category.id
    event.categorization_rule_id = None
    event.category_source = "ai"
    event.ai_prompt_version = PROMPT_VERSION
    event.ai_label_status = LABELED
    event.ai_model = main_model[:100]
    event.ai_label_origin = ORIGINS[kind]
    event.ai_input_hash = input_hash
    event.ai_content_digest = key.digest
    event.ai_attempts = 0
    event.ai_last_error = None
    mark_if_changed(event, before)


@dataclass
class GroupResult:
    reused: int = 0
    shadowed: int = 0
    reason: str | None = None


def _mark_checked(db: Session, event_id: int, now: datetime, key: GroupKey | None) -> None:
    """Remember that the sweep looked at the event, under which group key."""
    check = db.get(AiReuseCheck, event_id)
    if check is None:
        check = AiReuseCheck(event_id=event_id)
        db.add(check)
    check.checked_at = now
    check.city_id = key.city_id if key else None
    check.website_id = key.website_id if key else None
    check.content_digest = key.digest if key else None


def decide_and_apply(
    db: Session,
    key: GroupKey,
    target_ids: Iterable[int],
    *,
    kind: str,
    mode: str,
    main_model: str,
    categories: dict[int, EventCategory],
    fresh_id: int | None = None,
    mark_checked: bool = False,
) -> GroupResult:
    """One group, one transaction: lock, re-read everything, decide, write
    (reused labels in mode "on", audit rows only in "shadow"), commit. The
    caller must not have a transaction open (see lock_for_write)."""
    now = datetime.now(UTC)
    target_ids = list(target_ids)
    try:
        lock_for_write(db)
        _lock_group_key(db, key)
        rows = _group_rows(db, key)
        targets = _targets(db, key, target_ids)
        if rows is None:
            decision = Decision(reason="group too large")
        elif not targets:
            decision = Decision(reason="no waiting event left")
        else:
            decision = evaluate_group(
                rows,
                key,
                main_model=main_model,
                category_ids=set(categories),
                exclude_ids={event.id for event in targets},
                min_support=MIN_HISTORY_SUPPORT,
                fresh_id=fresh_id,
            )
        result = GroupResult(reason=decision.reason)
        if decision.ok:
            category = categories[decision.category_id]
            for event in targets:
                if mode == ON:
                    _apply(db, event, key, decision, category, kind=kind, main_model=main_model)
                    result.reused += 1
                else:
                    input_hash = ai_input_hash(event)
                    if not _open_shadow_exists(db, event, input_hash):
                        db.add(_audit_row(
                            event, key, decision, mode=SHADOW, kind=kind, input_hash=input_hash
                        ))
                        result.shadowed += 1
        if mark_checked:
            for event_id in target_ids:
                _mark_checked(db, event_id, now, key)
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise


# --- Step A: historical sweep -----------------------------------------------------


def _reverted_ids(db: Session, events: list[Event]) -> set[int]:
    """Events an administrator reverted a reuse on, for their current words:
    the sweep must not reuse them again."""
    if not events:
        return set()
    hashes = {event.id: ai_input_hash(event) for event in events}
    rows = (
        db.query(AiLabelReuse.event_id, AiLabelReuse.input_hash)
        .filter(
            AiLabelReuse.event_id.in_(list(hashes)),
            AiLabelReuse.reverted_at.isnot(None),
        )
        .all()
    )
    return {event_id for event_id, input_hash in rows if hashes.get(event_id) == input_hash}


def history_sweep(
    db: Session,
    *,
    mode: str,
    main_model: str,
    categories: dict[int, EventCategory],
    limit: int = SWEEP_SIZE,
) -> dict[str, int]:
    """Step A: look at up to `limit` waiting events not looked at since they
    last changed, and reuse a category for each identical-words group that
    has enough agreeing labels. Costs no model quota."""
    from app.services.ai_categorization import pending_events

    candidates = (
        pending_events(db)
        .outerjoin(AiReuseCheck, AiReuseCheck.event_id == Event.id)
        .filter(
            or_(AiReuseCheck.event_id.is_(None), Event.updated_at > AiReuseCheck.checked_at)
        )
        .limit(limit)
        .all()
    )
    reverted = _reverted_ids(db, candidates)
    groups: dict[GroupKey, list[int]] = defaultdict(list)
    unkeyed: list[int] = []
    for event in candidates:
        key = key_for(event)
        if key is None or event.id in reverted:
            unkeyed.append(event.id)
        else:
            groups[key].append(event.id)
    db.commit()  # end the read transaction before taking the write lock

    totals = {"looked_at": len(candidates), "reused": 0, "shadowed": 0, "failed": 0}
    if unkeyed:
        now = datetime.now(UTC)
        for event_id in unkeyed:
            _mark_checked(db, event_id, now, None)
        db.commit()
    for key, ids in groups.items():
        try:
            result = decide_and_apply(
                db, key, ids, kind=HISTORY, mode=mode, main_model=main_model,
                categories=categories, mark_checked=True,
            )
        except Exception as exc:  # noqa: BLE001 - one group never stops the rest
            totals["failed"] += 1
            logger.warning("category reuse failed for a group: %s", exc)
            continue
        totals["reused"] += result.reused
        totals["shadowed"] += result.shadowed
    return totals


def forget_checks(db: Session, events: Iterable[Event], *, only_if_marked: bool = False) -> int:
    """A genuine main-model label just landed on `events` (committed): every
    event in each one's group (same town, source and stored content digest)
    loses its "already looked at" mark, so the next historical sweep looks
    at the group again with the new label counted, whether it now agrees or
    conflicts. Marks are found by the group key stored on them (the waiting
    events themselves store no digest), through ix_ai_reuse_checks_key and
    bounded per group by GROUP_ROW_LIMIT; raw titles play no part.

    Runs in its own write-locked transaction per group (see lock_for_write
    and _lock_group_key), so a sweep deciding about the same group either
    finishes first and has its mark removed here, or starts after and already
    sees the label. With only_if_marked (used while reuse is off) nothing is
    locked or written when no event carries a mark at all. Returns how many
    marks were removed."""
    keys = {
        GroupKey(event.city_id, event.website_id, event.ai_content_digest)
        for event in events
        if event.city_id is not None
        and event.website_id is not None
        and event.ai_content_digest
    }
    # Reuse is off: when no event carries a mark there is nothing to forget,
    # and no write lock is taken.
    if (
        keys
        and only_if_marked
        and db.query(AiReuseCheck.event_id).limit(1).first() is None
    ):
        keys = set()
    db.commit()  # end any read transaction before taking the write lock
    removed = 0
    for key in keys:
        try:
            lock_for_write(db)
            _lock_group_key(db, key)
            marked = (
                select(AiReuseCheck.event_id)
                .where(
                    AiReuseCheck.city_id == key.city_id,
                    AiReuseCheck.website_id == key.website_id,
                    AiReuseCheck.content_digest == key.digest,
                )
                .limit(GROUP_ROW_LIMIT + 1)
                .scalar_subquery()
            )
            result = db.execute(
                delete(AiReuseCheck)
                .where(AiReuseCheck.event_id.in_(marked))
                .execution_options(synchronize_session=False)
            )
            db.commit()
            removed += result.rowcount or 0
        except Exception:
            db.rollback()
            raise
    return removed


# --- Step B: one event per group in the model's batch ------------------------------


def one_per_group(events: list[Event], size: int) -> list[Event]:
    """The first `size` events of `events`, keeping only the first event of
    each identical-words group. Events without a town or source always
    stand alone."""
    chosen: list[Event] = []
    seen: set[GroupKey] = set()
    for event in events:
        key = key_for(event)
        if key is not None:
            if key in seen:
                continue
            seen.add(key)
        chosen.append(event)
        if len(chosen) >= size:
            break
    return chosen


# --- Step C: copies of a fresh answer ----------------------------------------------


def _copies(db: Session, event: Event, key: GroupKey) -> list[int]:
    """Waiting events with the same town, source and words as `event`."""
    from app.services.ai_categorization import pending_events

    rows = (
        pending_events(db)
        .order_by(None)
        .filter(
            Event.city_id == key.city_id,
            Event.website_id == key.website_id,
            Event.title == event.title,
            Event.id != event.id,
        )
        .limit(GROUP_ROW_LIMIT)
        .all()
    )
    return [row.id for row in rows if key_for(row) == key]


def propagate_fresh(
    db: Session,
    fresh: list[tuple[int, bool]],
    *,
    mode: str,
    main_model: str,
    categories: dict[int, EventCategory],
) -> dict[str, int]:
    """Step C: after the model's batch is committed, give waiting copies of
    each just-labeled event its fresh category. `fresh` is (event id, keep)
    per event the model labeled. G2: only answers that said keep, on events
    still visible (checked again inside the group's transaction)."""
    totals = {"reused": 0, "shadowed": 0, "failed": 0}
    done: set[GroupKey] = set()
    for event_id, keep in fresh:
        if not keep:
            continue
        event = db.get(Event, event_id)
        if event is None or not event.is_active:
            continue
        key = key_for(event)
        if key is None or key in done:
            continue
        done.add(key)
        copies = _copies(db, event, key)
        db.commit()  # end the read transaction before taking the write lock
        if not copies:
            continue
        try:
            result = decide_and_apply(
                db, key, copies, kind=QUEUE, mode=mode, main_model=main_model,
                categories=categories, fresh_id=event_id,
            )
        except Exception as exc:  # noqa: BLE001
            totals["failed"] += 1
            logger.warning("category reuse failed for copies of event %s: %s", event_id, exc)
            continue
        totals["reused"] += result.reused
        totals["shadowed"] += result.shadowed
    return totals


def record_shadow_outcomes(db: Session, events: list[Event]) -> int:
    """Shadow mode: store the category the model just gave next to any open
    shadow decision for the same event and words, for the agreement report.
    Writes only ai_label_reuses. Commits."""
    now = datetime.now(UTC)
    updated = 0
    for event in events:
        if event.category_source != "ai" or event.ai_label_origin is not None:
            continue
        rows = (
            db.query(AiLabelReuse)
            .filter(
                AiLabelReuse.event_id == event.id,
                AiLabelReuse.mode == SHADOW,
                AiLabelReuse.model_outcome_category_id.is_(None),
                AiLabelReuse.input_hash == event.ai_input_hash,
            )
            .all()
        )
        for row in rows:
            row.model_outcome_category_id = event.category_id
            row.model_outcome_at = now
            updated += 1
    db.commit()
    return updated


# --- Daily revalidation -----------------------------------------------------------


def _as_aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def revalidate_one(
    db: Session, row_id: int, *, main_model: str, categories: dict[int, EventCategory]
) -> str:
    """Check one applied reuse against its WHOLE group again (queried by
    town, source and digest, never the stored id sample). Returns "valid",
    "stale" (the event was sent back to the model) or "closed" (the event no
    longer carries this reuse). One write-locked transaction."""
    now = datetime.now(UTC)
    try:
        lock_for_write(db)
        row = db.get(AiLabelReuse, row_id, populate_existing=True)
        if row is None or row.staled_at is not None or row.reverted_at is not None:
            db.commit()
            return "closed"
        query = db.query(Event).filter(Event.id == row.event_id).populate_existing()
        event = _locked(query, db).one_or_none()
        key = GroupKey(row.city_id, row.website_id, row.content_digest)
        if (
            event is None
            or event.ai_label_origin != ORIGINS.get(row.kind)
            or event.category_id != row.category_id
            or event.ai_label_status != LABELED
            or event.ai_prompt_version != PROMPT_VERSION
        ):
            # Replaced by a model answer, overridden, re-queued or reverted:
            # nothing of this reuse is left to protect.
            row.staled_at = now
            row.closed_reason = "no longer carries this reused label"
            db.commit()
            return "closed"
        rows = _group_rows(db, key)
        if rows is None:
            decision = Decision(reason="group too large")
        else:
            decision = evaluate_group(
                rows,
                key,
                main_model=main_model,
                category_ids=set(categories),
                exclude_ids={event.id},
                min_support=1,
            )
        reason = decision.reason
        if reason is None and decision.category_id != row.category_id:
            reason = "group now supports another category"
        if reason is None:
            created = _as_aware(row.created_at)
            original = [
                source for source in decision.sources
                if (_as_aware(source.ai_last_attempt_at) or created) <= created
            ]
            if len(original) < row.support_count:
                reason = "a supporting label is no longer eligible"
        if reason is None and row.kind == HISTORY and decision.support < MIN_HISTORY_SUPPORT:
            reason = "too few labels"
        if reason is None:
            row.validated_at = now
            db.commit()
            return "valid"
        # Back to the model for a real answer. Its category stays until then,
        # like any stale label; visibility is not touched.
        event.ai_label_status = STALE
        row.staled_at = now
        row.validated_at = now
        row.closed_reason = reason[:200]
        check = db.get(AiReuseCheck, event.id)
        if check is not None:
            db.delete(check)
        db.commit()
        return "stale"
    except Exception:
        db.rollback()
        raise


def revalidate(
    db: Session,
    *,
    main_model: str,
    categories: dict[int, EventCategory],
    now: datetime | None = None,
    limit: int = REVALIDATE_PER_TICK,
) -> dict[str, int]:
    """Re-check applied reuses not checked in the last REVALIDATE_AFTER, at
    most `limit` per call (oldest first), so every one is checked about once
    a day."""
    now = now or datetime.now(UTC)
    due = (
        db.query(AiLabelReuse.id)
        .filter(
            AiLabelReuse.mode == APPLIED,
            AiLabelReuse.staled_at.is_(None),
            AiLabelReuse.reverted_at.is_(None),
            or_(
                AiLabelReuse.validated_at.is_(None),
                AiLabelReuse.validated_at < now - REVALIDATE_AFTER,
            ),
        )
        .order_by(AiLabelReuse.validated_at.is_not(None), AiLabelReuse.validated_at,
                  AiLabelReuse.id)
        .limit(limit)
        .all()
    )
    db.commit()
    totals = {"valid": 0, "stale": 0, "closed": 0, "failed": 0}
    for (row_id,) in due:
        try:
            outcome = revalidate_one(db, row_id, main_model=main_model, categories=categories)
        except Exception as exc:  # noqa: BLE001
            totals["failed"] += 1
            logger.warning("category reuse revalidation failed for %s: %s", row_id, exc)
            continue
        totals[outcome] += 1
    return totals


# --- Revert -----------------------------------------------------------------------


def revert(
    db: Session,
    *,
    event_id: int | None = None,
    since: datetime | None = None,
    reason: str = "reverted by an administrator",
) -> int:
    """Restore the exact state an applied reuse replaced, for one event or
    for every reuse since a time. The event goes back to the normal queue;
    visibility is not touched. Returns how many were reverted. Commits."""
    query = db.query(AiLabelReuse.id).filter(
        AiLabelReuse.mode == APPLIED, AiLabelReuse.reverted_at.is_(None)
    )
    if event_id is not None:
        query = query.filter(AiLabelReuse.event_id == event_id)
    if since is not None:
        query = query.filter(AiLabelReuse.created_at >= since)
    ids = [row_id for (row_id,) in query.order_by(AiLabelReuse.id).all()]
    db.commit()
    reverted = 0
    for row_id in ids:
        now = datetime.now(UTC)
        try:
            lock_for_write(db)
            row = db.get(AiLabelReuse, row_id, populate_existing=True)
            event = db.get(Event, row.event_id, populate_existing=True) if row else None
            if row is None or row.reverted_at is not None:
                db.commit()
                continue
            if (
                event is not None
                and event.ai_label_origin == ORIGINS.get(row.kind)
                and event.category_id == row.category_id
            ):
                before = visitor_snapshot(event)
                event.category_id = row.prev_category_id
                event.category_source = row.prev_category_source or "uncategorized"
                event.ai_prompt_version = row.prev_ai_prompt_version
                event.ai_label_status = row.prev_ai_label_status
                event.ai_model = row.prev_ai_model
                event.ai_label_origin = None
                mark_if_changed(event, before)
                reverted += 1
            row.reverted_at = now
            row.closed_reason = reason[:200]
            db.commit()
        except Exception:
            db.rollback()
            raise
    return reverted


# --- Digest backfill --------------------------------------------------------------


def backfill_digests(db: Session, *, apply: bool, chunk: int = 500) -> int:
    """Fill ai_content_digest on existing AI-labeled events that have none,
    `chunk` rows at a time with a commit after each, so it stays small on the
    512 MB instance. Writes nothing else (updated_at is kept as it was).
    Without `apply` it only counts. Returns how many rows it (would) fill."""
    filled = 0
    last_id = 0
    while True:
        rows = (
            db.query(Event)
            .filter(
                Event.id > last_id,
                Event.category_source == "ai",
                Event.ai_input_hash.isnot(None),
                Event.ai_content_digest.is_(None),
            )
            .order_by(Event.id)
            .limit(chunk)
            .all()
        )
        if not rows:
            break
        last_id = rows[-1].id
        values = {row.id: content_digest_for(row) for row in rows}
        db.expunge_all()
        if apply:
            for event_id, digest in values.items():
                db.execute(
                    update(Event)
                    .where(Event.id == event_id, Event.ai_content_digest.is_(None))
                    .values(ai_content_digest=digest, updated_at=Event.updated_at)
                )
            db.commit()
        else:
            db.rollback()
        filled += len(values)
    return filled


# --- Monitoring -------------------------------------------------------------------


def reuse_status(db: Session, *, now: datetime | None = None) -> dict:
    """Mode and last-24-hour counts for /health/ready and the admin page."""
    mode = reuse_mode()
    status: dict = {"mode": mode}
    if mode == OFF:
        return status
    since = (now or datetime.now(UTC)) - timedelta(hours=24)
    recent = db.query(AiLabelReuse).filter(AiLabelReuse.created_at >= since)

    def count(*criteria) -> int:
        return recent.filter(*criteria).with_entities(func.count(AiLabelReuse.id)).scalar() or 0

    compared = db.query(func.count(AiLabelReuse.id)).filter(
        AiLabelReuse.mode == SHADOW,
        AiLabelReuse.model_outcome_at >= since,
    )
    status["last_24h"] = {
        "reused_history": count(AiLabelReuse.mode == APPLIED, AiLabelReuse.kind == HISTORY),
        "reused_queue": count(AiLabelReuse.mode == APPLIED, AiLabelReuse.kind == QUEUE),
        "shadow_decisions": count(AiLabelReuse.mode == SHADOW),
        "shadow_compared": compared.scalar() or 0,
        "shadow_agreed": compared.filter(
            AiLabelReuse.model_outcome_category_id == AiLabelReuse.category_id
        ).scalar() or 0,
        "staled": db.query(func.count(AiLabelReuse.id))
        .filter(AiLabelReuse.staled_at >= since, AiLabelReuse.reverted_at.is_(None))
        .scalar() or 0,
        "reverted": db.query(func.count(AiLabelReuse.id))
        .filter(AiLabelReuse.reverted_at >= since)
        .scalar() or 0,
    }
    return status
