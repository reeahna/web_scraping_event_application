from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.base import utcnow


class AiLabelReuse(Base):
    """One category-reuse decision (app.services.ai_label_reuse): the event,
    the identical-words group it belongs to, the category the group's genuine
    main-model labels agree on and how many support it. mode "shadow" rows
    record a decision that changed nothing; "applied" rows changed the event
    and hold its exact previous state so the change can be reverted."""

    __tablename__ = "ai_label_reuses"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
    # "shadow" or "applied".
    mode: Mapped[str] = mapped_column(String(16))
    # "history" (existing labels) or "queue" (a fresh answer for a copy).
    kind: Mapped[str] = mapped_column(String(16))
    event_id: Mapped[int] = mapped_column(
        ForeignKey("events.id", ondelete="CASCADE"), index=True
    )
    city_id: Mapped[int] = mapped_column(Integer)
    website_id: Mapped[int] = mapped_column(Integer)
    content_digest: Mapped[str] = mapped_column(String(64))
    # ai_input_hash of the event's words when the decision was made.
    input_hash: Mapped[str] = mapped_column(String(64))
    category_id: Mapped[int] = mapped_column(Integer)
    # Exact number of agreeing genuine labels at decision time.
    support_count: Mapped[int] = mapped_column(Integer)
    # At most SOURCE_SAMPLE ids, for display only. Revalidation always
    # queries the whole group again (see ai_label_reuse.revalidate).
    source_event_ids: Mapped[list] = mapped_column(JSON, default=list)
    # The event's state before an applied reuse, restored by a revert.
    prev_category_id: Mapped[int | None] = mapped_column(Integer, default=None)
    prev_category_source: Mapped[str | None] = mapped_column(String(32), default=None)
    prev_ai_prompt_version: Mapped[str | None] = mapped_column(String(16), default=None)
    prev_ai_label_status: Mapped[str | None] = mapped_column(String(16), default=None)
    prev_ai_model: Mapped[str | None] = mapped_column(String(100), default=None)
    # Shadow rows: the category the main model later gave this event.
    model_outcome_category_id: Mapped[int | None] = mapped_column(Integer, default=None)
    model_outcome_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    # Applied rows: when the group was last checked again, and the outcome.
    validated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None, index=True
    )
    # Set when the reused label was sent back to the model because its group
    # no longer supports it, or reverted by hand. Closed rows are not checked.
    staled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    reverted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    closed_reason: Mapped[str | None] = mapped_column(String(200), default=None)


class AiReuseCheck(Base):
    """A waiting event the historical-reuse sweep has looked at and could not
    reuse. Kept apart from events so a shadow run writes nothing on events.
    The event is looked at again when it changes (events.updated_at is later
    than checked_at) or when a main-model label lands in its group: the row
    keeps the group key the event was looked at under (town, source, content
    digest; empty for an event that has no key), so a new label removes the
    marks of its whole group through one indexed delete. Waiting events have
    no stored digest of their own, which is why the key lives here."""

    __tablename__ = "ai_reuse_checks"
    __table_args__ = (
        Index("ix_ai_reuse_checks_key", "city_id", "website_id", "content_digest"),
    )

    event_id: Mapped[int] = mapped_column(
        ForeignKey("events.id", ondelete="CASCADE"), primary_key=True
    )
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    city_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    website_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    content_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
