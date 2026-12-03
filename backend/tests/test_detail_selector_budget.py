"""Detail selectors on feed sources: the event-page budget on the configure
page, the run warning when that budget is 0, and online-only locations read
from an event page.

The event pages below mirror a real calendar's markup as it is served (not as
a browser tidies it): nested `td.detailsview` cells, no `<tbody>`, `<BR>`,
CRLF line breaks. Nothing here is specific to one site.
"""

from __future__ import annotations

import httpx
import pytest

from app.extraction.detail_pages import (
    DETAIL_SELECTORS_DISABLED_WARNING,
    enrich_with_detail_pages,
)
from app.extraction.normalize import ONLINE_LOCATION_MARKER, normalize_candidate
from app.schemas.extraction import SiteConfiguration
from app.schemas.extraction_config_forms import configuration_to_form, shown_fields
from app.services.attendability import VIRTUAL, candidate_not_attendable_reason
from app.services.extraction_runs import preview_extraction_detailed
from tests.extraction_helpers import make_response, patched_http_fetch
from tests.test_event_page_fallback import _candidate
from tests.test_website_configure import _as_form, _form_as_shown

FEED_URL = "https://calendar.example.edu/rss"
PAGE_URL = "http://calendar.example.edu/EventList.aspx?view=EventDetails&eventidn={}"

LOCATION_SELECTOR = 'td.detailsview:has(> b:-soup-contains("Location:"))'
DETAIL_VENUE = {"detail_venue": {"kind": "css", "selector": LOCATION_SELECTOR}}
VENUE_TRANSFORMS = [
    {
        "field": "venue",
        "kind": "regex_extract_group",
        "params": {"pattern": r"^\s*Location:\s*(.+?)\s*$", "group": 1},
    },
    {"field": "venue", "kind": "collapse_whitespace", "params": {}},
]


def _page(location: str | None) -> str:
    cell = (
        '\t\t\t\t\t<td class="detailsview"><b>Location:</b><br>' + location + "</td>\r\n"
        if location is not None
        else ""
    )
    return (
        '<html><body><table><tr><td class="detailsview" valign="top" style="width:50%;">'
        '<table cellspacing="0" cellpadding="5" border="0">\r\n\t\t\t\t<tr>\r\n'
        + cell
        + "\t\t\t\t</tr>\r\n\t\t\t</table>"
        '<table><tr><td class="detailsview"><b>Audience:</b><br><li>Everyone</li></td></tr>'
        "</table></td></tr></table></body></html>"
    )


PAGES = {
    "1": _page("Health Science Building <BR>HSB 3W02"),
    "2": _page("Via Live Webcast"),
    "3": _page(None),
}


def _config(max_detail_fetches: int, **extra) -> SiteConfiguration:
    return SiteConfiguration(
        pattern_name="rss_atom_events",
        listing_url=FEED_URL,
        fetch={"allowed_content_types": ["application/xml", "text/xml"]},
        required_fields=["title", "start_date", "canonical_url"],
        json_paths={"start_datetime": "startdate"},
        field_selectors=DETAIL_VENUE,
        transformations=VENUE_TRANSFORMS,
        max_detail_fetches=max_detail_fetches,
        **extra,
    )


class _Pages:
    def __init__(self):
        self.fetched: list[str] = []

    async def fetch(self, request, config):
        self.fetched.append(request.url)
        slug = request.url.rsplit("=", 1)[-1]
        return make_response(PAGES.get(slug, ""), final_url=request.url)


async def _venue_of(slug: str, config: SiteConfiguration):
    candidate = _candidate(
        slug, canonical_url=PAGE_URL.format(slug), start_datetime="2030-05-01T10:00:00"
    )
    [enriched] = await enrich_with_detail_pages([candidate], _Pages(), config)
    return normalize_candidate(enriched, config, fallback_timezone="America/New_York")


# --- online-only locations ---------------------------------------------------


@pytest.mark.asyncio
async def test_a_physical_location_on_the_event_page_is_the_venue():
    event = await _venue_of("1", _config(25))
    assert event.venue == "Health Science Building HSB 3W02"
    assert ONLINE_LOCATION_MARKER not in event.transformation_history
    assert candidate_not_attendable_reason(event) is None


@pytest.mark.asyncio
async def test_an_online_only_location_is_not_stored_as_a_venue():
    event = await _venue_of("2", _config(25))
    assert event.venue is None
    assert event.address is None
    assert "venue" not in event.field_source_paths
    assert ONLINE_LOCATION_MARKER in event.transformation_history
    # The established online-event behavior: an online-only event is not an
    # event someone can turn up to.
    assert candidate_not_attendable_reason(event) == VIRTUAL


@pytest.mark.asyncio
async def test_a_page_without_a_location_leaves_the_venue_missing():
    event = await _venue_of("3", _config(25))
    assert event.venue is None
    assert ONLINE_LOCATION_MARKER not in event.transformation_history
    assert candidate_not_attendable_reason(event) is None


@pytest.mark.asyncio
async def test_a_home_venue_is_never_given_to_an_online_event():
    config = _config(25, home_venue_name="Main Hall", home_venue_address="1 Main St")
    online = await _venue_of("2", config)
    assert (online.venue, online.address) == (None, None)
    missing = await _venue_of("3", config)
    assert (missing.venue, missing.address) == ("Main Hall", "1 Main St")


@pytest.mark.parametrize(
    "value",
    ["Online", "Zoom", "Livestream", "Via Live Webcast", "Live Stream", "Webcast", "via Zoom."],
)
def test_online_only_venues_are_recognized(value):
    event = normalize_candidate(
        _candidate("x", venue=value, start_datetime="2030-05-01T10:00:00"),
        SiteConfiguration(pattern_name="rss_atom_events", listing_url=FEED_URL),
    )
    assert event.venue is None
    assert ONLINE_LOCATION_MARKER in event.transformation_history


@pytest.mark.parametrize(
    "value", ["Kirk Hall and Online", "Webster Hall", "Streamside Park", "Teams Room 2"]
)
def test_places_that_mention_online_words_are_kept(value):
    event = normalize_candidate(
        _candidate("x", venue=value, start_datetime="2030-05-01T10:00:00"),
        SiteConfiguration(pattern_name="rss_atom_events", listing_url=FEED_URL),
    )
    assert event.venue == value
    assert ONLINE_LOCATION_MARKER not in event.transformation_history


# --- the run warning when the budget is 0 ------------------------------------------


FEED = """<?xml version="1.0" encoding="utf-8"?><rss version="2.0" xmlns:ev="http://purl.org/rss/1.0/modules/event/"><channel>
<title>Calendar</title><link>http://calendar.example.edu/default.aspx</link>
""" + "".join(
    f"""<item><title>Event {n}</title>
<link>{PAGE_URL.format(n).replace("&", "&amp;")}</link>
<ev:startdate>2030-05-01T10:00:00-04:00</ev:startdate></item>
"""
    for n in ("1", "2", "3")
) + "</channel></rss>"


def _handler(requests: list[str]):
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if request.url.path == "/rss":
            return httpx.Response(200, text=FEED, headers={"content-type": "application/xml"})
        slug = request.url.params.get("eventidn", "")
        return httpx.Response(200, text=PAGES.get(slug, ""), headers={"content-type": "text/html"})

    return handler


async def _preview(db_session, make_city, make_website, config: SiteConfiguration):
    website = make_website(make_city(), name="Feed", base_url="https://calendar.example.edu")
    website.configuration = config.model_dump(mode="json")
    db_session.commit()
    requests: list[str] = []
    with patched_http_fetch(_handler(requests)):
        outcome = await preview_extraction_detailed(db_session, website)
    return outcome, requests


@pytest.mark.asyncio
async def test_detail_selectors_with_a_budget_of_0_warn_and_fetch_nothing(
    db_session, make_city, make_website
):
    outcome, requests = await _preview(db_session, make_city, make_website, _config(0))
    assert requests == [FEED_URL]
    assert DETAIL_SELECTORS_DISABLED_WARNING in outcome.result.warnings
    assert len(outcome.valid_samples) == 3
    assert all(c.venue is None for c in outcome.valid_samples)


@pytest.mark.asyncio
async def test_detail_selectors_with_a_budget_read_pages_and_do_not_warn(
    db_session, make_city, make_website
):
    outcome, requests = await _preview(db_session, make_city, make_website, _config(25))
    assert len(requests) == 4
    assert DETAIL_SELECTORS_DISABLED_WARNING not in outcome.result.warnings
    venues = {c.title: c.venue for c in outcome.valid_samples}
    assert venues == {
        "Event 1": "Health Science Building HSB 3W02",
        "Event 2": None,
        "Event 3": None,
    }


@pytest.mark.asyncio
async def test_no_warning_without_detail_selectors(db_session, make_city, make_website):
    config = _config(0).model_copy(update={"field_selectors": {}})
    outcome, requests = await _preview(db_session, make_city, make_website, config)
    assert requests == [FEED_URL]
    assert DETAIL_SELECTORS_DISABLED_WARNING not in outcome.result.warnings


# --- the budget on the configure page ------------------------------------------------


def _website_with(config: dict, make_super_admin, make_city, make_website, login, db_session, slug):
    make_super_admin(email=f"{slug}@example.com")
    city = make_city(name=f"City {slug}", slug=slug)
    website = make_website(city, name=f"Site {slug}")
    website.configuration = config
    website.configuration_version = 1
    db_session.commit()
    login(f"{slug}@example.com")
    return website


def _save(client, website, fields):
    return client.post(
        f"/admin/websites/{website.id}/configure", data=_as_form(fields), follow_redirects=False
    )


def test_shown_fields_include_the_budget_whenever_detail_selectors_exist():
    with_selectors = configuration_to_form(_config(0))
    assert "max_detail_fetches" in shown_fields(with_selectors)
    without = configuration_to_form(_config(0).model_copy(update={"field_selectors": {}}))
    assert "max_detail_fetches" not in shown_fields(without)
    detail_page = configuration_to_form(
        _config(0).model_copy(update={"field_selectors": {}, "detail_page_selector": "a.more"})
    )
    assert "max_detail_fetches" in shown_fields(detail_page)


def test_rss_source_with_detail_selectors_shows_and_saves_the_budget(
    client, make_super_admin, make_city, make_website, login, db_session
):
    website = _website_with(
        _config(0).model_dump(mode="json"),
        make_super_admin, make_city, make_website, login, db_session, "budget-rss",
    )
    fields = _form_as_shown(client, website.id)
    assert ("max_detail_fetches", "0") in fields
    fields = [(k, "25" if k == "max_detail_fetches" else v) for k, v in fields]
    assert _save(client, website, fields).status_code == 303
    db_session.refresh(website)
    assert website.configuration["max_detail_fetches"] == 25
    assert website.configuration["field_selectors"]["detail_venue"]["selector"] == (
        LOCATION_SELECTOR
    )
    assert "application/xml" in website.configuration["fetch"]["allowed_content_types"]


def test_rss_source_without_detail_selectors_keeps_its_stored_budget(
    client, make_super_admin, make_city, make_website, login, db_session
):
    config = _config(0).model_copy(update={"field_selectors": {}}).model_dump(mode="json")
    website = _website_with(
        config, make_super_admin, make_city, make_website, login, db_session, "budget-plain"
    )
    fields = _form_as_shown(client, website.id)
    assert "max_detail_fetches" not in dict(fields)
    # A value sent for a field the page did not show is ignored.
    fields.append(("max_detail_fetches", "40"))
    assert _save(client, website, fields).status_code == 303
    db_session.refresh(website)
    assert website.configuration["max_detail_fetches"] == 0


def test_html_cards_source_still_shows_and_saves_the_budget(
    client, make_super_admin, make_city, make_website, login, db_session
):
    config = SiteConfiguration(
        pattern_name="generic_html_cards",
        listing_url="https://example.com/events",
        event_container_selector=".card",
        field_selectors={"title": {"kind": "css", "selector": "h3"}},
        max_detail_fetches=10,
    ).model_dump(mode="json")
    website = _website_with(
        config, make_super_admin, make_city, make_website, login, db_session, "budget-cards"
    )
    fields = _form_as_shown(client, website.id)
    assert ("max_detail_fetches", "10") in fields
    assert ("event_container_selector", ".card") in fields
    fields = [(k, "12" if k == "max_detail_fetches" else v) for k, v in fields]
    assert _save(client, website, fields).status_code == 303
    db_session.refresh(website)
    assert website.configuration["max_detail_fetches"] == 12
    assert website.configuration["event_container_selector"] == ".card"
