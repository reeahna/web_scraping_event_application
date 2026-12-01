"""A town's upcoming events as an iCalendar (.ics) feed.

One request returns a whole town's events in a standard format that calendar
apps can subscribe to and that AI tools and other programs can read without
parsing the HTML. It holds exactly what the public listing shows, through the
same visibility rules.
"""

from datetime import UTC, datetime, time, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from icalendar import Calendar
from icalendar import Event as CalendarEvent

from app.config import get_settings
from app.core.timezones import zone_info
from app.models.city import City
from app.models.event import Event
from app.services.seo import absolute_url

# Calendar apps re-fetch a subscribed feed on their own schedule; this asks for
# about four times a day, which is as often as sources are re-imported.
REFRESH_INTERVAL = timedelta(hours=6)
_MAX_DESCRIPTION = 1000
_TIME_TBD_NOTE = "Start time not announced yet."


def _zone(name: str | None, fallback: str | None = None) -> ZoneInfo:
    """The event's zone, else its town's, else UTC. A scraped event can carry
    a zone name that does not exist; its town's zone is then a far better
    guess than UTC. A bare "EST" is read as US Eastern so DST still applies."""
    return zone_info(name, fallback)


def _start_clock(event: Event) -> time | None:
    """The start time a calendar entry should use, or None for a dated entry.

    Several sources give midnight when they have no time at all, and the rest
    of the app (public visibility, duplicate matching) reads a bare 00:00 that
    way. So a midnight start counts as "not announced" unless the event also
    has a real end time (00:00 to 02:00 is a genuine late-night event). An
    all-day event never has a clock time."""
    start = event.start_time
    if event.all_day or start is None:
        return None
    if start == time(0, 0) and (event.end_time is None or event.end_time == time(0, 0)):
        return None
    return start


def _event_component(event: Event, *, host: str, tz: ZoneInfo, now: datetime) -> CalendarEvent:
    page = absolute_url(f"/events/{event.id}")
    item = CalendarEvent()
    item.add("uid", f"event-{event.id}@{host}")
    item.add("dtstamp", now)
    item.add("summary", event.title)
    item.add("url", page)

    start_clock = _start_clock(event)
    if start_clock is not None:
        start = datetime.combine(event.start_date, start_clock, tzinfo=tz)
        item.add("dtstart", start)
        end = None
        if event.end_time is not None:
            end = datetime.combine(event.end_date or event.start_date, event.end_time, tzinfo=tz)
            if end <= start and event.end_date is None:
                # 22:00 to 02:00 with no end date ends the next morning.
                end += timedelta(days=1)
        elif event.end_date is not None and event.end_date > event.start_date:
            # A multi-day event with no end time runs to the end of its last day.
            end = datetime.combine(event.end_date + timedelta(days=1), time(0), tzinfo=tz)
        if end is not None and end > start:
            item.add("dtend", end)
    else:
        # An all-day event; iCalendar's end date is exclusive.
        item.add("dtstart", event.start_date)
        if event.end_date is not None and event.end_date > event.start_date:
            item.add("dtend", event.end_date + timedelta(days=1))

    place = ", ".join(p for p in (event.public_venue, event.public_address) if p)
    if place:
        item.add("location", place)
    if event.public_latitude is not None and event.public_longitude is not None:
        item.add("geo", (event.public_latitude, event.public_longitude))
    category = event.effective_category
    if category:
        item.add("categories", [category.name])
    if event.is_cancelled:
        item.add("status", "CANCELLED")

    description = (event.description or "").strip()
    if len(description) > _MAX_DESCRIPTION:
        description = description[:_MAX_DESCRIPTION].rstrip() + "…"
    if start_clock is None and not event.all_day:
        # iCalendar has no "time not announced yet": the entry sits on its day
        # like an all-day one, so say plainly that the time is still unknown.
        description = f"{_TIME_TBD_NOTE}\n\n{description}" if description else _TIME_TBD_NOTE
    details = f"Details: {page}"
    if event.canonical_url:
        details += f"\nFrom {event.source}: {event.canonical_url}"
    item.add("description", f"{description}\n\n{details}" if description else details)
    return item


def _host() -> str:
    return urlsplit(get_settings().public_base_url).hostname or "localhost"


def single_event_calendar(event: Event) -> bytes:
    """One event as an .ics file for "Add to calendar": the same entry the
    town feed holds for it (same times, zone, place and corrections), alone,
    and with METHOD:PUBLISH so calendar apps offer to add it once rather than
    subscribe."""
    settings = get_settings()
    town_zone = event.city.timezone if event.city is not None else None
    calendar = Calendar()
    calendar.add("prodid", f"-//{settings.app_name}//Event//EN")
    calendar.add("version", "2.0")
    calendar.add("method", "PUBLISH")
    calendar.add_component(
        _event_component(
            event, host=_host(), tz=_zone(event.timezone, town_zone), now=datetime.now(UTC)
        )
    )
    calendar.add_missing_timezones()
    return calendar.to_ical()


def town_calendar(city: City, events: list[Event]) -> bytes:
    settings = get_settings()
    host = _host()
    now = datetime.now(UTC)

    calendar = Calendar()
    calendar.add("prodid", f"-//{settings.app_name}//Town events//EN")
    calendar.add("version", "2.0")
    calendar.add("x-wr-calname", f"{settings.app_name}: {city.name}")
    calendar.add("x-wr-caldesc", f"Upcoming events in {city.name}, from {absolute_url('/')}")
    calendar.add("x-wr-timezone", city.timezone)
    calendar.add("refresh-interval", REFRESH_INTERVAL, parameters={"VALUE": "DURATION"})
    # An X- property is written as given, so it gets the ISO 8601 form itself.
    calendar.add("x-published-ttl", "PT6H")

    for event in events:
        if event.start_date is None:
            continue
        tz = _zone(event.timezone, city.timezone)
        calendar.add_component(_event_component(event, host=host, tz=tz, now=now))
    # Times carry their zone (TZID); this adds the matching VTIMEZONE blocks
    # strict calendar apps need to place them correctly.
    calendar.add_missing_timezones()
    return calendar.to_ical()
