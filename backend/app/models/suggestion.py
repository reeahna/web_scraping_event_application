from datetime import date, datetime
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, String, Text, false
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.models.base import utcnow

if TYPE_CHECKING:
    from app.models.city import City
    from app.models.user import User


class Suggestion(Base):
    """Something a visitor asked for: a new town (with the
    university it is home to), a new feature or a bug fix. Admins triage these
    in /admin/suggestions; the person sees the status of their own on /suggest
    (towns) and /feedback (features and bugs).

    `kind` is one of app.services.suggestions.SUGGESTION_KINDS and `status` one
    of SUGGESTION_STATUSES — validated there, never an arbitrary string write.
    """

    __tablename__ = "suggestions"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Kept when the account is deleted (the idea is still useful), but no
    # longer tied to anyone. Also empty for feature ideas and bug reports
    # sent from /feedback by someone who is not signed in.
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None
    )
    kind: Mapped[str] = mapped_column(String(16), index=True)
    # Town suggestions: the town and its state/region and university.
    # Feature suggestions and bug reports: a one-line summary in `title`.
    title: Mapped[str] = mapped_column(String(200))
    region: Mapped[str | None] = mapped_column(String(100), default=None)
    university: Mapped[str | None] = mapped_column(String(200), default=None)
    details: Mapped[str | None] = mapped_column(Text, default=None)
    # Optional reply address left by a visitor who was not signed in.
    contact_email: Mapped[str | None] = mapped_column(String(320), default=None)
    status: Mapped[str] = mapped_column(String(16), default="new", index=True)
    # The single notes box admins used before notes had their own table.
    # Copied into suggestion_notes by migration 628a79c07ccd and no longer
    # written; kept so nothing stored is lost.
    admin_notes: Mapped[str | None] = mapped_column(Text, default=None)
    # An admin's judgement that this asks for the same thing as another
    # suggestion. Set only by hand: possible matches are suggested, never
    # linked automatically. Cleared if the other one is deleted.
    duplicate_of_id: Mapped[int | None] = mapped_column(
        ForeignKey("suggestions.id", ondelete="SET NULL"), index=True, default=None
    )
    # For a town suggestion: the Bulletin town it became, once it is added.
    city_id: Mapped[int | None] = mapped_column(
        ForeignKey("cities.id", ondelete="SET NULL"), index=True, default=None
    )
    # Sent by the test account (copied from User.is_test_account when it is
    # sent). Stored and validated like any other; only hidden from the normal
    # admin list and sent without a notification.
    is_test: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), index=True
    )
    # Bug reports: the Bulletin page or event it happened on, kept as a path
    # on this site (never another site's address), and what the person
    # expected to happen instead.
    page_url: Mapped[str | None] = mapped_column(String(500), default=None)
    expected: Mapped[str | None] = mapped_column(Text, default=None)
    # Town suggestions: the town's events website, if the person knows it.
    # Checked against the same URL-safety rules as a source, and only ever
    # shown to admins as a link: it is never fetched or turned into a source
    # automatically.
    source_url: Mapped[str | None] = mapped_column(String(500), default=None)
    # An optional answer from the team that the person sees beside the status
    # of their suggestion when signed in. Unlike the internal notes it is
    # public to them. No email is sent when it is written.
    public_reply: Mapped[str | None] = mapped_column(Text, default=None)
    public_reply_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped["User | None"] = relationship()
    duplicate_of: Mapped["Suggestion | None"] = relationship(
        remote_side="Suggestion.id", foreign_keys=[duplicate_of_id]
    )
    city: Mapped["City | None"] = relationship()
    notes: Mapped[list["SuggestionNote"]] = relationship(
        back_populates="suggestion",
        cascade="all, delete-orphan",
        order_by="(SuggestionNote.created_at.desc(), SuggestionNote.id.desc())",
    )


class SuggestionNote(Base):
    """An internal note on a suggestion. Only admins holding reports.view
    ever see these; they are never shown to the person who sent it. Notes are
    only added, never edited, so each keeps who wrote it and when."""

    __tablename__ = "suggestion_notes"

    id: Mapped[int] = mapped_column(primary_key=True)
    suggestion_id: Mapped[int] = mapped_column(
        ForeignKey("suggestions.id", ondelete="CASCADE"), index=True
    )
    # Empty for notes carried over from the old notes box (who wrote those was
    # never recorded) and for notes whose author's account was deleted.
    author_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    suggestion: Mapped[Suggestion] = relationship(back_populates="notes")
    author: Mapped["User | None"] = relationship()


class AnonymousFeedbackDay(Base):
    """How many feature ideas and bug reports visitors who were not signed in
    sent on one UTC day: the counter behind the daily ceiling on anonymous
    feedback (app.services.suggestions.ANONYMOUS_DAILY_LIMIT).

    One row per day. A message claims a slot with a single conditional UPDATE
    (count = count + 1 WHERE count < limit) in the same transaction as the
    message itself, so concurrent requests on any worker can never push the
    count past the limit, and a message that fails to save gives its slot back.
    """

    __tablename__ = "anonymous_feedback_days"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)


class AnonymousAddressDay(Base):
    """How many messages one visitor address sent without signing in on one
    UTC day: the per-address limit beside the site-wide anonymous ceiling.

    The address is never stored: `address_hash` is a hash of it with that
    day's random salt (the visitor log's, deleted when the day ends), so it
    can't be turned back into an address afterwards. Claimed the same way as
    AnonymousFeedbackDay, with one conditional UPDATE in the message's own
    transaction. Only used when the visitor's address can be trusted
    (TRUSTED_PROXY_HOPS, app.services.client_ip).
    """

    __tablename__ = "anonymous_address_days"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    address_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
