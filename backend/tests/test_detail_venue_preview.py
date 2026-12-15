"""Online venues that come with a note on how to join, and the per-event venue
table a preview keeps for the event pages it opened.

A location such as "Virtual workshop - see reminder email for link" names no
place, so the event is online-only, exactly like "Online Event". A preview now
records what each opened event page gave the event (after cleanup), so the
venues can be checked on the run page before a configuration is approved.
"""

from __future__ import annotations

from datetime import date, timedelta

import httpx
import pytest

from app.extraction.locations import is_online_only_location
from app.models.event import Event
from app.models.extraction_run import ExtractionRun
from app.schemas.extraction import SiteConfiguration
from app.services.attendability import VIRTUAL, hide_unattendable_events
from tests.extraction_helpers import patched_http_fetch
from tests.test_meeting_link_locations import SECRETS, ZOOM_WITH_PASSCODE, _normalized


@pytest.mark.parametrize(
    "value",
    [
        "Virtual workshop - see reminder email for link",
        "Virtual workshop",
        "Online class",
        "Online (link sent after you register)",
        "Zoom: link emailed to registrants",
        "Virtual: registration required",
        "Webinar - link in confirmation email",
        "Virtual tour - register for the link",
        "Online: Please register for Zoom link",
    ],
)
def test_an_online_venue_with_a_joining_note_is_online_only(value):
    assert is_online_only_location(value)
    candidate = _normalized(value)
    assert candidate.venue is None


@pytest.mark.parametrize(
    "value",
    [
        "Online - Room 220",
        "Online - Kirk Hall",
        "Online, Kirk Hall",
        "Virtual (see email for room 12)",
        "Virtual Reality Lab",
        "Virtual Reality Lab - see email for details",
        "Online Learning Center",
        "Nesbitt Hall rm 340 and online via Zoom",
        "Online: Zoom In-Person: Geary Auditorium A New College Building",
        # A place in the note makes it a hybrid venue, even with joining words.
        "Online - Kirk Hall, registration required",
        "Online - Main Library, email for link",
        "Virtual: Room 12, link emailed to registrants",
        "Zoom (link by email) or Ballantine Hall 013",
    ],
)
def test_a_venue_that_names_a_place_is_kept(value):
    assert not is_online_only_location(value)
    assert _normalized(value).venue == value


DAY = date.today() + timedelta(days=5)
FEED_URL = "https://calendar.example.edu/rss"
PAGE_URL = "https://calendar.example.edu/event?eventidn={}"

LOCATIONS = {
    "1": "Health Science Building <BR>HSB 3W02",
    "2": "Virtual workshop - see reminder email for link",
    "3": ZOOM_WITH_PASSCODE,
    "4": "Online Event",
    "5": None,  # the page has no Location cell
}
TITLES = {
    "1": "Heart Saver Class",
    "2": "Leading Across Differences",
    "3": "Writing Group",
    "4": "Information Session",
    "5": "Book Sale",
    "6": "Late Concert",
}


def _page(location: str | None) -> str:
    cell = (
        f'<td class="detailsview"><b>Location:</b><br>{location}</td>'
        if location is not None
        else '<td class="detailsview"><b>Contact:</b><br>Front desk</td>'
    )
    return f"<html><body><table><tr>{cell}</tr></table></body></html>"


FEED = (
    '<?xml version="1.0" encoding="utf-8"?><rss version="2.0" '
    'xmlns:ev="http://purl.org/rss/1.0/modules/event/"><channel><title>Calendar</title>'
    "<link>https://calendar.example.edu/</link>"
    + "".join(
        f"<item><title>{TITLES[n]}</title><link>{PAGE_URL.format(n).replace('&', '&amp;')}</link>"
        f"<ev:startdate>{DAY.isoformat()}T18:00:00-05:00</ev:startdate></item>"
        for n in TITLES
    )
    + "</channel></rss>"
)


def _config(budget: int) -> SiteConfiguration:
    return SiteConfiguration(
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
        max_detail_fetches=budget,
    )


def _handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/rss":
        return httpx.Response(200, text=FEED, headers={"content-type": "application/xml"})
    slug = request.url.params.get("eventidn", "")
    return httpx.Response(
        200, text=_page(LOCATIONS.get(slug)), headers={"content-type": "text/html"}
    )


async def _preview(db_session, make_city, make_website, *, budget: int):
    from app.services.extraction_runs import preview_extraction_detailed

    city = make_city(name="Philadelphia", slug="philadelphia", timezone="America/New_York")
    website = make_website(city, name="Campus Calendar", base_url="https://calendar.example.edu")
    website.configuration = _config(budget).model_dump(mode="json")
    website.configuration_version = 1
    db_session.commit()
    with patched_http_fetch(_handler):
        await preview_extraction_detailed(db_session, website)
    run = (
        db_session.query(ExtractionRun)
        .filter_by(website_id=website.id, run_type="preview")
        .order_by(ExtractionRun.id.desc())
        .first()
    )
    return website, run


@pytest.mark.asyncio
async def test_a_preview_records_the_venue_each_opened_event_page_gives(
    db_session, make_city, make_website
):
    _, run = await _preview(db_session, make_city, make_website, budget=5)
    rows = {row["title"]: row for row in run.quality["detail_venues"]}

    # Only the five pages the budget allowed; the sixth event was not opened.
    assert set(rows) == {TITLES[n] for n in "12345"}

    assert rows["Heart Saver Class"]["venue"] == "Health Science Building HSB 3W02"
    assert rows["Heart Saver Class"]["location"] == "venue saved"
    assert rows["Heart Saver Class"]["hidden_reason"] is None

    for title in ("Leading Across Differences", "Information Session", "Writing Group"):
        assert rows[title]["venue"] is None
        assert rows[title]["location"] == "online"
        assert rows[title]["hidden_reason"] == "virtual"
    assert rows["Writing Group"]["meeting_details_removed"] is True
    assert rows["Heart Saver Class"]["meeting_details_removed"] is False

    assert rows["Book Sale"]["location"] == "no venue found"

    # The raw location text is never stored, so no joining detail is either.
    stored = repr(run.quality)
    for secret in SECRETS:
        assert secret not in stored

    # A preview creates no events.
    assert db_session.query(Event).count() == 0


@pytest.mark.asyncio
async def test_a_preview_without_detail_pages_records_no_venue_rows(
    db_session, make_city, make_website
):
    _, run = await _preview(db_session, make_city, make_website, budget=0)
    assert run.quality["detail_venues"] == []


@pytest.mark.asyncio
async def test_the_run_page_shows_the_venue_table(
    db_session, make_city, make_website, client, make_super_admin, login
):
    website, run = await _preview(db_session, make_city, make_website, budget=5)
    make_super_admin(email="venues@example.com", password="x")
    login("venues@example.com", "x")
    page = client.get(f"/admin/websites/{website.id}/runs/{run.id}")
    assert page.status_code == 200
    text = page.text
    assert "Venues from event pages" in text
    assert "Health Science Building HSB 3W02" in text
    assert "left out (virtual)" in text
    assert "Import filters" in text
    assert "meeting link or passcode removed" in text
    for secret in SECRETS:
        assert secret not in text


HYBRID_WITH_JOIN_WORDS = "Online - Kirk Hall, registration required"


def test_the_sweep_keeps_hybrid_venues_with_joining_words_and_hides_online_notes(
    db_session, make_city, make_event
):
    city = make_city()
    hybrid = make_event(city, title="Forum", venue=HYBRID_WITH_JOIN_WORDS)
    library = make_event(
        city,
        title="Book Talk",
        canonical_url="https://x/2",
        venue="Online - Main Library, email for link",
    )
    online = make_event(
        city,
        title="Leading Across Differences",
        canonical_url="https://x/3",
        venue="Virtual workshop - see reminder email for link",
    )
    found = {
        event.title: reason for event, reason in hide_unattendable_events(db_session, apply=True)
    }
    assert found == {"Leading Across Differences": VIRTUAL}
    for event in (hybrid, library, online):
        db_session.refresh(event)
    assert (hybrid.is_active, library.is_active, online.is_active) == (True, True, False)
    assert hybrid.venue == HYBRID_WITH_JOIN_WORDS


@pytest.mark.asyncio
async def test_an_import_keeps_a_hybrid_venue_with_joining_words(
    db_session, make_city, make_website, monkeypatch
):
    from app.services.extraction_runs import run_extraction

    monkeypatch.setitem(LOCATIONS, "1", HYBRID_WITH_JOIN_WORDS)
    city = make_city(name="Philadelphia", slug="philadelphia", timezone="America/New_York")
    website = make_website(
        city,
        name="Campus Calendar",
        base_url="https://calendar.example.edu",
        is_active=True,
        approved_pattern=_config(25).model_dump(mode="json"),
    )
    website.onboarding_status = "active"
    db_session.commit()
    with patched_http_fetch(_handler):
        await run_extraction(db_session, website, triggered_by_user_id=None)

    stored = {e.title: e for e in db_session.query(Event).all()}
    assert stored["Heart Saver Class"].venue == HYBRID_WITH_JOIN_WORDS
    assert stored["Heart Saver Class"].is_active
    # The online workshop with a joining note is left out of the site.
    assert "Leading Across Differences" not in stored


def test_preview_rows_name_the_import_filter_that_leaves_an_event_out(
    db_session, make_city, make_website
):
    from dataclasses import replace

    from app.services.extraction_runs import _import_filter_reason

    city = make_city(name="Philadelphia", slug="philadelphia", timezone="America/New_York")
    website = make_website(city, name="Campus Calendar", base_url="https://calendar.example.edu")
    reason = _import_filter_reason(_config(25), website)

    kept = _normalized("Health Science Building HSB 3W02")
    assert reason(kept) is None
    excluded = replace(
        kept, transformation_history=(*kept.transformation_history, "geographic:excluded")
    )
    assert reason(excluded) == "geographic filter"
    assert reason(_normalized("Virtual workshop - see reminder email for link")) == VIRTUAL
