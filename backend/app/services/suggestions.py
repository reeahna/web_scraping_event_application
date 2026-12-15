"""Visitor suggestions: new towns (with their university), new features and
bug reports.

Anyone, signed in or not, can suggest a town from /suggest and send feature
ideas and bug reports from /feedback ("New features / bug fixes"). Messages
from visitors who are not signed in pass one shared spam guard (a hidden
honeypot field, a site-wide daily ceiling and, when the visitor's address can
be trusted, a per-address daily limit). Admins holding reports.view see them in
/admin/suggestions and those holding reports.manage change their status and
can write a public reply that a signed-in sender sees beside the status. No
email is sent for anything here, and nothing creates a town, university or
source on its own.

Each suggestion has its own admin page (/admin/suggestions/{id}) with
timestamped internal notes, its status history (read from the audit log),
possible duplicates and, for towns, the Bulletin town it became. Possible
duplicates are only ever suggested: nothing here merges, deletes or rejects a
suggestion on its own.
"""

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from sqlalchemy import delete, func, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.core.url_safety import UnsafeURLError, validate_public_url
from app.models.audit_log import AuditLog
from app.models.base import utcnow
from app.models.city import City
from app.models.suggestion import (
    AnonymousAddressDay,
    AnonymousFeedbackDay,
    Suggestion,
    SuggestionNote,
)
from app.models.user import User
from app.services.home_town import state_abbreviation
from app.services.notifications import build_dedup_fingerprint, notify
from app.services.rbac import users_with_permission

KIND_TOWN = "town"
KIND_FEATURE = "feature"
KIND_BUG = "bug"
SUGGESTION_KINDS: tuple[str, ...] = (KIND_TOWN, KIND_FEATURE, KIND_BUG)
# The kinds sent from the "New features / bug fixes" page.
FEEDBACK_KINDS: tuple[str, ...] = (KIND_FEATURE, KIND_BUG)

KIND_LABELS: dict[str, str] = {
    KIND_TOWN: "Town",
    KIND_FEATURE: "Feature",
    KIND_BUG: "Bug",
}

STATUS_NEEDS_INFO = "needs_info"
SUGGESTION_STATUSES: dict[str, str] = {
    "new": "New",
    STATUS_NEEDS_INFO: "Needs more info",
    "planned": "Planned",
    "done": "Added",
    "declined": "Not planned",
}


def status_label(kind: str, status: str) -> str:
    """The status as the person reads it: a bug that was dealt with is
    "Fixed", not "Added"."""
    if kind == KIND_BUG and status == "done":
        return "Fixed"
    return SUGGESTION_STATUSES.get(status, status)


# Still waiting on the team. The admin list shows these unless asked otherwise.
OPEN_STATUSES: tuple[str, ...] = ("new", STATUS_NEEDS_INFO, "planned")
# Admin list filters beyond a single status.
STATUS_FILTER_OPEN = "open"
STATUS_FILTER_ALL = "all"

TITLE_MAX = 200
REGION_MAX = 100
UNIVERSITY_MAX = 200
DETAILS_MAX = 2000
NOTES_MAX = 2000
EMAIL_MAX = 320
URL_MAX = 500
EXPECTED_MAX = 2000
PUBLIC_REPLY_MAX = 2000

# Per person, per rolling day. Counted in the database so it holds across
# every web worker, unlike the in-process rate limiter.
DAILY_LIMIT = 10
# Every message from visitors who are not signed in, together, per UTC day.
# Claimed atomically in the database (claim_anonymous_slot), so it holds across
# every worker and concurrent request.
ANONYMOUS_DAILY_LIMIT = 50
# And from any one visitor address, per UTC day. Only applied when the address
# can be trusted (app.services.client_ip, TRUSTED_PROXY_HOPS); until then the
# app would see one proxy address for everyone, so the limit is skipped rather
# than shared by unrelated visitors.
ANONYMOUS_PER_ADDRESS_DAILY_LIMIT = 5

# Deliberately loose: something@something.something with no spaces. The
# address is only shown to admins so they can reply; it is never mailed to
# automatically, so a typo costs nothing but a reply.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class SuggestionLimitError(Exception):
    pass


@dataclass
class SuggestionInput:
    kind: str
    title: str = ""
    region: str = ""
    university: str = ""
    details: str = ""
    contact_email: str = ""
    page_url: str = ""
    expected: str = ""
    source_url: str = ""
    errors: dict[str, str] = field(default_factory=dict)

    @property
    def is_valid(self) -> bool:
        return not self.errors


def _clean(value: str | None) -> str:
    return " ".join((value or "").split())


def _site_path(value: str, site_url: str | None) -> str | None:
    """A link to a page on this site, as its path (with any query), or None
    when it points anywhere else or can't be read. Accepts a bare path
    ("/city/ames") or a full address on the site's own host. Whichever way it
    came in, what is returned always starts with exactly one "/" and has no
    backslash, whitespace or control character, so it can never be read as an
    address on another host."""
    value = value.strip()
    try:
        if value.startswith("/"):
            parsed = urlsplit(value)
            if parsed.scheme or parsed.netloc:
                return None
        else:
            if "://" not in value:
                value = "https://" + value
            parsed = urlsplit(value)
            own = urlsplit(site_url or "")
            host = (parsed.hostname or "").lower().removeprefix("www.")
            own_host = (own.hostname or "").lower().removeprefix("www.")
            if (
                parsed.scheme.lower() not in ("http", "https")
                or not own_host
                or host != own_host
                or parsed.username
                or parsed.password
            ):
                return None
            _ = parsed.port  # an invalid port raises ValueError
    except ValueError:
        return None
    path = parsed.path or "/"
    result = path + (f"?{parsed.query}" if parsed.query else "")
    if (
        not result.startswith("/")
        or result.startswith("//")
        or "\\" in result
        or any(ch.isspace() or not ch.isprintable() for ch in result)
    ):
        return None
    return result


def parse_suggestion(
    *,
    kind: str,
    title: str,
    region: str,
    university: str,
    details: str,
    contact_email: str = "",
    page_url: str = "",
    expected: str = "",
    source_url: str = "",
    site_url: str | None = None,
) -> SuggestionInput:
    kind = kind if kind in SUGGESTION_KINDS else KIND_TOWN
    data = SuggestionInput(
        kind=kind,
        title=_clean(title),
        region=_clean(region),
        university=_clean(university),
        # Keep the person's line breaks in free text; only trim the ends.
        details=(details or "").strip(),
        contact_email=(contact_email or "").strip().lower(),
        page_url=(page_url or "").strip(),
        expected=(expected or "").strip(),
        source_url=(source_url or "").strip(),
    )
    errors = data.errors
    if data.contact_email and (
        len(data.contact_email) > EMAIL_MAX or not _EMAIL_RE.match(data.contact_email)
    ):
        errors["contact_email"] = "Enter an email address like name@example.com, or leave it blank."
    if kind == KIND_TOWN:
        if not data.title:
            errors["title"] = "Enter the town or city."
        if not data.university:
            errors["university"] = "Enter the college or university there."
        data.page_url = data.expected = ""
        if data.source_url:
            # Checked like a source address, but never fetched here or later.
            if "://" not in data.source_url:
                data.source_url = "https://" + data.source_url
            try:
                validate_public_url(data.source_url)
            except UnsafeURLError:
                errors["source_url"] = (
                    "Enter the website's address, like https://example.com/events, "
                    "or leave it blank."
                )
            else:
                if len(data.source_url) > URL_MAX:
                    errors["source_url"] = f"Keep this under {URL_MAX} characters."
    elif kind == KIND_BUG:
        data.region = ""
        data.university = ""
        data.source_url = ""
        if not data.title:
            errors["title"] = "Say in a few words what went wrong."
        if not data.details:
            errors["details"] = "Tell us what happened."
        if data.page_url:
            path = _site_path(data.page_url, site_url)
            if path is None:
                errors["page_url"] = (
                    "Paste the address of the page on this site, or leave it blank."
                )
            elif len(path) > URL_MAX:
                errors["page_url"] = f"Keep this under {URL_MAX} characters."
            else:
                data.page_url = path
    else:
        data.region = ""
        data.university = ""
        data.page_url = data.expected = data.source_url = ""
        if not data.title:
            errors["title"] = "Give your idea a short title."
        if not data.details:
            errors["details"] = "Tell us a little about how it would help you."
    for name, limit in (
        ("title", TITLE_MAX),
        ("region", REGION_MAX),
        ("university", UNIVERSITY_MAX),
        ("details", DETAILS_MAX),
        ("expected", EXPECTED_MAX),
    ):
        if len(getattr(data, name)) > limit and name not in errors:
            errors[name] = f"Keep this under {limit} characters."
    return data


def submitted_today(db: Session, user_id: int) -> int:
    """This person's messages in the last day."""
    since = utcnow() - timedelta(days=1)
    return (
        db.query(func.count(Suggestion.id))
        .filter(Suggestion.user_id == user_id, Suggestion.created_at >= since)
        .scalar()
        or 0
    )


def claim_anonymous_slot(db: Session, *, limit: int | None = None) -> bool:
    """Take one of today's anonymous-feedback slots, or say there are none
    left. Runs inside the caller's transaction and does not commit: the slot is
    kept only if the caller commits, so a message that fails to save gives it
    back.

    Two statements, each atomic on its own:
    1. Make sure today's row exists (INSERT ... ON CONFLICT DO NOTHING), so
       concurrent first messages of the day never collide on the key.
    2. UPDATE ... SET count = count + 1 WHERE count < limit. The database locks
       the row for the update and checks the condition against the latest
       committed count (PostgreSQL re-reads it after waiting for the lock;
       SQLite lets one writer in at a time), so however many requests race,
       at most `limit` of them see a row updated.
    """
    limit = ANONYMOUS_DAILY_LIMIT if limit is None else limit
    if limit <= 0:
        return False
    day = utcnow().date()
    dialect = db.get_bind().dialect.name
    insert = pg_insert if dialect == "postgresql" else sqlite_insert
    if dialect not in ("postgresql", "sqlite"):
        raise RuntimeError(f"claim_anonymous_slot does not support {dialect}")
    db.execute(
        insert(AnonymousFeedbackDay)
        .values(day=day, count=0)
        .on_conflict_do_nothing(index_elements=["day"])
    )
    claimed = db.execute(
        update(AnonymousFeedbackDay)
        .where(AnonymousFeedbackDay.day == day, AnonymousFeedbackDay.count < limit)
        .values(count=AnonymousFeedbackDay.count + 1)
        .execution_options(synchronize_session=False)
    )
    return claimed.rowcount == 1


def address_key(address: str, day) -> str:
    """The stored form of a visitor address: a hash with that day's random
    salt, which is deleted when the day ends."""
    from app.services.site_visits import daily_salt

    return hashlib.sha256(f"{daily_salt(day)}|anon|{address}".encode()).hexdigest()


def claim_address_slot(
    db: Session, key: str, day, *, limit: int | None = None
) -> bool:
    """Take one of the day's slots for one visitor address (`key`, from
    address_key), or say there are none left. Like claim_anonymous_slot:
    atomic, inside the caller's transaction, kept only if the caller commits."""
    limit = ANONYMOUS_PER_ADDRESS_DAILY_LIMIT if limit is None else limit
    if limit <= 0:
        return False
    dialect = db.get_bind().dialect.name
    if dialect not in ("postgresql", "sqlite"):
        raise RuntimeError(f"claim_address_slot does not support {dialect}")
    insert = pg_insert if dialect == "postgresql" else sqlite_insert
    db.execute(
        insert(AnonymousAddressDay)
        .values(day=day, address_hash=key, count=0)
        .on_conflict_do_nothing(index_elements=["day", "address_hash"])
    )
    claimed = db.execute(
        update(AnonymousAddressDay)
        .where(
            AnonymousAddressDay.day == day,
            AnonymousAddressDay.address_hash == key,
            AnonymousAddressDay.count < limit,
        )
        .values(count=AnonymousAddressDay.count + 1)
        .execution_options(synchronize_session=False)
    )
    return claimed.rowcount == 1


def claim_anonymous_submission(db: Session, address: str | None) -> bool:
    """The shared spam guard for /feedback and /suggest, after the honeypot:
    one slot under the site-wide daily ceiling and, when the visitor's address
    is known, one under its own daily limit. Nothing is committed here; if
    either is refused the caller rolls back, giving back any slot taken."""
    day = utcnow().date()
    # Hashed before any write: the salt may be read (or made) in a session of
    # its own, which must not wait behind this transaction's locks.
    key = address_key(address, day) if address else None
    prune_address_days(db, day)
    if not claim_anonymous_slot(db):
        return False
    return key is None or claim_address_slot(db, key, day)


def prune_address_days(db: Session, today) -> int:
    """Retention for the per-address counters: only today's rows are kept.
    Earlier days' hashes can no longer be recomputed (their salt is gone) and
    are no use to any limit, so they are deleted on the next anonymous
    message. Runs in the caller's transaction."""
    result = db.execute(
        delete(AnonymousAddressDay)
        .where(AnonymousAddressDay.day < today)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount or 0


def create_suggestion(
    db: Session,
    user: User | None,
    data: SuggestionInput,
    *,
    correlation_id: str | None = None,
    address: str | None = None,
) -> Suggestion:
    """Save a suggestion. `user` is None for someone who is not signed in;
    their message passes the shared anonymous guard, using `address` (the
    visitor's trusted IP, or None when it can't be known) for the
    per-address limit."""
    if user is None:
        # The slots and the message commit together below.
        if not claim_anonymous_submission(db, address):
            db.rollback()
            raise SuggestionLimitError
    elif submitted_today(db, user.id) >= DAILY_LIMIT:
        raise SuggestionLimitError
    suggestion = Suggestion(
        user_id=user.id if user else None,
        kind=data.kind,
        title=data.title,
        region=data.region or None,
        university=data.university or None,
        details=data.details or None,
        page_url=data.page_url or None,
        expected=data.expected or None,
        source_url=data.source_url or None,
        # Only kept for visitors without an account; an account has its own.
        contact_email=(data.contact_email or None) if user is None else None,
        # Same checks and storage as anyone's; only how it is classified,
        # notified and listed differs (app.services.test_user). Anonymous
        # messages are never test ones.
        is_test=bool(user is not None and user.is_test_account),
    )
    db.add(suggestion)
    db.commit()
    db.refresh(suggestion)
    if suggestion.is_test:
        return suggestion

    if data.kind == KIND_TOWN:
        what = f"New town suggested: {suggestion.title}"
        message = f"{suggestion.title} ({suggestion.university})"
    elif data.kind == KIND_BUG:
        what = "New bug reported"
        message = suggestion.title
    else:
        what = "New feature suggested"
        message = suggestion.title
    notify(
        db,
        notification_type="suggestion_submitted",
        severity="info",
        title=what[:255],
        message=message[:1000],
        recipients=users_with_permission(db, "reports.manage"),
        dedup_fingerprint=build_dedup_fingerprint("suggestion", str(suggestion.id)),
        related_resource_type="suggestion",
        related_resource_id=suggestion.id,
        action_url=f"/admin/suggestions/{suggestion.id}",
        correlation_id=correlation_id,
    )
    return suggestion


def list_for_user(
    db: Session,
    user_id: int,
    *,
    kinds: tuple[str, ...] | None = None,
    limit: int = 50,
) -> list[Suggestion]:
    query = db.query(Suggestion).filter(Suggestion.user_id == user_id)
    if kinds is not None:
        query = query.filter(Suggestion.kind.in_(kinds))
    return (
        query
        .order_by(Suggestion.created_at.desc(), Suggestion.id.desc())
        .limit(limit)
        .all()
    )


def list_suggestions(
    db: Session,
    *,
    kind: str | None = None,
    status: str | None = None,
    include_test: bool = False,
    page: int = 1,
    per_page: int = 25,
) -> tuple[list[Suggestion], int]:
    """Admin list. `status` is one status, "all", or anything else (including
    nothing) for the open ones: New, Needs more info and Planned. Test-account
    submissions are left out unless `include_test` ("Show test submissions")."""
    query = db.query(Suggestion)
    if not include_test:
        query = query.filter(Suggestion.is_test.is_(False))
    if kind in SUGGESTION_KINDS:
        query = query.filter(Suggestion.kind == kind)
    if status in SUGGESTION_STATUSES:
        query = query.filter(Suggestion.status == status)
    elif status != STATUS_FILTER_ALL:
        query = query.filter(Suggestion.status.in_(OPEN_STATUSES))
    total = query.count()
    page = max(page, 1)
    rows = (
        query.order_by(Suggestion.created_at.desc(), Suggestion.id.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )
    return rows, total


def set_status(db: Session, suggestion: Suggestion, status: str) -> None:
    if status not in SUGGESTION_STATUSES:
        raise ValueError(status)
    suggestion.status = status
    suggestion.updated_at = utcnow()
    db.commit()


class ReviewError(ValueError):
    """A review action that can't be done, with a message for the admin."""


def set_public_reply(db: Session, suggestion: Suggestion, text: str) -> None:
    """Set or clear (empty text) the reply the sender sees. Sends nothing."""
    text = (text or "").strip()
    if len(text) > PUBLIC_REPLY_MAX:
        raise ReviewError(f"Keep the public response under {PUBLIC_REPLY_MAX} characters.")
    now = utcnow()
    suggestion.public_reply = text or None
    suggestion.public_reply_at = now if text else None
    suggestion.updated_at = now
    db.commit()


def add_note(db: Session, suggestion: Suggestion, author: User, body: str) -> SuggestionNote:
    text = (body or "").strip()
    if not text:
        raise ReviewError("Write the note first.")
    if len(text) > NOTES_MAX:
        raise ReviewError(f"Keep a note under {NOTES_MAX} characters.")
    note = SuggestionNote(suggestion_id=suggestion.id, author_id=author.id, body=text)
    db.add(note)
    suggestion.updated_at = utcnow()
    db.commit()
    db.refresh(note)
    return note


def set_duplicate(db: Session, suggestion: Suggestion, original: Suggestion | None) -> None:
    """Mark `suggestion` as repeating `original`, or clear the mark with None.
    Its status is left alone: marking a duplicate never declines it."""
    if original is not None:
        if original.id == suggestion.id:
            raise ReviewError("A suggestion can't be a duplicate of itself.")
        # Walk the original's own chain so two suggestions never point at
        # each other, however long the chain.
        seen: set[int] = set()
        step: Suggestion | None = original
        while step is not None and step.id not in seen:
            if step.id == suggestion.id:
                raise ReviewError(
                    f"#{original.id} is already marked as a duplicate of this one."
                )
            seen.add(step.id)
            step = step.duplicate_of
    suggestion.duplicate_of_id = original.id if original else None
    suggestion.updated_at = utcnow()
    db.commit()


def link_city(db: Session, suggestion: Suggestion, city: City | None) -> None:
    """Record the Bulletin town a town suggestion became, or clear it."""
    if suggestion.kind != KIND_TOWN:
        raise ReviewError("Only town suggestions can be linked to a town.")
    suggestion.city_id = city.id if city else None
    suggestion.updated_at = utcnow()
    db.commit()


def _same_text(a: str | None, b: str | None) -> bool:
    return " ".join((a or "").casefold().split()) == " ".join((b or "").casefold().split())


def _same_state(a: str | None, b: str | None) -> bool:
    """Equal states, "Indiana" and "IN" alike. A missing state matches any,
    since many people leave it out."""
    if not (a or "").strip() or not (b or "").strip():
        return True
    return state_abbreviation(a).casefold() == state_abbreviation(b).casefold()


def possible_duplicates(
    db: Session, suggestion: Suggestion, *, limit: int = 10
) -> list[Suggestion]:
    """Other suggestions that look like the same request: the same kind and
    title (ignoring case and spacing) and, for towns, the same state. Only a
    hint for the admin; nothing is linked or changed."""
    title = " ".join(suggestion.title.split())
    candidates = (
        db.query(Suggestion)
        .filter(
            Suggestion.id != suggestion.id,
            Suggestion.kind == suggestion.kind,
            # Test-account submissions are only matched with each other.
            Suggestion.is_test.is_(bool(suggestion.is_test)),
            func.lower(Suggestion.title) == title.lower(),
        )
        .order_by(Suggestion.created_at.asc(), Suggestion.id.asc())
        .limit(limit * 3)
        .all()
    )
    matches = [
        other
        for other in candidates
        if _same_text(other.title, suggestion.title)
        and (suggestion.kind != KIND_TOWN or _same_state(other.region, suggestion.region))
    ]
    return matches[:limit]


def matching_towns(db: Session, suggestion: Suggestion, *, limit: int = 5) -> list[City]:
    """Bulletin towns with the suggested town's name and state: it may already
    be covered. Only for town suggestions."""
    if suggestion.kind != KIND_TOWN:
        return []
    title = " ".join(suggestion.title.split())
    towns = (
        db.query(City)
        .filter(func.lower(City.name) == title.lower())
        .order_by(City.name)
        .limit(limit * 3)
        .all()
    )
    return [
        town
        for town in towns
        if _same_text(town.name, suggestion.title)
        and _same_state(town.state_or_region, suggestion.region)
    ][:limit]


def repeated_by(db: Session, suggestion: Suggestion) -> list[Suggestion]:
    """Suggestions an admin marked as duplicates of this one."""
    return (
        db.query(Suggestion)
        .filter(Suggestion.duplicate_of_id == suggestion.id)
        .order_by(Suggestion.created_at.asc(), Suggestion.id.asc())
        .all()
    )


@dataclass
class HistoryEntry:
    at: datetime
    who: str
    what: str


AUDIT_STATUS = "suggestion_updated"
AUDIT_NOTE = "suggestion_note_added"
AUDIT_DUPLICATE = "suggestion_duplicate_set"
AUDIT_TOWN = "suggestion_town_linked"
AUDIT_PUBLIC_REPLY = "suggestion_public_reply_set"


def _loads(value: str | None) -> dict:
    try:
        data = json.loads(value) if value else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def history(db: Session, suggestion: Suggestion) -> list[HistoryEntry]:
    """What admins did to this suggestion, newest first, from the audit log
    (the same rows the admin Audit page shows). Notes are listed on their own,
    so only the fact that one was added appears here."""
    rows = (
        db.query(AuditLog)
        .filter(AuditLog.entity_type == "suggestion", AuditLog.entity_id == suggestion.id)
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .all()
    )
    entries: list[HistoryEntry] = []
    for row in rows:
        who = (row.user.full_name or row.user.email) if row.user else "Someone"
        before, after = _loads(row.before_state), _loads(row.after_state)
        if row.action == AUDIT_STATUS:
            old, new = before.get("status"), after.get("status")
            if old != new and new:
                what = (
                    f"Status: {status_label(suggestion.kind, old or '')} to "
                    f"{status_label(suggestion.kind, new)}"
                )
            elif before.get("admin_notes") != after.get("admin_notes"):
                what = "Edited the old notes box"
            else:
                continue
        elif row.action == AUDIT_NOTE:
            what = "Added an internal note"
        elif row.action == AUDIT_DUPLICATE:
            new = after.get("duplicate_of_id")
            what = f"Marked as a duplicate of #{new}" if new else "Cleared the duplicate mark"
        elif row.action == AUDIT_TOWN:
            new = after.get("city_id")
            town = db.get(City, new) if isinstance(new, int) else None
            if town is not None:
                what = f"Linked to the town {town.name}"
            else:
                what = f"Linked to town #{new}" if new else "Cleared the town link"
        elif row.action == AUDIT_PUBLIC_REPLY:
            what = (
                "Wrote the public response"
                if after.get("public_reply")
                else "Removed the public response"
            )
        else:
            what = row.action.replace("_", " ")
        entries.append(HistoryEntry(at=row.created_at, who=who, what=what))
    return entries
