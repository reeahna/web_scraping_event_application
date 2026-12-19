"""The one reusable public-visibility predicate every public route goes
through (_base_public_query) — a hidden event can never be reachable via one
public path (listing) but not another (detail): get_public_event returning
None *is* the "not visible" answer, with no separate check needed.

"Today" is each town's own calendar date. Event dates and times are stored as
the event's local wall clock, so they are compared with the date in the
event's town (City.timezone), never with UTC's: at 8 PM in Bloomington UTC is
already on tomorrow, and comparing with it hid tonight's events and filled
"Today" with tomorrow's. A town page passes its town's date (town_today); a
listing across towns passes a LocalDates, which the queries turn into a
per-town date (a CASE on City.timezone).

Ended events: "today" also carries the instant it was taken at (LocalDay.moment,
LocalDates.moment), and on an event's last day it stops being public once its
end time has passed on the event's own clock (see _not_ended and
event_has_ended). That clock is Event.timezone, the zone the event's times were
stored in (a source's own setting, else its town's), falling back to the
town's when the event has none. Only a
reliable end time counts: none, midnight (which several sources give when they
have no time at all) and an end at or before the start on the same day all
mean "unknown", and the event stays up until local midnight after its last
day. No duration is ever assumed. A same-day end before the start (10 PM to
2 AM) ends on the next morning. An event with no real zone (a town still on
the UTC default) has no clock to go by, so it keeps the whole-day rule.
Ended events are only hidden: nothing is deleted, archived or deactivated
here.

Occurrence-aware (Phase 12): a recurrence parent is never shown publicly — only
its concrete expanded occurrences (or a plain single event) appear — so a
series never renders as a parent card duplicating its occurrence cards.

Listed once: the same event is often listed by several sources (a theatre's
own site, the visitors' bureau and the local radio station), each under its
own URL, so their fingerprints never match. Listings, counts, the map and the
sitemap show one copy of a title on a date in a city (see
_without_repeat_listings). The other copies stay reachable at their own
detail URL and under their own source's filter.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import Date, Time, and_, case, exists, func, literal, not_, or_, select, true
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql.expression import FunctionElement
from sqlalchemy.types import Integer

from app.config import get_settings
from app.core.onboarding import FAILING
from app.core.search import LIKE_ESCAPE, contains_pattern
from app.core.timezones import is_unset_zone, local_date, zone_info
from app.models.city import City
from app.models.event import Event
from app.models.website import Website

PUBLIC_EVENTS_PER_PAGE = 12
# A hard cap on how many points a single map response may contain, so a broad
# filter can never build an unbounded payload.
MAX_MAP_POINTS = 2000


def _utcnow() -> datetime:
    """The current instant (one place, so tests can set the clock)."""
    return datetime.now(UTC)


def current_public_date() -> date:
    """The date in the configured application timezone (UTC by default). Only
    for places with no town to go by; public queries take town_today() or
    local_today() instead."""
    settings = get_settings()
    return local_date(settings.app_timezone, _utcnow())


class LocalDay(date):
    """A town's date that also knows the instant it was taken at (`moment`),
    so an event can leave the listing once its end time passes on its own
    clock. Date arithmetic on a LocalDay gives one without a moment: only
    "now" has one."""

    moment: datetime | None

    def __new__(cls, year: int, month: int, day: int, moment: datetime | None = None):
        instance = super().__new__(cls, year, month, day)
        instance.moment = moment
        return instance


def _local_clock(zone: str | None, moment: datetime) -> time | None:
    """The wall-clock time in `zone` at `moment`, to the second; None for a
    town still on the UTC default, whose stored times are not in UTC."""
    if is_unset_zone(zone):
        return None
    return moment.astimezone(zone_info(zone)).time().replace(microsecond=0, tzinfo=None)


def town_today(city: City | None, now: datetime | None = None) -> date:
    """Today's date in this town (a LocalDay that knows the current instant)."""
    if city is None:
        return current_public_date()
    moment = now or _utcnow()
    day = local_date(city.timezone, moment)
    return LocalDay(day.year, day.month, day.day, moment)


@dataclass(frozen=True)
class LocalDates:
    """A calendar date per town timezone, for queries across towns: "today"
    (or a weekend's Saturday) is not the same date everywhere at once.

    `by_zone` maps each timezone value as stored (City.timezone and
    Event.timezone) to its date; `default` (the application timezone's date)
    serves any other zone. `clocks` maps each real zone to its wall-clock time
    at `moment` (only "now" has these; a zone without a clock keeps the
    whole-day rule)."""

    by_zone: dict[str, date]
    default: date
    clocks: dict[str, time] = field(default_factory=dict)
    moment: datetime | None = None

    def for_zone(self, zone: str | None) -> date:
        return self.by_zone.get(zone or "", self.default)

    def clock_for_zone(self, zone: str | None) -> time | None:
        return self.clocks.get(zone or "")

    def shifted(self, days: int) -> LocalDates:
        return LocalDates(
            {zone: day + timedelta(days=days) for zone, day in self.by_zone.items()},
            self.default + timedelta(days=days),
        )

    def map(self, fn) -> LocalDates:
        return LocalDates({zone: fn(day) for zone, day in self.by_zone.items()}, fn(self.default))

    def isoformat(self) -> str:
        return self.default.isoformat()

    def sql(self, zone_column):
        """This date for each row, by the row's town timezone."""
        if not self.by_zone:
            return literal(self.default, Date)
        return case(
            {zone: literal(day, Date) for zone, day in sorted(self.by_zone.items())},
            value=zone_column,
            else_=literal(self.default, Date),
        )

    def clock_sql(self, zone_column):
        """Each row's town clock, NULL where there is none."""
        if not self.clocks:
            return None
        return case(
            {zone: literal(clock, Time) for zone, clock in sorted(self.clocks.items())},
            value=zone_column,
            else_=literal(None, Time),
        )


def local_today(db: Session, now: datetime | None = None) -> LocalDates:
    """Today's date in every town's timezone at the same instant."""
    moment = now or _utcnow()
    zones = {zone for (zone,) in db.query(City.timezone).distinct() if zone}
    zones |= {zone for (zone,) in db.query(Event.timezone).distinct() if zone}
    clocks = {zone: _local_clock(zone, moment) for zone in zones}
    return LocalDates(
        {zone: local_date(zone, moment) for zone in zones},
        local_date(get_settings().app_timezone, moment),
        {zone: clock for zone, clock in clocks.items() if clock is not None},
        moment,
    )


def _with_clocks(db: Session, today: DateBound) -> DateBound:
    """A town's LocalDay as a LocalDates at the same instant, so visibility can
    use each event's own zone. For the town's own zone the date is the same."""
    if isinstance(today, LocalDay) and today.moment is not None:
        return local_today(db, today.moment)
    return today


DateBound = date | LocalDates


def today_for_event(today: DateBound, event: Event) -> date:
    """`today` as the calendar date in this event's town."""
    if isinstance(today, LocalDates):
        city = getattr(event, "city", None)
        return today.for_zone(city.timezone if city is not None else None)
    return today


def _moment(today: DateBound) -> datetime | None:
    return getattr(today, "moment", None)


def event_clock_zone(event: Event, moment: datetime) -> str | None:
    """The zone an event's stored times are in: its own when that is a real
    zone, else its town's."""
    if _local_clock(event.timezone, moment) is not None:
        return event.timezone
    city = getattr(event, "city", None)
    return city.timezone if city is not None else None


def _bound(value: DateBound, zone_column=None):
    """A date bound as SQL: a plain date as itself, a LocalDates per row."""
    if isinstance(value, LocalDates):
        return value.sql(City.timezone if zone_column is None else zone_column)
    if isinstance(value, date):
        # A LocalDay binds as the plain date it is.
        return date(value.year, value.month, value.day)
    return value


def _clock_zone(event, today: LocalDates):
    """Each row's clock zone as SQL: Event.timezone when it has a clock,
    else City.timezone (see event_clock_zone)."""
    if not today.clocks:
        return City.timezone
    return case(
        (event.timezone.in_(sorted(today.clocks)), event.timezone), else_=City.timezone
    )


def _real_time(column):
    """A clock time a source actually gave (midnight often stands for none)."""
    return and_(column.isnot(None), column != time(0, 0))


def _not_ended(event, *, today: DateBound) -> object:
    """An event is public until its last day is over in its own town, or,
    when it has a reliable end time, until that time on its last day.

    The last day is end_date, else start_date. A reliable end time is a real
    clock time that, on a single-day event, comes after a real start time.
    A same-day end before the start (a 10 PM to 2 AM show with no end date)
    ends on the morning after its date. Times are read on the event's own
    clock (_clock_zone). Without a clock (a plain date, or an event with no
    real zone) this is the whole-day rule alone."""
    last_day = func.coalesce(event.end_date, event.start_date)
    if not isinstance(today, LocalDates) or not today.clocks:
        return last_day >= _bound(today)
    zone = _clock_zone(event, today)
    day = today.sql(zone)
    clock = today.clock_sql(zone)
    single_day = or_(event.end_date.is_(None), event.end_date == event.start_date)
    times_known = and_(_real_time(event.start_time), _real_time(event.end_time))
    reliable_end = and_(
        _real_time(event.end_time),
        or_(not_(single_day), not_(_real_time(event.start_time)),
            event.end_time > event.start_time),
    )
    overnight = and_(single_day, times_known, event.end_time < event.start_time)
    return or_(
        last_day > day,
        and_(
            last_day == day,
            or_(clock.is_(None), not_(reliable_end), event.end_time > clock),
        ),
        # Last night's 10 PM to 2 AM show is still on until 2 AM.
        and_(
            overnight,
            event.start_date == today.shifted(-1).sql(zone),
            clock.isnot(None),
            event.end_time > clock,
        ),
    )


def _not_started(event, *, today: DateBound) -> object:
    """The "Not started yet" filter: events that have not begun in their own
    town. It runs on top of _not_ended, so ended events are already gone.

    Kept: anything starting after today; today's events with a real start
    time later than the town's clock now; today's events with no known start
    time (midnight counts as none), since we cannot tell whether they have
    begun, unless they are marked all day. Left out: today's all-day events,
    events already under way (including last night's overnight show and a
    multi-day event that began before today) and anything without a start
    date. Times are read on the event's own clock, as in _not_ended. Without
    a clock (a plain date) a timed event today is kept, for the same reason
    as an untimed one."""
    if isinstance(today, LocalDates) and today.clocks:
        zone = _clock_zone(event, today)
        day = today.sql(zone)
        clock = today.clock_sql(zone)
    else:
        day = _bound(today)
        clock = None
    starts_later_today = (
        true()
        if clock is None
        else or_(
            not_(_real_time(event.start_time)),
            clock.is_(None),
            event.start_time > clock,
        )
    )
    return and_(
        event.start_date.isnot(None),
        or_(
            event.start_date > day,
            and_(
                event.start_date == day,
                event.all_day.isnot(True),
                starts_later_today,
            ),
        ),
    )


def _is_real(value: time | None) -> bool:
    return value is not None and value != time(0, 0)


def event_has_ended(event: Event, today: DateBound) -> bool:
    """The Python twin of _not_ended, for pages that sort already-loaded
    events (saved events, the alerts inbox) into current and past."""
    last_day = event.end_date or event.start_date
    if last_day is None:
        return False
    moment = _moment(today)
    clock = None
    if moment is not None:
        zone = event_clock_zone(event, moment)
        clock = _local_clock(zone, moment)
    local = local_date(zone, moment) if clock is not None else today_for_event(today, event)
    single_day = event.end_date is None or event.end_date == event.start_date
    start, end = event.start_time, event.end_time
    if last_day < local:
        overnight = single_day and _is_real(start) and _is_real(end) and end < start
        on_last_night = (
            overnight
            and event.start_date == local - timedelta(days=1)
            and clock is not None
            and end > clock
        )
        return not on_last_night
    if last_day > local or clock is None or not _is_real(end):
        return False
    if single_day and _is_real(start) and end <= start:
        return False
    return end <= clock


def _weekend_from(today: date) -> date:
    weekday = today.weekday()  # Mon=0 .. Sun=6
    if weekday == 5:  # Saturday
        return today
    if weekday == 6:  # Sunday
        return today - timedelta(days=1)
    return today + timedelta(days=(5 - weekday))


def this_weekend(today: DateBound) -> tuple[DateBound, DateBound]:
    """The upcoming (or current) weekend as an inclusive (Saturday, Sunday)
    date range. If today is already Sat/Sun, the current weekend is used.
    For a LocalDates, each town gets its own weekend."""
    if isinstance(today, LocalDates):
        saturday = today.map(_weekend_from)
        return saturday, saturday.shifted(1)
    saturday = _weekend_from(today)
    return saturday, saturday + timedelta(days=1)


def public_source_conditions(website) -> list:
    """The conditions for a source's events to be public at all.

    Source health is not one of them. A source that failed three checks in a
    row moves to FAILING, which pauses its imports and alerts administrators,
    but its events stay public (each still subject to its own rules in
    _visible); visitors see them marked as possibly out of date instead (see
    app.services.event_freshness.stale_source_ids). Only an administrator's
    choice hides a source's events: deactivating it (INACTIVE), archiving it,
    or never approving it.

    Shared by the listing, the town freshness line and source follows, so
    they can never disagree about which sources are public."""
    return [
        or_(website.is_active.is_(True), website.onboarding_status == FAILING),
        website.archived_at.is_(None),
        # `approved_pattern` is a JSON column: SQLAlchemy/SQLite store a
        # Python None there as the JSON literal 'null', not SQL NULL, so
        # `.isnot(None)` would never actually exclude an unapproved row.
        # `active_configuration_version` is a plain Integer set only at
        # approval time (see app.services.website_configuration.approve_configuration)
        # and stays NULL until then, so it's the SQL-safe proxy for "has
        # an approved configuration".
        website.active_configuration_version.isnot(None),
    ]


def source_is_public(website) -> bool:
    """public_source_conditions for one loaded Website row."""
    return (
        website is not None
        and (bool(website.is_active) or website.onboarding_status == FAILING)
        and website.archived_at is None
        and website.active_configuration_version is not None
    )


def _visible(event, website, *, today: DateBound) -> list:
    """The conditions for an event row (and its source row) to be public."""
    return [
        event.is_active.is_(True),
        event.archived_at.is_(None),
        event.duplicate_status != "confirmed_duplicate",
        # Occurrence-aware: a recurrence parent is internal; the public sees
        # only concrete occurrences and single events.
        event.is_recurrence_parent.is_(False),
        *public_source_conditions(website),
        _not_ended(event, today=today),
    ]


def _base_public_query(db: Session, *, today: DateBound):
    today = _with_clocks(db, today)
    return (
        db.query(Event)
        .join(Website, Event.website_id == Website.id)
        .join(City, Event.city_id == City.id)
        .filter(*_visible(Event, Website, today=today), City.is_active.is_(True))
    )


def _time_unknown(column):
    # Several sources give midnight when they have no time at all.
    return or_(column.is_(None), column == time(0, 0))


def _venue_key(event):
    return func.lower(func.trim(func.coalesce(event.corrected_venue, event.venue, "")))


class _days_between(FunctionElement):
    """Whole days from the first date column to the second, on SQLite and
    PostgreSQL alike."""

    type = Integer()
    inherit_cache = True


@compiles(_days_between)
def _days_between_default(element, compiler, **kw):
    start, end = list(element.clauses)
    return f"({compiler.process(end, **kw)} - {compiler.process(start, **kw)})"


@compiles(_days_between, "sqlite")
def _days_between_sqlite(element, compiler, **kw):
    start, end = list(element.clauses)
    return (
        f"CAST(julianday({compiler.process(end, **kw)}) - "
        f"julianday({compiler.process(start, **kw)}) AS INTEGER)"
    )


# A run this long is an exhibition, an installation or a semester-long series;
# camps, festivals and workshop weeks are shorter, and two of their sessions
# can overlap at one venue.
LONG_RUN_DAYS = 14


# Copies of a run published once per open day start a few days apart: a
# gallery closed Monday to Wednesday leaves a four-day gap.
REPUBLISHED_START_GAP_DAYS = 4


def _overlapping_runs(other, event):
    """Copies of one long run: both events run for LONG_RUN_DAYS or more,
    their runs overlap, and they come from the same source with the same start
    time (or none on both) and the same venue (or none on both). Shorter runs,
    different sources, times or venues, or a venue on only one side, keep
    both.

    The two runs must also match one of the two shapes seen on live
    calendars, since a camp or course can run its sessions back to back:

    - the same end date (a weekly club listed "through Apr 24" from each
      meeting: Purdue's "ES@P Open Circuit"), or
    - the same length, starting at most REPUBLISHED_START_GAP_DAYS apart (one
      exhibition published once per open day: "Beyond Gray Walls", Dec 4 to
      Jan 29, Dec 7 to Feb 1, ...).

    Same-length sessions a week apart, or runs that differ in both length
    and end date, keep both."""
    start_gap = _days_between(other.start_date, event.start_date)
    return and_(
        or_(
            other.end_date == event.end_date,
            and_(
                _days_between(other.start_date, other.end_date)
                == _days_between(event.start_date, event.end_date),
                start_gap <= REPUBLISHED_START_GAP_DAYS,
                start_gap >= -REPUBLISHED_START_GAP_DAYS,
            ),
        ),
        other.website_id == event.website_id,
        _days_between(other.start_date, other.end_date) >= LONG_RUN_DAYS,
        _days_between(event.start_date, event.end_date) >= LONG_RUN_DAYS,
        other.start_date <= event.end_date,
        event.start_date <= other.end_date,
        or_(
            other.start_time == event.start_time,
            and_(other.start_time.is_(None), event.start_time.is_(None)),
        ),
        _venue_key(other) == _venue_key(event),
    )


def _without_repeat_listings(query, *, today: DateBound, filters: dict | None = None):
    """Leave out an event when an earlier-added public event has the same title
    (by Event.normalized_title, which ignores case and punctuation) on the same
    day in the same city, at the same time or with no time given on either.

    Two showings of a play on one day at different times both stay; the same
    showing on two sources becomes one card.

    Multi-day listings repeat in another way: some calendars publish an
    exhibition once per open day, each copy with its own run ("Beyond Gray
    Walls", Dec 4 to Jan 29, Dec 7 to Feb 1, ...), and the site showed every
    copy. An event that runs two weeks or more is also left out when an
    earlier-added run of two weeks or more from the same source, with the same
    title, start time and venue (or no venue on both), in the same city,
    overlaps its dates. Shorter runs (camp sessions, festival weeks) are never
    collapsed this way.

    `filters` are the visitor's filters (see _filter_conditions). Only a copy
    that passes them counts as "earlier": otherwise a filter that drops the
    kept copy (excluding its source, say) would hide every copy of the event."""
    other = aliased(Event)
    other_website = aliased(Website)
    earlier_copy = (
        select(other.id)
        .join(other_website, other.website_id == other_website.id)
        .where(
            other.id < Event.id,
            other.normalized_title == Event.normalized_title,
            other.normalized_title != "",
            other.city_id == Event.city_id,
            or_(
                and_(
                    other.start_date == Event.start_date,
                    or_(
                        _time_unknown(other.start_time),
                        _time_unknown(Event.start_time),
                        other.start_time == Event.start_time,
                    ),
                ),
                _overlapping_runs(other, Event),
            ),
            *_visible(other, other_website, today=today),
            *(_filter_conditions(other, today=today, **filters) if filters else ()),
        )
    )
    return query.filter(~exists(earlier_copy))


def upcoming_counts_by_city(db: Session, *, today: DateBound) -> dict[int, int]:
    """How many publicly-visible upcoming events each city has, in one query.

    Uses the same base query as the listing, so a count can never promise
    events the city page would not then show.
    """
    today = _with_clocks(db, today)
    rows = (
        _without_repeat_listings(_base_public_query(db, today=today), today=today)
        .with_entities(Event.city_id, func.count(Event.id))
        .group_by(Event.city_id)
        .all()
    )
    return {city_id: count for city_id, count in rows if city_id is not None}


def public_event_ids(db: Session, *, today: DateBound, limit: int) -> list[int]:
    """Ids of the events the public site would currently show, newest first.

    Shares _base_public_query with the listing, so the sitemap can never
    advertise an event the site itself would not serve.
    """
    today = _with_clocks(db, today)
    return [
        row.id
        for row in _without_repeat_listings(_base_public_query(db, today=today), today=today)
        .order_by(*_chronological())
        .limit(limit)
        .all()
    ]


def _chronological(entity=Event):
    """Soonest first by local date, then by start time (events without one
    after the timed ones that day), then oldest row first for a stable order."""
    return (
        entity.start_date.asc(),
        case((entity.start_time.is_(None), 1), else_=0),
        entity.start_time.asc(),
        entity.id.asc(),
    )


def _listing_query(db: Session, *, today: DateBound, **filters):
    """The public listing with the visitor's filters applied."""
    today = _with_clocks(db, today)
    query = _base_public_query(db, today=today)
    # Filtered to one source, that source's own copy is the one to show.
    if filters.get("source_id") is None:
        query = _without_repeat_listings(query, today=today, filters=filters)
    return query.filter(*_filter_conditions(Event, today=today, **filters))


def _filter_conditions(
    entity,
    *,
    today: DateBound,
    city_id: int | None,
    category_id: int | None,
    source_id: int | None,
    search: str | None,
    recurrence: str | None,
    upcoming_only: bool,
    date_from: DateBound | None,
    date_to: DateBound | None,
    exclude_category_ids: tuple[int, ...] = (),
    exclude_source_ids: tuple[int, ...] = (),
) -> list:
    """The visitor's filters as WHERE conditions on `entity` (Event, or an alias
    of it), so the repeat-listing check can hold the other copy to them too."""
    conditions = []
    if city_id is not None:
        conditions.append(entity.city_id == city_id)
    if category_id is not None:
        conditions.append(
            or_(entity.category_id == category_id, entity.category_override_id == category_id)
        )
    if source_id is not None:
        conditions.append(entity.website_id == source_id)
    if exclude_category_ids:
        # Against the category the event is shown under: an admin override
        # wins over the scraped one. An uncategorised event is never excluded
        # (NOT IN on a NULL would otherwise drop it).
        effective = func.coalesce(entity.category_override_id, entity.category_id)
        conditions.append(
            or_(effective.is_(None), not_(effective.in_(exclude_category_ids)))
        )
    if exclude_source_ids:
        conditions.append(not_(entity.website_id.in_(exclude_source_ids)))
    if search:
        like = contains_pattern(search.strip())
        conditions.append(
            or_(
                entity.title.ilike(like, escape=LIKE_ESCAPE),
                entity.venue.ilike(like, escape=LIKE_ESCAPE),
                entity.corrected_venue.ilike(like, escape=LIKE_ESCAPE),
                entity.description.ilike(like, escape=LIKE_ESCAPE),
            )
        )
    if recurrence == "recurring":
        conditions.append(entity.recurrence_parent_id.isnot(None))
    elif recurrence == "single":
        conditions.append(entity.recurrence_parent_id.is_(None))
    if upcoming_only:
        conditions.append(_not_started(entity, today=today))
    if date_from is not None:
        date_from = _bound(date_from)
        conditions.append(
            or_(
                entity.end_date >= date_from,
                and_(entity.end_date.is_(None), entity.start_date >= date_from),
            )
        )
    if date_to is not None:
        conditions.append(
            and_(entity.start_date.isnot(None), entity.start_date <= _bound(date_to))
        )
    return conditions


def list_public_events(
    db: Session,
    *,
    today: DateBound,
    city_id: int | None = None,
    category_id: int | None = None,
    source_id: int | None = None,
    search: str | None = None,
    recurrence: str | None = None,
    upcoming_only: bool = False,
    date_from: DateBound | None = None,
    date_to: DateBound | None = None,
    exclude_category_ids: tuple[int, ...] = (),
    exclude_source_ids: tuple[int, ...] = (),
    page: int = 1,
    per_page: int = PUBLIC_EVENTS_PER_PAGE,
) -> tuple[list[Event], int, bool]:
    query = _listing_query(
        db,
        today=today, city_id=city_id, category_id=category_id, source_id=source_id,
        search=search, recurrence=recurrence, upcoming_only=upcoming_only,
        date_from=date_from, date_to=date_to,
        exclude_category_ids=exclude_category_ids, exclude_source_ids=exclude_source_ids,
    )
    total = query.count()
    page = max(page, 1)
    events = (
        query.order_by(*_chronological())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )
    has_next = page * per_page < total
    return events, total, has_next


def list_public_map_points(
    db: Session,
    *,
    today: DateBound,
    city_id: int | None = None,
    category_id: int | None = None,
    source_id: int | None = None,
    search: str | None = None,
    recurrence: str | None = None,
    upcoming_only: bool = False,
    date_from: DateBound | None = None,
    date_to: DateBound | None = None,
    exclude_category_ids: tuple[int, ...] = (),
    exclude_source_ids: tuple[int, ...] = (),
) -> list[dict]:
    """Only visible, matching events that have usable public coordinates. The
    public coordinate (correction > source > geocoded) is computed in Python via
    the model property, and nothing sensitive is included in the payload."""
    query = _listing_query(
        db,
        today=today, city_id=city_id, category_id=category_id, source_id=source_id,
        search=search, recurrence=recurrence, upcoming_only=upcoming_only,
        date_from=date_from, date_to=date_to,
        exclude_category_ids=exclude_category_ids, exclude_source_ids=exclude_source_ids,
    ).order_by(*_chronological())

    points: list[dict] = []
    for event in query.limit(MAX_MAP_POINTS * 3):  # over-fetch; many lack coords
        lat, lng = event.public_latitude, event.public_longitude
        if lat is None or lng is None:
            continue
        category = event.effective_category
        points.append(
            {
                "id": event.id,
                "title": event.title,
                "url": f"/events/{event.id}",
                "latitude": lat,
                "longitude": lng,
                "start_date": event.start_date.isoformat() if event.start_date else None,
                "venue": event.public_venue,
                "category": category.name if category else None,
            }
        )
        if len(points) >= MAX_MAP_POINTS:
            break
    return points


def list_public_sources(
    db: Session, *, today: DateBound, city_id: int | None = None
) -> list[Website]:
    """Websites that currently have at least one publicly-visible event, for the
    source filter. Scoped to a city when one is selected."""
    query = _base_public_query(db, today=today)
    if city_id is not None:
        query = query.filter(Event.city_id == city_id)
    # Only the ids: loading every public event as a full row just to collect
    # their websites took most of a busy town page's time (Bloomington has
    # about 950 upcoming events).
    website_ids = {
        website_id
        for (website_id,) in query.with_entities(Event.website_id).distinct()
        if website_id is not None
    }
    if not website_ids:
        return []
    return (
        db.query(Website)
        .filter(Website.id.in_(website_ids))
        .order_by(Website.source_display_name, Website.name)
        .all()
    )


def public_event_sitemap_rows(
    db: Session, *, today: DateBound, limit: int
) -> list[tuple[int, datetime | None]]:
    """(id, content_updated_at) for the events public_event_ids lists, in the
    same order, for the sitemap's <loc> and <lastmod>."""
    today = _with_clocks(db, today)
    return [
        (row.id, row.content_updated_at)
        for row in _without_repeat_listings(_base_public_query(db, today=today), today=today)
        .with_entities(Event.id, Event.content_updated_at)
        .order_by(*_chronological())
        .limit(limit)
        .all()
    ]


def public_event_coordinates(
    db: Session, *, today: DateBound
) -> list[tuple[int, float, float]]:
    """(city_id, latitude, longitude) for every public event with a known
    position, in the order an event page prefers them: an admin correction,
    then the source's own, then a geocoded one. Used to place a town on the
    map when its admin coordinates are empty."""
    latitude = func.coalesce(Event.corrected_latitude, Event.latitude, Event.geocoded_latitude)
    longitude = func.coalesce(
        Event.corrected_longitude, Event.longitude, Event.geocoded_longitude
    )
    rows = (
        _base_public_query(db, today=today)
        .with_entities(Event.city_id, latitude, longitude)
        .filter(latitude.isnot(None), longitude.isnot(None))
        .all()
    )
    return [(city_id, float(lat), float(lon)) for city_id, lat, lon in rows]


def get_public_event(db: Session, event_id: int, *, today: DateBound) -> Event | None:
    return _base_public_query(db, today=today).filter(Event.id == event_id).first()


def get_public_event_ids(db: Session, event_ids: list[int], *, today: DateBound) -> set[int]:
    """Which of these event ids are public today (the ones get_public_event finds)."""
    if not event_ids:
        return set()
    rows = _base_public_query(db, today=today).filter(Event.id.in_(event_ids))
    return {event_id for (event_id,) in rows.with_entities(Event.id)}
