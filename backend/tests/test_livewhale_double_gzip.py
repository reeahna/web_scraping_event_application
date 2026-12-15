"""Clemson's LiveWhale feed (events.clemson.edu/live/json/events), Dec 2026.

From Dec 8 every import read 0 events although the feed answered 200: the
body arrived compressed twice under one `Content-Encoding: gzip`, so after
httpx removed one layer the run held 55 KB of gzip data that was "not valid
JSON". The feed itself still has the `{"meta", "links", "data"}` shape, read
page by page with `?page=N` until `meta.total_pages`.
"""

from __future__ import annotations

import gzip
import json

import httpx
import pytest

from app.extraction.diagnostics import describe_zero_event_response
from app.models.event import Event
from app.schemas.extraction import PaginationConfig, SiteConfiguration
from app.services.extraction_runs import run_extraction
from tests.extraction_helpers import make_response, patched_http_fetch

FEED = "https://events.clemson.edu/live/json/events"
CONFIG = SiteConfiguration(
    pattern_name="livewhale_json",
    api_endpoint=FEED,
    timezone="America/New_York",
    pagination=PaginationConfig(strategy="query_param", page_param="page", max_pages=4),
)


def _page(number: int, total_pages: int = 3) -> dict:
    data = [
        {
            "id": 30000 + number * 10 + i,
            "title": f"Clemson talk {number}-{i}",
            "url": f"https://events.clemson.edu/event/{30000 + number * 10 + i}-talk",
            "date_iso": f"2027-01-{10 + number:02d}T1{i}:00:00-05:00",
            "date2_iso": f"2027-01-{10 + number:02d}T1{i + 1}:00:00-05:00",
            "timezone": "America/New_York",
            "is_all_day": 0,
            "location": "Watt Family Innovation Center",
        }
        for i in range(2)
    ]
    base = FEED + "/response_fields/location"
    return {
        "meta": {"type": "events", "total_results": total_pages * 2, "per_page": 2,
                 "page": number, "total_pages": total_pages},
        "links": {"self": base, "next": f"{base}?page={number + 1}"
                  if number < total_pages else None},
        "data": data,
    }


@pytest.fixture
def clemson_source(db_session, make_city, make_website):
    city = make_city(name="Clemson", slug="clemson-sc", timezone="America/New_York")
    website = make_website(city, name="Clemson University Events",
                           base_url="https://events.clemson.edu", is_active=True,
                           approved_pattern=CONFIG.model_dump(mode="json"))
    website.onboarding_status = "active"
    db_session.commit()
    return website


@pytest.mark.asyncio
async def test_feed_compressed_twice_is_imported_page_by_page(db_session, clemson_source):
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if "/live/json/events" not in str(request.url):
            return httpx.Response(404)
        number = int(request.url.params.get("page", "1"))
        body = json.dumps(_page(number)).encode()
        return httpx.Response(
            200,
            content=gzip.compress(gzip.compress(body)),
            headers={"content-type": "application/json; charset=UTF-8",
                     "content-encoding": "gzip"},
        )

    with patched_http_fetch(handler):
        result = await run_extraction(db_session, clemson_source, triggered_by_user_id=None)

    assert result.status == "success"
    # Three stated pages, so the fourth allowed page is never asked for.
    feed_pages = [url for url in seen if "/live/json/events" in url]
    assert len(feed_pages) == 3
    titles = {e.title for e in db_session.query(Event).filter_by(website_id=clemson_source.id)}
    assert titles == {f"Clemson talk {n}-{i}" for n in (1, 2, 3) for i in range(2)}


def test_zero_event_record_says_the_body_is_still_compressed():
    response = make_response(
        gzip.compress(json.dumps(_page(1)).encode()),
        final_url=FEED, content_type="application/json; charset=UTF-8",
    )
    summary = describe_zero_event_response(response, CONFIG)
    assert summary["json_error"] == "body is not valid JSON: it is still gzip-compressed data"


def test_zero_event_record_says_where_json_stopped_parsing():
    response = make_response('{"data": [', final_url=FEED, content_type="application/json")
    summary = describe_zero_event_response(response, CONFIG)
    assert summary["json_error"].startswith("body is not valid JSON (parsing stopped at")


# --- A later page that gives no records (Clemson, Dec 15) ---


async def _run_with_page_two(db_session, website, page_two):
    def handler(request: httpx.Request) -> httpx.Response:
        if "/live/json/events" not in str(request.url):
            return httpx.Response(404)
        number = int(request.url.params.get("page", "1"))
        if number == 2:
            return page_two()
        return httpx.Response(200, json=_page(number),
                              headers={"content-type": "application/json"})

    with patched_http_fetch(handler):
        return await run_extraction(db_session, website, triggered_by_user_id=None)


def _warnings(result):
    return [str(w) for w in (result.warnings or [])]


@pytest.mark.asyncio
async def test_unreadable_later_page_marks_the_listing_incomplete(db_session, clemson_source):
    from app.services.extraction_runs import listing_incomplete

    result = await _run_with_page_two(
        db_session, clemson_source,
        lambda: httpx.Response(200, content=b"\x00\x01 not json",
                               headers={"content-type": "application/json"}),
    )
    assert result.status == "success"
    assert "pagination_stopped_at_unread_page:2:invalid_json" in _warnings(result)
    assert listing_incomplete(result.warnings)


@pytest.mark.asyncio
async def test_empty_page_before_the_stated_last_page_is_reported(db_session, clemson_source):
    empty = {**_page(2), "data": []}
    result = await _run_with_page_two(
        db_session, clemson_source,
        lambda: httpx.Response(200, json=empty, headers={"content-type": "application/json"}),
    )
    assert "pagination_stopped_at_unread_page:2:no_records_of_3_pages" in _warnings(result)


@pytest.mark.asyncio
async def test_empty_last_page_without_a_page_count_is_the_end(db_session, clemson_source):
    result = await _run_with_page_two(
        db_session, clemson_source,
        lambda: httpx.Response(200, json={"data": []},
                               headers={"content-type": "application/json"}),
    )
    assert not any("unread_page" in w for w in _warnings(result))
