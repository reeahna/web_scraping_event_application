"""Category reuse for AI labeling (app.services.ai_label_reuse): the key, the
eligibility rules, the three modes, stale protection, revalidation of the
whole group and the write lock. classify_batch is stubbed; no network.

Concurrency tests run on whichever database the suite runs on (SQLite here,
PostgreSQL in CI); each one is marked for the database it proves."""

from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, date, datetime, timedelta
from itertools import count

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import text

from app.config import get_settings
from app.database import SessionLocal, engine
from app.models.ai_label_batch import AiLabelBatch
from app.models.ai_label_reuse import AiLabelReuse, AiReuseCheck
from app.models.event import Event
from app.models.event_category import EventCategory
from app.services import ai_categorization, ai_label_reuse
from app.services.ai_categorizer import (
    PROMPT_VERSION,
    EventLabel,
    EventToClassify,
    GeminiQuotaExceeded,
    GroqCategorizer,
    _event_payload,
    content_digest,
)
from app.services.ai_label_state import (
    LABELED,
    NEEDS_REVIEW,
    STALE,
    record_label,
    requeue_if_inputs_changed,
)
from app.services.categorization import set_ai_category

MAIN = "openai/gpt-oss-120b"
SOON = date.today() + timedelta(days=3)
PAST = date.today() - timedelta(days=14)
DESCRIPTION = "Weekly bachata and merengue social with a beginner lesson at 7."
IS_SQLITE = engine.dialect.name == "sqlite"
_urls = count()


@pytest.fixture
def groq(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "groq_api_key", "gsk_test")
    monkeypatch.setattr(settings, "groq_model", MAIN)
    monkeypatch.setattr(settings, "groq_fallback_model", None)
    monkeypatch.setattr(settings, "gemini_scheduled_enabled", True)
    monkeypatch.setattr(settings, "gemini_hide_unwanted", True)


@pytest.fixture
def mode(monkeypatch):
    def _set(value: str) -> None:
        monkeypatch.setattr(get_settings(), "ai_label_reuse_mode", value)

    return _set


@pytest.fixture
def cats(db_session):
    return {c.slug: c for c in db_session.query(EventCategory).all()}


@pytest.fixture
def town(make_city, make_website):
    city = make_city()
    site = make_website(city)
    return city, site


@pytest.fixture
def make(db_session, make_event, town):
    city, site = town

    def _make(
        title="Bachata & Merengue",
        *,
        labeled=None,
        model=MAIN,
        hidden=False,
        website=site,
        city=city,
        description=DESCRIPTION,
        **values,
    ):
        values.setdefault("start_date", PAST if labeled else SOON)
        event = make_event(
            city, title=title, canonical_url=f"https://x/{next(_urls)}", website=website,
            description=description, **values,
        )
        if labeled is not None:
            set_ai_category(event, labeled, PROMPT_VERSION)
            record_label(event, model=model)
            event.ai_last_attempt_at = datetime.now(UTC) - timedelta(days=1)
            event.is_active = not hidden
        db_session.commit()
        return event

    return _make


def _reload(db_session, event_id):
    db_session.expire_all()
    return db_session.get(Event, event_id)


def _categories(db_session):
    return {c.id: c for c in db_session.query(EventCategory).all()}


def _sweep(db_session, mode_value="on"):
    db = SessionLocal()
    try:
        return ai_label_reuse.history_sweep(
            db, mode=mode_value, main_model=MAIN, categories=_categories(db_session)
        )
    finally:
        db.close()


def _revalidate(db_session):
    db = SessionLocal()
    try:
        return ai_label_reuse.revalidate(
            db, main_model=MAIN, categories=_categories(db_session)
        )
    finally:
        db.close()


def _stub(monkeypatch, *, keep=True, category="music", limited=False):
    sent: list[list[int]] = []

    def fake(self, options, events):
        sent.append([e.id for e in events])
        if limited:
            self.last_stats.retry_after_seconds = 1200.0
            raise GeminiQuotaExceeded("HTTP 429", 1200.0, "TPD")
        return {e.id: EventLabel(category, keep) for e in events}

    monkeypatch.setattr(GroqCategorizer, "classify_batch", fake)
    return sent


# --- The key ------------------------------------------------------------------------


def test_digest_is_the_model_payload_without_the_id():
    item = EventToClassify(id=7, title=" Jazz  Night ", description="x" * 700, venue="Hall")
    entry = _event_payload([item], description_chars=600)[0]
    entry.pop("id")
    assert content_digest(
        title=" Jazz  Night ", description="x" * 700, source_category=None, venue="Hall"
    ) == content_digest(
        title="Jazz Night", description="x" * 600 + "y" * 50, source_category="", venue=" Hall"
    )
    assert content_digest(
        title="Jazz Night", description="x" * 700, source_category=None, venue="Hall"
    ) != content_digest(
        title="Jazz Night", description="x" * 700, source_category=None, venue="Hall",
        description_chars=500,
    )
    assert content_digest(
        title="Jazz Night", description="a", source_category=None, venue=None
    ) != content_digest(title="Jazz Night", description="b", source_category=None, venue=None)
    assert entry["description"].endswith("…")


def test_model_labels_store_the_digest(make, cats):
    source = make(labeled=cats["music"])
    assert source.ai_content_digest == content_digest(
        title=source.title, description=source.description,
        source_category=source.source_category, venue=source.venue,
    )
    assert source.ai_label_origin is None


def test_mode_is_off_by_default_and_unknown_values_are_off(monkeypatch):
    assert get_settings().ai_label_reuse_mode == "off"
    monkeypatch.setattr(get_settings(), "ai_label_reuse_mode", "yes please")
    assert ai_label_reuse.reuse_mode() == "off"
    assert ai_label_reuse.MIN_HISTORY_SUPPORT == 3


# --- History: who counts and who blocks -------------------------------------------


def test_three_agreeing_labels_give_the_category_and_only_the_category(
    db_session, groq, make, cats
):
    sources = [make(labeled=cats["music"]) for _ in range(3)]
    waiting = make(category=cats["food-and-drink"])
    before = (waiting.is_active, waiting.visibility_set_by_admin_at, waiting.category_override_id)

    assert _sweep(db_session)["reused"] == 1
    event = _reload(db_session, waiting.id)
    assert event.category_id == cats["music"].id
    assert event.category_source == "ai"
    assert event.ai_prompt_version == PROMPT_VERSION
    assert event.ai_label_status == LABELED
    assert event.ai_label_origin == "reused_history"
    assert (event.is_active, event.visibility_set_by_admin_at, event.category_override_id) == before
    row = db_session.query(AiLabelReuse).one()
    assert row.mode == "applied" and row.kind == "history" and row.support_count == 3
    assert sorted(row.source_event_ids) == sorted(s.id for s in sources)
    assert row.prev_category_id == cats["food-and-drink"].id
    assert row.prev_category_source == "uncategorized"
    assert ai_categorization.pending_events(db_session).count() == 0


@pytest.mark.parametrize(
    "setup",
    [
        "two_labels",
        "one_disagrees",
        "hidden_source",
        "override_in_group",
        "needs_review_in_group",
        "reused_label_is_not_a_source",
        "other_model",
        "older_prompt",
        "stale_source",
        "words_changed_since_labeling",
        "other_source",
        "other_town",
    ],
)
def test_groups_that_are_not_reused(
    db_session, groq, make, cats, make_city, make_website, town, setup
):
    city, site = town
    count_ok = 2 if setup in ("two_labels", "reused_label_is_not_a_source") else 3
    sources = [make(labeled=cats["music"]) for _ in range(count_ok)]
    if setup == "one_disagrees":
        make(labeled=cats["arts-and-culture"])
    elif setup == "hidden_source":
        make(labeled=cats["music"], hidden=True)
    elif setup == "override_in_group":
        make(labeled=cats["music"], category_override_id=cats["music"].id)
    elif setup == "needs_review_in_group":
        bad = make(labeled=cats["music"])
        bad.ai_label_status = NEEDS_REVIEW
        bad.category_source = "uncategorized"
    elif setup == "reused_label_is_not_a_source":
        reused = make(labeled=cats["music"])
        reused.ai_label_origin = "reused_history"
    elif setup == "other_model":
        sources[0].ai_model = "openai/gpt-oss-20b"
    elif setup == "older_prompt":
        sources[0].ai_prompt_version = "cat-v2"
    elif setup == "stale_source":
        sources[0].ai_label_status = STALE
    elif setup == "words_changed_since_labeling":
        sources[0].description = DESCRIPTION + " Now with salsa."
    db_session.commit()
    if setup == "other_source":
        waiting = make(website=make_website(city, name="Other", base_url="https://o.example"))
    elif setup == "other_town":
        other = make_city(name="Elsewhere", slug="elsewhere")
        waiting = make(city=other, website=make_website(other, base_url="https://e.example"))
    else:
        waiting = make()

    result = _sweep(db_session)
    assert result["reused"] == 0
    assert _reload(db_session, waiting.id).ai_label_origin is None
    assert db_session.query(AiLabelReuse).count() == 0


def test_an_event_without_a_source_is_never_reused(db_session, groq, make, cats):
    for _ in range(3):
        make(labeled=cats["music"], website=None)
    waiting = make(website=None)
    assert _sweep(db_session)["reused"] == 0
    assert _reload(db_session, waiting.id).category_source != "ai"


def test_the_sweep_looks_at_an_event_again_only_after_it_changes(
    db_session, groq, make, cats
):
    for _ in range(2):
        make(labeled=cats["music"])
    waiting = make()
    assert _sweep(db_session)["looked_at"] == 1
    assert _sweep(db_session)["looked_at"] == 0
    make(labeled=cats["music"])  # a third label arrives
    event = _reload(db_session, waiting.id)
    event.updated_at = datetime.now(UTC) + timedelta(seconds=5)  # a re-scrape touched it
    db_session.commit()
    assert _sweep(db_session)["reused"] == 1


# --- Modes --------------------------------------------------------------------------


def test_off_changes_nothing_about_labeling(db_session, groq, mode, make, cats, monkeypatch):
    mode("off")
    for _ in range(3):
        make(labeled=cats["music"])
    waiting = [make() for _ in range(2)]
    sent = _stub(monkeypatch)
    assert ai_categorization.drain_categorization_queue(SessionLocal, limit=25) == 2
    assert sent == [[w.id for w in waiting]]
    assert db_session.query(AiLabelReuse).count() == 0
    assert db_session.query(AiReuseCheck).count() == 0
    assert all(_reload(db_session, w.id).ai_label_origin is None for w in waiting)
    assert ai_categorization.queue_status(db_session)["reuse"] == {"mode": "off"}


def _snapshot(db_session, ids):
    db_session.expire_all()
    columns = [c.name for c in Event.__table__.columns]
    return {
        i: tuple(getattr(db_session.get(Event, i), c) for c in columns) for i in ids
    }


def test_shadow_records_decisions_but_changes_no_event_and_sends_everything(
    db_session, groq, mode, make, cats, monkeypatch
):
    mode("shadow")
    for _ in range(3):
        make(labeled=cats["music"])
    waiting = [make() for _ in range(2)]
    before = _snapshot(db_session, [w.id for w in waiting])

    ai_categorization.reuse_maintenance(SessionLocal)
    assert _snapshot(db_session, [w.id for w in waiting]) == before
    rows = db_session.query(AiLabelReuse).all()
    assert {r.event_id for r in rows} == {w.id for w in waiting}
    assert {r.mode for r in rows} == {"shadow"}

    sent = _stub(monkeypatch, category="arts-and-culture")
    ai_categorization.drain_categorization_queue(SessionLocal, limit=25)
    assert sent == [[w.id for w in waiting]]  # no de-duplication in shadow
    db_session.expire_all()
    rows = db_session.query(AiLabelReuse).all()
    assert {r.model_outcome_category_id for r in rows} == {cats["arts-and-culture"].id}
    status = ai_categorization.queue_status(db_session)["reuse"]
    assert status["mode"] == "shadow"
    assert status["last_24h"]["shadow_compared"] == 2
    assert status["last_24h"]["shadow_agreed"] == 0
    assert all(_reload(db_session, w.id).ai_label_origin is None for w in waiting)


def test_on_reuses_before_asking_the_model(db_session, groq, mode, make, cats, monkeypatch):
    mode("on")
    for _ in range(3):
        make(labeled=cats["music"])
    waiting = make()
    other = make("Pottery Class", description="Throw a bowl on the wheel.")
    sent = _stub(monkeypatch, category="arts-and-culture")
    ai_categorization.drain_categorization_queue(SessionLocal, limit=25)
    assert sent == [[other.id]]
    assert _reload(db_session, waiting.id).ai_label_origin == "reused_history"


def test_reuse_keeps_working_while_the_model_is_rate_limited(
    db_session, groq, mode, make, cats, monkeypatch
):
    mode("on")
    for _ in range(3):
        make(labeled=cats["music"])
    waiting = make()
    db_session.add(AiLabelBatch(
        provider="groq", model=MAIN, outcome="rate_limited", retry_after_seconds=1200.0,
        created_at=datetime.now(UTC) - timedelta(minutes=1),
    ))
    db_session.commit()
    sent = _stub(monkeypatch)
    with pytest.raises(GeminiQuotaExceeded):
        ai_categorization.drain_categorization_queue(SessionLocal, limit=25)
    assert sent == []
    assert _reload(db_session, waiting.id).ai_label_origin == "reused_history"


def test_on_sends_one_copy_and_gives_its_fresh_answer_to_the_others(
    db_session, groq, mode, make, cats, monkeypatch
):
    mode("on")
    copies = [make() for _ in range(3)]
    sent = _stub(monkeypatch, category="music", keep=True)
    assert ai_categorization.drain_categorization_queue(SessionLocal, limit=25) == 1
    assert sent == [[copies[0].id]]
    first = _reload(db_session, copies[0].id)
    assert first.ai_label_origin is None and first.category_id == cats["music"].id
    for copy in copies[1:]:
        event = _reload(db_session, copy.id)
        assert event.ai_label_origin == "reused_queue"
        assert event.category_id == cats["music"].id
        assert event.is_active
    rows = db_session.query(AiLabelReuse).filter_by(kind="queue").all()
    assert len(rows) == 2 and {r.support_count for r in rows} == {1}


def test_a_fresh_hide_is_never_copied_each_copy_gets_its_own_answer(
    db_session, groq, mode, make, cats, monkeypatch
):
    mode("on")
    copies = [make() for _ in range(3)]
    sent = _stub(monkeypatch, category="music", keep=False)
    ai_categorization.drain_categorization_queue(SessionLocal, limit=25)
    assert not _reload(db_session, copies[0].id).is_active  # the model hid this one
    for copy in copies[1:]:
        event = _reload(db_session, copy.id)
        assert event.is_active and event.ai_label_origin is None
        assert event.category_source != "ai"
    ai_categorization.drain_categorization_queue(SessionLocal, limit=25)
    assert sent[1] == [copies[1].id]  # the next copy goes to the model itself


def test_a_fresh_answer_that_disagrees_with_an_older_label_is_not_copied(
    db_session, groq, mode, make, cats, monkeypatch
):
    mode("on")
    make(labeled=cats["arts-and-culture"])
    copies = [make() for _ in range(2)]
    _stub(monkeypatch, category="music", keep=True)
    ai_categorization.drain_categorization_queue(SessionLocal, limit=25)
    assert _reload(db_session, copies[1].id).ai_label_origin is None


# --- A new label in the group: waiting events are looked at again ----------------
#
# The waiting event's title differs from the others only in spacing: the model
# reads the same words (same digest, same group), but the raw titles differ, so
# the queue copy step (which starts from raw titles) never reaches it. Only the
# group-wide forgetting of checks brings it back to the historical sweep.

SPACED = "Bachata &  Merengue"


def _checked_once(db_session, make, cats, mode_value):
    for _ in range(2):
        make(labeled=cats["music"])
    waiting = make(SPACED)
    assert _sweep(db_session, mode_value)["looked_at"] == 1
    assert _sweep(db_session, mode_value)["looked_at"] == 0  # marked, not looked at again
    assert db_session.get(AiReuseCheck, waiting.id) is not None
    newcomer = make(start_date=date.today() + timedelta(days=1))  # first in the queue
    return waiting, newcomer


@pytest.mark.parametrize("mode_value", ["shadow", "on"])
def test_a_new_agreeing_label_brings_waiting_events_back(
    db_session, groq, mode, make, cats, monkeypatch, mode_value
):
    mode(mode_value)
    waiting, newcomer = _checked_once(db_session, make, cats, mode_value)
    sent = _stub(monkeypatch, category="music")
    ai_categorization.drain_categorization_queue(SessionLocal, limit=1)
    assert sent == [[newcomer.id]]
    db_session.expire_all()
    assert db_session.get(AiReuseCheck, waiting.id) is None
    assert _reload(db_session, waiting.id).category_source != "ai"  # not a queue copy

    totals = _sweep(db_session, mode_value)
    assert totals["looked_at"] == 1
    event = _reload(db_session, waiting.id)
    if mode_value == "on":
        assert totals["reused"] == 1
        assert event.category_id == cats["music"].id
        assert event.ai_label_origin == "reused_history"
    else:
        assert totals["shadowed"] == 1
        assert event.category_source != "ai"
        row = db_session.query(AiLabelReuse).filter_by(event_id=waiting.id).one()
        assert (row.mode, row.category_id, row.support_count) == (
            "shadow", cats["music"].id, 3
        )


def test_a_new_conflicting_label_keeps_the_waiting_event_on_the_model_path(
    db_session, groq, mode, make, cats, monkeypatch
):
    mode("on")
    waiting, newcomer = _checked_once(db_session, make, cats, "on")
    sent = _stub(monkeypatch, category="arts-and-culture")
    ai_categorization.drain_categorization_queue(SessionLocal, limit=1)
    assert sent == [[newcomer.id]]
    db_session.expire_all()
    assert db_session.get(AiReuseCheck, waiting.id) is None

    totals = _sweep(db_session, "on")
    assert (totals["looked_at"], totals["reused"]) == (1, 0)
    assert _reload(db_session, waiting.id).category_source != "ai"
    assert db_session.query(AiLabelReuse).filter_by(event_id=waiting.id).count() == 0
    sent = _stub(monkeypatch, category="music")
    ai_categorization.drain_categorization_queue(SessionLocal, limit=25)
    assert sent == [[waiting.id]]


def test_marks_are_forgotten_while_off_and_nothing_is_locked_without_marks(
    db_session, groq, mode, make, cats, monkeypatch
):
    mode("shadow")
    waiting, newcomer = _checked_once(db_session, make, cats, "shadow")
    other = make("Salsa Night", start_date=date.today() + timedelta(days=2))
    mode("off")
    statements: list[str] = []

    def record(conn, cursor, statement, *args):
        statements.append(statement.strip()[:60].upper())

    _stub(monkeypatch, category="music")
    sa_event.listen(engine, "before_cursor_execute", record)
    try:
        ai_categorization.drain_categorization_queue(SessionLocal, limit=1)
    finally:
        sa_event.remove(engine, "before_cursor_execute", record)
    db_session.expire_all()
    assert db_session.get(AiReuseCheck, waiting.id) is None  # an old mark still goes
    assert any(s.startswith("DELETE FROM AI_REUSE_CHECKS") for s in statements)

    db_session.query(AiReuseCheck).delete()
    db_session.commit()
    statements.clear()
    sa_event.listen(engine, "before_cursor_execute", record)
    try:
        ai_categorization.drain_categorization_queue(SessionLocal, limit=1)
    finally:
        sa_event.remove(engine, "before_cursor_execute", record)
    assert _reload(db_session, other.id).category_source == "ai"
    assert not any("AI_REUSE_CHECKS" in s and not s.startswith("SELECT") for s in statements)
    assert not any(s.startswith("BEGIN IMMEDIATE") for s in statements)


# --- Stale protection, revert --------------------------------------------------------


def test_a_reused_label_goes_stale_when_its_words_change(db_session, groq, make, cats):
    for _ in range(3):
        make(labeled=cats["music"])
    waiting = make()
    _sweep(db_session)
    event = _reload(db_session, waiting.id)
    event.description = "Moved online this week."
    assert requeue_if_inputs_changed(event)
    db_session.commit()
    assert event.ai_label_status == STALE
    assert ai_categorization.pending_events(db_session).filter(Event.id == event.id).count() == 1


def test_revert_restores_the_exact_previous_state(db_session, groq, make, cats):
    for _ in range(3):
        make(labeled=cats["music"])
    waiting = make(category=cats["food-and-drink"], category_source="rule")
    _sweep(db_session)
    db = SessionLocal()
    try:
        assert ai_label_reuse.revert(db, event_id=waiting.id) == 1
    finally:
        db.close()
    event = _reload(db_session, waiting.id)
    assert (event.category_id, event.category_source, event.ai_label_origin) == (
        cats["food-and-drink"].id, "rule", None,
    )
    assert event.ai_label_status is None and event.ai_prompt_version is None
    event.updated_at = datetime.now(UTC) + timedelta(seconds=5)
    db_session.commit()
    assert _sweep(db_session)["reused"] == 0  # not reused again for the same words


# --- Daily revalidation of the WHOLE group ------------------------------------------


@pytest.mark.parametrize("change", ["override", "hidden", "words", "needs_review"])
def test_revalidation_checks_sources_outside_the_stored_sample(
    db_session, groq, make, cats, change
):
    sources = [make(labeled=cats["music"]) for _ in range(60)]
    waiting = make()
    _sweep(db_session)
    row = db_session.query(AiLabelReuse).one()
    assert row.support_count == 60
    assert len(row.source_event_ids) == ai_label_reuse.SOURCE_SAMPLE
    outside = [s for s in sources if s.id not in set(row.source_event_ids)]
    assert outside, "the test needs a source that is not in the stored sample"

    assert _revalidate(db_session)["valid"] == 1  # untouched group: still valid

    source = _reload(db_session, outside[-1].id)
    if change == "override":
        source.category_override_id = cats["arts-and-culture"].id
    elif change == "hidden":
        source.is_active = False
    elif change == "words":
        source.description = "Cancelled."
        requeue_if_inputs_changed(source)
    elif change == "needs_review":
        source.ai_label_status = NEEDS_REVIEW
    db_session.commit()
    row = _reload_row(db_session, row.id)
    row.validated_at = datetime.now(UTC) - timedelta(days=2)  # due again
    db_session.commit()

    assert _revalidate(db_session)["stale"] == 1
    event = _reload(db_session, waiting.id)
    assert event.ai_label_status == STALE
    assert event.category_id == cats["music"].id  # kept until the model answers
    assert event.is_active
    assert _reload_row(db_session, row.id).staled_at is not None


def _reload_row(db_session, row_id):
    db_session.expire_all()
    return db_session.get(AiLabelReuse, row_id)


def test_revalidation_leaves_a_label_the_model_replaced(db_session, groq, make, cats):
    for _ in range(3):
        make(labeled=cats["music"])
    waiting = make()
    _sweep(db_session)
    event = _reload(db_session, waiting.id)
    set_ai_category(event, cats["arts-and-culture"], PROMPT_VERSION)
    record_label(event, model=MAIN)
    db_session.commit()
    assert _revalidate(db_session)["closed"] == 1
    assert _reload(db_session, waiting.id).category_id == cats["arts-and-culture"].id


# --- The write lock -----------------------------------------------------------------


@pytest.mark.skipif(not IS_SQLITE, reason="proves the SQLite lock")
def test_sqlite_the_lock_is_taken_before_anything_is_read(db_session, groq, make, cats):
    for _ in range(3):
        make(labeled=cats["music"])
    make()
    statements: list[str] = []

    def record(conn, cursor, statement, *args):
        statements.append(statement.strip()[:60].upper())

    sa_event.listen(engine, "before_cursor_execute", record)
    try:
        _sweep(db_session)
    finally:
        sa_event.remove(engine, "before_cursor_execute", record)
    # Within the group's transaction the first statement is BEGIN IMMEDIATE,
    # before the group's rows are read.
    begin = next(i for i, s in enumerate(statements) if s.startswith("BEGIN IMMEDIATE"))
    group_read = next(
        i for i, s in enumerate(statements) if i > begin and s.startswith("SELECT")
    )
    assert begin < group_read
    db = SessionLocal()
    try:
        ai_label_reuse.lock_for_write(db)
        assert db.connection().connection.dbapi_connection.in_transaction
        with pytest.raises(RuntimeError):
            ai_label_reuse.lock_for_write(db)
        db.rollback()
    finally:
        db.close()


def _raw_sqlite():
    connection = sqlite3.connect(engine.url.database, timeout=0.2, isolation_level=None)
    return connection


@pytest.mark.skipif(not IS_SQLITE, reason="proves the SQLite lock")
def test_sqlite_an_override_cannot_land_between_the_final_checks_and_the_write(
    db_session, groq, make, cats, monkeypatch
):
    """Two sessions: while the reuse transaction sits between its final
    checks and its write, an administrator's override (a second connection)
    is refused by the database lock; it lands only after the reuse commits,
    and then it wins as an override always does."""
    for _ in range(3):
        make(labeled=cats["music"])
    waiting = make()
    attempts: list[str] = []
    real = ai_label_reuse.evaluate_group

    def checks_then_concurrent_write(*args, **kwargs):
        decision = real(*args, **kwargs)  # the final checks have just run
        other = _raw_sqlite()
        try:
            other.execute(
                "UPDATE events SET category_override_id = ? WHERE id = ?",
                (cats["arts-and-culture"].id, waiting.id),
            )
            attempts.append("written")
        except sqlite3.OperationalError as exc:
            attempts.append(str(exc))
        finally:
            other.close()
        return decision

    monkeypatch.setattr(ai_label_reuse, "evaluate_group", checks_then_concurrent_write)
    assert _sweep(db_session)["reused"] == 1
    assert attempts == ["database is locked"]
    event = _reload(db_session, waiting.id)
    assert event.ai_label_origin == "reused_history" and event.category_override_id is None

    other = _raw_sqlite()  # the same write now succeeds, after the reuse committed
    other.execute(
        "UPDATE events SET category_override_id = ? WHERE id = ?",
        (cats["arts-and-culture"].id, waiting.id),
    )
    other.close()
    assert _reload(db_session, waiting.id).effective_category.id == cats["arts-and-culture"].id


@pytest.mark.skipif(not IS_SQLITE, reason="proves the SQLite lock")
def test_sqlite_an_import_cannot_change_a_source_during_the_decision(
    db_session, groq, make, cats, monkeypatch
):
    sources = [make(labeled=cats["music"]) for _ in range(3)]
    make()
    attempts: list[str] = []
    real = ai_label_reuse.evaluate_group

    def checks_then_rescrape(*args, **kwargs):
        decision = real(*args, **kwargs)
        other = _raw_sqlite()
        try:
            other.execute(
                "UPDATE events SET description = 'Cancelled.' WHERE id = ?", (sources[0].id,)
            )
            attempts.append("written")
        except sqlite3.OperationalError as exc:
            attempts.append(str(exc))
        finally:
            other.close()
        return decision

    monkeypatch.setattr(ai_label_reuse, "evaluate_group", checks_then_rescrape)
    _sweep(db_session)
    assert attempts == ["database is locked"]


@pytest.mark.skipif(not IS_SQLITE, reason="SQLite ordering")
def test_sqlite_an_override_committed_before_the_lock_wins(
    db_session, groq, make, cats, monkeypatch
):
    for _ in range(3):
        make(labeled=cats["music"])
    waiting = make()
    real = ai_label_reuse.lock_for_write

    def override_first(db):
        other = _raw_sqlite()
        other.execute(
            "UPDATE events SET category_override_id = ? WHERE id = ?",
            (cats["arts-and-culture"].id, waiting.id),
        )
        other.close()
        real(db)

    monkeypatch.setattr(ai_label_reuse, "lock_for_write", override_first)
    assert _sweep(db_session)["reused"] == 0
    assert _reload(db_session, waiting.id).ai_label_origin is None


@pytest.mark.skipif(IS_SQLITE, reason="proves the PostgreSQL row locks")
@pytest.mark.parametrize("which", ["target", "source"])
def test_postgres_rows_are_locked_between_the_final_checks_and_the_write(
    db_session, groq, make, cats, monkeypatch, which
):
    sources = [make(labeled=cats["music"]) for _ in range(3)]
    waiting = make()
    row_id = waiting.id if which == "target" else sources[0].id
    attempts: list[str] = []
    real = ai_label_reuse.evaluate_group

    def checks_then_concurrent_write(*args, **kwargs):
        decision = real(*args, **kwargs)
        result: list[str] = []

        def other_session():
            with engine.connect() as conn:
                conn.execute(text("SET lock_timeout = '200ms'"))
                try:
                    conn.execute(
                        text("UPDATE events SET category_override_id = :c WHERE id = :i"),
                        {"c": cats["arts-and-culture"].id, "i": row_id},
                    )
                    conn.commit()
                    result.append("written")
                except Exception as exc:  # noqa: BLE001
                    result.append(type(exc.orig).__name__ if hasattr(exc, "orig") else str(exc))
                    conn.rollback()

        thread = threading.Thread(target=other_session)
        thread.start()
        thread.join(10)
        attempts.extend(result)
        return decision

    monkeypatch.setattr(ai_label_reuse, "evaluate_group", checks_then_concurrent_write)
    assert _sweep(db_session)["reused"] == 1
    assert attempts == ["LockNotAvailable"]
    assert _reload(db_session, waiting.id).ai_label_origin == "reused_history"


@pytest.mark.skipif(IS_SQLITE, reason="PostgreSQL ordering")
def test_postgres_an_override_committed_before_the_lock_wins(
    db_session, groq, make, cats, monkeypatch
):
    for _ in range(3):
        make(labeled=cats["music"])
    waiting = make()
    real = ai_label_reuse.lock_for_write

    def override_first(db):
        with engine.connect() as conn:
            conn.execute(
                text("UPDATE events SET category_override_id = :c WHERE id = :i"),
                {"c": cats["arts-and-culture"].id, "i": waiting.id},
            )
            conn.commit()
        real(db)

    monkeypatch.setattr(ai_label_reuse, "lock_for_write", override_first)
    assert _sweep(db_session)["reused"] == 0


def test_a_failing_group_rolls_back_alone(db_session, groq, make, cats, monkeypatch):
    for _ in range(3):
        make(labeled=cats["music"])
    for _ in range(3):
        make("Pottery Class", labeled=cats["arts-and-culture"], description="Throw a bowl.")
    jazz = make()
    pottery = make("Pottery Class", description="Throw a bowl.")
    real = ai_label_reuse._apply

    def flaky(db, event, *args, **kwargs):
        if event.id == jazz.id:
            raise RuntimeError("boom")
        return real(db, event, *args, **kwargs)

    monkeypatch.setattr(ai_label_reuse, "_apply", flaky)
    result = _sweep(db_session)
    assert result["failed"] == 1 and result["reused"] == 1
    assert _reload(db_session, jazz.id).ai_label_origin is None
    assert _reload(db_session, pottery.id).ai_label_origin == "reused_history"
    assert db_session.query(AiLabelReuse).count() == 1


def test_backfill_fills_digests_and_nothing_else(db_session, make, cats):
    source = make(labeled=cats["music"])
    source.ai_content_digest = None
    db_session.commit()
    updated_before = _reload(db_session, source.id).updated_at
    db = SessionLocal()
    try:
        assert ai_label_reuse.backfill_digests(db, apply=False) == 1
        assert _reload(db_session, source.id).ai_content_digest is None
        assert ai_label_reuse.backfill_digests(db, apply=True) == 1
    finally:
        db.close()
    event = _reload(db_session, source.id)
    assert event.ai_content_digest is not None
    assert event.updated_at == updated_before


@pytest.fixture
def admin_client(client, make_super_admin, login):
    make_super_admin(email="reuse-root@example.com")
    login("reuse-root@example.com")
    return client


def test_admin_page_shows_reuse_and_can_revert(
    db_session, groq, mode, make, cats, admin_client
):
    mode("on")
    for _ in range(3):
        make(labeled=cats["music"])
    waiting = make(category=cats["food-and-drink"])
    _sweep(db_session)
    page = admin_client.get("/admin/ai-labeling")
    assert page.status_code == 200
    assert "Category reuse" in page.text
    assert f"/admin/ai-labeling/events/{waiting.id}/revert-reuse" in page.text
    resp = admin_client.post(
        f"/admin/ai-labeling/events/{waiting.id}/revert-reuse",
        data={"csrf_token": admin_client.cookies.get("csrf_token")},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    event = _reload(db_session, waiting.id)
    assert event.ai_label_origin is None and event.category_id == cats["food-and-drink"].id
