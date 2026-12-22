import json
from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models.event_provenance import EventProvenance
from app.models.extraction_run import ExtractionRun

# A recheck (app.services.event_recheck) marks its rows this way. Its rows are
# a separate lineage: they record when a recheck confirmed an event, which
# that service reads back, so they are never compared with import rows.
RECHECK_MARK = "recheck:"

# Rows read per page while looking for the event's previous import row.
_PAGE = 50


def is_recheck_row(transformation_history: list[str] | None) -> bool:
    return any(str(step).startswith(RECHECK_MARK) for step in transformation_history or ())


def provenance_signature(
    *,
    website_id: int,
    source_page: str,
    extraction_pattern: str,
    pattern_version: str,
    raw_record_hash: str,
    field_source_paths: dict[str, Any] | None,
    transformation_history: list[str] | tuple[str, ...] | None,
) -> tuple:
    """What makes two provenance rows of one event say the same thing: the
    same source record (its hash), read from the same page by the same
    pattern version, with the same field lineage and transformations.

    The run id, the time and `source_response_hash` (a hash of the whole
    listing page, which changes whenever any other event on it changes) are
    left out: they say when the record was seen, not what it was."""
    return (
        website_id,
        source_page or "",
        extraction_pattern or "",
        pattern_version or "",
        raw_record_hash or "",
        json.dumps(field_source_paths or {}, sort_keys=True, separators=(",", ":")),
        tuple(str(step) for step in transformation_history or ()),
    )


def signature_of(row: EventProvenance) -> tuple:
    return provenance_signature(
        website_id=row.website_id,
        source_page=row.source_page,
        extraction_pattern=row.extraction_pattern,
        pattern_version=row.pattern_version,
        raw_record_hash=row.raw_record_hash,
        field_source_paths=row.field_source_paths,
        transformation_history=row.transformation_history,
    )


def latest_import_provenance(
    db: Session, *, event_id: int, website_id: int
) -> EventProvenance | None:
    """The newest row an import (not a recheck) of this website wrote for
    this event, or None. Recheck runs are left out in the query itself, so
    any number of rechecks since the last import cannot hide that import
    row. Rows are read newest first in pages until one qualifies."""
    query = (
        db.query(EventProvenance)
        .outerjoin(ExtractionRun, ExtractionRun.id == EventProvenance.extraction_run_id)
        .filter(
            EventProvenance.event_id == event_id,
            EventProvenance.website_id == website_id,
            or_(ExtractionRun.run_type.is_(None), ExtractionRun.run_type != "recheck"),
        )
        .order_by(EventProvenance.id.desc())
    )
    before: int | None = None
    while True:
        page = query.filter(EventProvenance.id < before) if before is not None else query
        rows = page.limit(_PAGE).all()
        for row in rows:
            # A row whose run is gone keeps its recheck mark in its history.
            if not is_recheck_row(row.transformation_history):
                return row
        if len(rows) < _PAGE:
            return None
        before = rows[-1].id


def create_event_provenance(
    db: Session,
    *,
    event_id: int,
    extraction_run_id: int | None,
    website_id: int,
    source_page: str,
    extraction_pattern: str,
    pattern_version: str,
    raw_record_hash: str,
    source_response_hash: str,
    field_source_paths: dict[str, str],
    transformation_history: list[str],
    commit: bool = True,
) -> EventProvenance:
    provenance = EventProvenance(
        event_id=event_id,
        extraction_run_id=extraction_run_id,
        website_id=website_id,
        source_page=source_page,
        extraction_pattern=extraction_pattern,
        pattern_version=pattern_version,
        raw_record_hash=raw_record_hash,
        source_response_hash=source_response_hash,
        field_source_paths=field_source_paths,
        transformation_history=transformation_history,
    )
    db.add(provenance)
    if not commit:
        # The import loop commits once per batch of events.
        return provenance
    db.commit()
    db.refresh(provenance)
    return provenance


def record_import_provenance(
    db: Session,
    *,
    event_id: int,
    extraction_run_id: int | None,
    website_id: int,
    source_page: str,
    extraction_pattern: str,
    pattern_version: str,
    raw_record_hash: str,
    source_response_hash: str,
    field_source_paths: dict[str, str],
    transformation_history: list[str],
) -> EventProvenance | None:
    """An import's provenance row, written only when it differs from the
    event's previous import row (see provenance_signature). An unchanged
    re-import adds nothing: `Event.scraped_at` already records that the
    source listed the event again. Returns the new row, or None when it was
    a repeat. Does not commit (the import loop commits in batches).

    Idempotent: a retried run, or a second run that sees the same record,
    finds the row the first one wrote and writes no copy. Imports of one
    website run one at a time (the scheduler's per-site lock), and the
    (event_id, extraction_run_id) unique constraint still guards a run."""
    previous = latest_import_provenance(db, event_id=event_id, website_id=website_id)
    new_signature = provenance_signature(
        website_id=website_id,
        source_page=source_page,
        extraction_pattern=extraction_pattern,
        pattern_version=pattern_version,
        raw_record_hash=raw_record_hash,
        field_source_paths=field_source_paths,
        transformation_history=transformation_history,
    )
    if previous is not None and signature_of(previous) == new_signature:
        return None
    return create_event_provenance(
        db,
        event_id=event_id,
        extraction_run_id=extraction_run_id,
        website_id=website_id,
        source_page=source_page,
        extraction_pattern=extraction_pattern,
        pattern_version=pattern_version,
        raw_record_hash=raw_record_hash,
        source_response_hash=source_response_hash,
        field_source_paths=field_source_paths,
        transformation_history=transformation_history,
        commit=False,
    )


def list_provenance_for_event(db: Session, event_id: int) -> list[EventProvenance]:
    return (
        db.query(EventProvenance)
        .filter(EventProvenance.event_id == event_id)
        .order_by(EventProvenance.created_at.desc())
        .all()
    )


def get_latest_provenance_for_event(db: Session, event_id: int) -> EventProvenance | None:
    return (
        db.query(EventProvenance)
        .filter(EventProvenance.event_id == event_id)
        .order_by(EventProvenance.created_at.desc())
        .first()
    )
