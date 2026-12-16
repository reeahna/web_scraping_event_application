"""Meeting links, meeting IDs and passcodes are never stored or shown as a venue.

Some calendars put the joining details of an online or hybrid event in the
location field: a Zoom link with its passcode, a Teams or Google Meet link.
Those let anyone join the meeting, so they must not become a public venue.
What is left after taking them out is the physical part of a hybrid location
(kept, and the event stays listed), or nothing, in which case the event is
online and gets Bulletin's usual online-event handling.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time, timedelta

import httpx
import pytest

from app.extraction.locations import (
    has_meeting_details,
    is_online_only_location,
    without_meeting_details,
)
from app.extraction.normalize import (
    MEETING_DETAILS_MARKER,
    ONLINE_LOCATION_MARKER,
    normalize_candidate,
)
from app.models.event import Event
from app.schemas.extraction import SiteConfiguration
from app.services.attendability import (
    VIRTUAL,
    candidate_not_attendable_reason,
    hide_unattendable_events,
)
from app.services.fingerprints import update_fingerprint_and_duplicates
from app.services.seo import event_meta_description, event_share_text, event_structured_data
from tests.extraction_helpers import patched_http_fetch
from tests.test_event_page_fallback import _candidate

ZOOM_WITH_PASSCODE = (
    "https://example-edu.zoom.us/j/87260661536?pwd=NQK3LbZ1rjdZ6MM89dnewkKgEZJUEY.1 "
    "Meeting ID: 872 6066 1536 Passcode: 581534"
)
ZOOM_WITHOUT_PASSCODE = "https://example-edu.zoom.us/meeting/register/MtfSbXX0SP-VWdvHzz0_4w"
TEAMS = (
    "https://teams.microsoft.com/l/meetup-join/19%3ameeting_NjA2%40thread.v2/0"
    "?context=%7b%22Tid%22%3a%2272f9%22%7d"
)
GOOGLE_MEET = "https://meet.google.com/abc-defg-hij"
HYBRID = "Oldfather Hall Room 107, and online at Zoom (https://example-edu.zoom.us/j/4024721013)"
HYBRID_WITH_PASSCODE = (
    'McKim Hall, Sandridge Auditorium; <a href="https://example-edu.zoom.us/j/97892344048'
    '?pwd=SabcDEF" target="_blank">Join via Zoom</a> Passcode: 778899'
)

# Anything from the meeting details that must never reach a public page.
SECRETS = (
    "zoom.us",
    "teams.microsoft",
    "meet.google",
    "pwd=",
    "581534",
    "872 6066 1536",
    "778899",
    "abc-defg-hij",
    "Passcode",
    "Meeting ID",
)


def _normalized(venue, address=None):
    return normalize_candidate(
        _candidate("Talk", venue=venue, address=address, start_datetime="2030-05-01T10:00:00"),
        SiteConfiguration(pattern_name="rss_atom_events", listing_url="https://x.example.edu/rss"),
    )


# --- the location field ------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [ZOOM_WITH_PASSCODE, ZOOM_WITHOUT_PASSCODE, TEAMS, GOOGLE_MEET, "Via Live Webcast"],
    ids=["zoom-passcode", "zoom", "teams", "google-meet", "via-live-webcast"],
)
def test_an_online_location_is_never_the_venue(value):
    event = _normalized(value)
    assert event.venue is None
    assert event.address is None
    assert "venue" not in event.field_source_paths
    assert ONLINE_LOCATION_MARKER in event.transformation_history
    # Bulletin's established online-event handling: kept as a valid event, but
    # not listed as something a person can turn up to.
    assert candidate_not_attendable_reason(event) == VIRTUAL


@pytest.mark.parametrize("value", [ZOOM_WITH_PASSCODE, ZOOM_WITHOUT_PASSCODE, TEAMS, GOOGLE_MEET])
def test_meeting_links_are_recorded_as_removed(value):
    event = _normalized(value)
    assert MEETING_DETAILS_MARKER in event.transformation_history


def test_a_meeting_link_in_the_address_is_dropped_too():
    event = _normalized("Kirk Hall", address=ZOOM_WITH_PASSCODE)
    assert (event.venue, event.address) == ("Kirk Hall", None)
    assert candidate_not_attendable_reason(event) is None


def test_a_genuine_physical_venue_is_kept():
    event = _normalized("Health Science Building HSB 3W02")
    assert event.venue == "Health Science Building HSB 3W02"
    assert MEETING_DETAILS_MARKER not in event.transformation_history
    assert ONLINE_LOCATION_MARKER not in event.transformation_history
    assert candidate_not_attendable_reason(event) is None


def test_a_missing_venue_stays_missing():
    event = _normalized(None)
    assert event.venue is None
    assert MEETING_DETAILS_MARKER not in event.transformation_history
    assert ONLINE_LOCATION_MARKER not in event.transformation_history
    assert candidate_not_attendable_reason(event) is None


@pytest.mark.parametrize(
    ("value", "place"),
    [
        (HYBRID, "Oldfather Hall Room 107"),
        (HYBRID_WITH_PASSCODE, "McKim Hall, Sandridge Auditorium"),
        ("Rockefeller Library and zoom: https://brown.zoom.us/j/934266129", "Rockefeller Library"),
        ("Lits Building (Historic Store) https://x.zoom.us/j/1", "Lits Building (Historic Store)"),
        ("Room 5, Zoom Meeting ID: 872 6066 1536", "Room 5"),
    ],
)
def test_a_hybrid_event_keeps_its_place_and_stays_listed(value, place):
    event = _normalized(value)
    assert event.venue == place
    assert MEETING_DETAILS_MARKER in event.transformation_history
    assert ONLINE_LOCATION_MARKER not in event.transformation_history
    assert candidate_not_attendable_reason(event) is None


@pytest.mark.parametrize("value", ["Online via Zoom", "Online - Zoom", "Virtual (Zoom)"])
def test_platform_wording_without_a_link_keeps_the_existing_rule(value):
    # Several platform words and no link: listed unless the session is for
    # instructors (#125). This change only takes links and passcodes out.
    event = _normalized(value)
    assert event.venue == value
    assert MEETING_DETAILS_MARKER not in event.transformation_history
    assert candidate_not_attendable_reason(event) is None


@pytest.mark.parametrize(
    "value",
    [
        "ILTE Zoom Room",
        "Teams Room 2",
        "Live Event",
        "Pin Oak Room",
        "Meet the Author Hall",
        "CUC Danforth Conference Room or Zoom",
        "Kirk Hall and Online",
        "Webster Hall",
        "3201 Arch Street 3509 Spring Garden Street",
    ],
)
def test_places_are_not_mistaken_for_meetings(value):
    assert not has_meeting_details(value)
    assert not is_online_only_location(value)
    assert without_meeting_details(value) == (value, False)
    assert _normalized(value).venue == value


# --- an import, and everything public built from it ---------------------------------


FEED_URL = "https://calendar.example.edu/rss"
PAGE_URL = "https://calendar.example.edu/EventList.aspx?view=EventDetails&eventidn={}"
DAY = date.today() + timedelta(days=5)

LOCATIONS = {
    "1": "Health Science Building <BR>HSB 3W02",
    "2": HYBRID_WITH_PASSCODE,
    "3": ZOOM_WITH_PASSCODE,
    "4": GOOGLE_MEET,
}
TITLES = {"1": "Heart Saver Class", "2": "Policy Forum", "3": "Writing Group", "4": "Open House"}


def _page(location: str) -> str:
    return (
        '<html><body><table><tr><td class="detailsview"><b>Location:</b><br>'
        + location
        + "</td></tr></table></body></html>"
    )


FEED = (
    '<?xml version="1.0" encoding="utf-8"?><rss version="2.0" '
    'xmlns:ev="http://purl.org/rss/1.0/modules/event/"><channel><title>Calendar</title>'
    "<link>https://calendar.example.edu/</link>"
    + "".join(
        f"<item><title>{TITLES[n]}</title><link>{PAGE_URL.format(n).replace('&', '&amp;')}</link>"
        f"<ev:startdate>{DAY.isoformat()}T18:00:00-05:00</ev:startdate></item>"
        for n in LOCATIONS
    )
    + "</channel></rss>"
)

CONFIG = SiteConfiguration(
    pattern_name="rss_atom_events",
    listing_url=FEED_URL,
    fetch={"allowed_content_types": ["application/xml", "text/xml"]},
    required_fields=["title", "start_date", "canonical_url"],
    json_paths={"start_datetime": "startdate"},
    field_selectors={
        "detail_venue": {
            "kind": "css",
            "selector": 'td.detailsview:has(> b:-soup-contains("Location:"))',
        }
    },
    transformations=[
        {
            "field": "venue",
            "kind": "regex_extract_group",
            "params": {"pattern": r"^\s*Location:\s*(.+?)\s*$", "group": 1},
        },
        {"field": "venue", "kind": "collapse_whitespace", "params": {}},
    ],
    max_detail_fetches=25,
)


def _handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/rss":
        return httpx.Response(200, text=FEED, headers={"content-type": "application/xml"})
    slug = request.url.params.get("eventidn", "")
    return httpx.Response(
        200, text=_page(LOCATIONS.get(slug, "")), headers={"content-type": "text/html"}
    )


@pytest.fixture
def source(db_session, make_city, make_website):
    city = make_city(name="Philadelphia", slug="philadelphia", timezone="America/New_York")
    website = make_website(
        city,
        name="Campus Calendar",
        base_url="https://calendar.example.edu",
        is_active=True,
        approved_pattern=CONFIG.model_dump(mode="json"),
    )
    website.onboarding_status = "active"
    db_session.commit()
    return city, website


async def _import(db_session, website):
    from app.services.extraction_runs import run_extraction

    with patched_http_fetch(_handler):
        return await run_extraction(db_session, website, triggered_by_user_id=None)


def _no_secrets(text: str, where: str) -> None:
    for secret in SECRETS:
        assert secret not in text, f"{secret!r} leaked into {where}"


@pytest.mark.asyncio
async def test_imported_events_never_carry_meeting_details(db_session, source):
    _, website = source
    result = await _import(db_session, website)
    assert result.status == "success"

    stored = {e.title: e for e in db_session.query(Event).all()}
    assert stored["Heart Saver Class"].venue == "Health Science Building HSB 3W02"
    assert stored["Policy Forum"].venue == "McKim Hall, Sandridge Auditorium"
    # Online-only events are left out of the site, as before; none of their
    # joining details are stored on any row that was imported.
    assert "Writing Group" not in stored
    assert "Open House" not in stored
    for event in stored.values():
        _no_secrets(f"{event.venue} {event.address}", f"event {event.title}")


@pytest.mark.asyncio
async def test_public_outputs_never_show_meeting_details(db_session, source, client):
    city, website = source
    await _import(db_session, website)
    hybrid = db_session.query(Event).filter(Event.title == "Policy Forum").one()
    # Coordinates, so the event is on the map's JSON too.
    hybrid.latitude, hybrid.longitude = 38.03, -78.5
    db_session.commit()

    page = client.get(f"/events/{hybrid.id}")
    assert page.status_code == 200
    assert "McKim Hall, Sandridge Auditorium" in page.text
    _no_secrets(page.text, "the public event page")
    # Structured data, link previews and share text are on that page; check
    # each one directly as well.
    for name, value in (
        ("JSON-LD", event_structured_data(hybrid)),
        ("meta description", event_meta_description(hybrid)),
        ("share text", event_share_text(hybrid)),
    ):
        _no_secrets(value, name)
    previews = re.findall(r'<meta[^>]+(?:og:|twitter:|name="description")[^>]*>', page.text)
    assert previews
    _no_secrets(" ".join(previews), "link previews")

    town = client.get(f"/city/{city.slug}")
    assert town.status_code == 200
    _no_secrets(town.text, "the town page")

    calendar = client.get(f"/city/{city.slug}/events.ics")
    assert calendar.status_code == 200
    assert "McKim Hall" in calendar.text
    _no_secrets(calendar.text, "the calendar download")

    points = client.get(f"/events/map?city_id={city.id}")
    assert points.status_code == 200
    assert points.json()["count"] >= 1
    _no_secrets(points.text, "the map JSON")


@pytest.mark.asyncio
async def test_a_reimport_cleans_a_venue_stored_with_meeting_details(
    db_session, source, make_event
):
    city, website = source
    stored = make_event(
        city,
        website=website,
        title="Policy Forum",
        canonical_url=PAGE_URL.format("2"),
        start_date=DAY,
        start_time=time(18),
        timezone="America/New_York",
        venue=HYBRID_WITH_PASSCODE,
    )
    update_fingerprint_and_duplicates(db_session, stored)
    await _import(db_session, website)
    db_session.refresh(stored)
    assert db_session.query(Event).filter(Event.title == "Policy Forum").count() == 1
    assert stored.venue == "McKim Hall, Sandridge Auditorium"


def test_stored_events_whose_venue_is_only_a_meeting_link_are_hidden(
    db_session, make_city, make_event
):
    city = make_city()
    online = make_event(city, title="Writing Group", venue=ZOOM_WITH_PASSCODE)
    teams = make_event(city, title="Staff Chat", canonical_url="https://x/2", venue=TEAMS)
    place = make_event(city, title="Concert", canonical_url="https://x/3", venue="Mandell Theater")
    found = {
        event.title: reason for event, reason in hide_unattendable_events(db_session, apply=True)
    }
    assert found == {"Writing Group": VIRTUAL, "Staff Chat": VIRTUAL}
    for event in (online, teams, place):
        db_session.refresh(event)
    assert (online.is_active, teams.is_active, place.is_active) == (False, False, True)


def test_the_sweep_cleans_stored_hybrid_venues_without_waiting_for_a_reimport(
    db_session, make_city, make_event
):
    city = make_city()
    hybrid = make_event(city, title="Policy Forum", venue=HYBRID_WITH_PASSCODE)
    corrected = make_event(
        city,
        title="Poetry Reading",
        canonical_url="https://x/4",
        venue="Oldfather Hall",
        corrected_venue=HYBRID,
    )
    place = make_event(city, title="Concert", canonical_url="https://x/5", venue="Mandell Hall")
    cleaned: list = []
    found = hide_unattendable_events(db_session, apply=True, cleaned=cleaned)
    assert found == []
    assert {event.title for event, _ in cleaned} == {"Policy Forum", "Poetry Reading"}
    for event in (hybrid, corrected, place):
        db_session.refresh(event)
    assert hybrid.venue == "McKim Hall, Sandridge Auditorium"
    assert corrected.public_venue == "Oldfather Hall Room 107"
    assert place.venue == "Mandell Hall"
    assert all(event.is_active for event in (hybrid, corrected, place))


def test_a_dry_run_reports_the_place_that_would_remain_and_changes_nothing(
    db_session, make_city, make_event
):
    city = make_city()
    hybrid = make_event(city, title="Policy Forum", venue=HYBRID_WITH_PASSCODE)
    online = make_event(city, title="Writing Group", canonical_url="https://x/2", venue=TEAMS)
    cleaned: list = []
    found = hide_unattendable_events(db_session, apply=False, cleaned=cleaned)
    assert [(event.title, reason) for event, reason in found] == [("Writing Group", VIRTUAL)]
    assert [(event.title, changes) for event, changes in cleaned] == [
        ("Policy Forum", {"venue": "McKim Hall, Sandridge Auditorium"}),
        ("Writing Group", {"venue": None}),
    ]
    for event in (hybrid, online):
        db_session.refresh(event)
    assert hybrid.venue == HYBRID_WITH_PASSCODE
    assert online.venue == TEAMS
    assert hybrid.is_active and online.is_active


def test_a_cleaned_public_venue_marks_the_event_as_updated(db_session, make_city, make_event):
    old = datetime(2026, 1, 1, tzinfo=UTC)
    city = make_city()
    shown = make_event(
        city, title="Policy Forum", venue=HYBRID_WITH_PASSCODE, content_updated_at=old
    )
    # The admin correction is what visitors see, so cleaning the scraped venue
    # under it is not a visible change.
    hidden_under = make_event(
        city,
        title="Poetry Reading",
        canonical_url="https://x/4",
        venue=HYBRID,
        corrected_venue="Love Library",
        content_updated_at=old,
    )
    hide_unattendable_events(db_session, apply=True)
    db_session.refresh(shown)
    db_session.refresh(hidden_under)
    assert shown.venue == "McKim Hall, Sandridge Auditorium"
    assert _aware(shown.content_updated_at) > old
    assert hidden_under.venue == "Oldfather Hall Room 107"
    assert _aware(hidden_under.content_updated_at) == old


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)
