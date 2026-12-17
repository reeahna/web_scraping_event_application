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


def _json(body, **kwargs):
    return httpx.Response(200, json=body, headers={"content-type": "application/json"}, **kwargs)


async def _run_with_page_two(db_session, website, page_two, *, pages=None):
    pages = pages or _page

    def handler(request: httpx.Request) -> httpx.Response:
        if "/live/json/events" not in str(request.url):
            return httpx.Response(404)
        number = int(request.url.params.get("page", "1"))
        if number == 2:
            return page_two()
        return _json(pages(number))

    with patched_http_fetch(handler):
        return await run_extraction(db_session, website, triggered_by_user_id=None)


def _warnings(result):
    return [str(w) for w in (result.warnings or [])]


UNREADABLE_PAGE_TWO = {
    "invalid_json": lambda: httpx.Response(
        200, content=b"\x00\x01 not json", headers={"content-type": "application/json"}
    ),
    "still_gzip": lambda: httpx.Response(
        # Compressed twice with no Content-Encoding: the fetch removes one
        # extra layer, so one is still left.
        200, content=gzip.compress(gzip.compress(b'{"data": []}')),
        headers={"content-type": "application/json"},
    ),
    "empty_body": lambda: httpx.Response(
        200, content=b"", headers={"content-type": "application/json"}
    ),
    # An HTML error page: whether or not the configured types allow HTML, the
    # walk must not end as if the listing were complete.
    "html": lambda: httpx.Response(
        200, text="<html><body>Service unavailable</body></html>",
        headers={"content-type": "text/html"},
    ),
    # Valid JSON without records or a page count, after page 1 said 3 pages.
    "no_records_of_3_pages": lambda: _json({"data": []}),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(UNREADABLE_PAGE_TWO))
async def test_unreadable_later_page_keeps_unseen_events(
    db_session, clemson_source, make_event, kind
):
    from datetime import date, time

    from app.models.extraction_run import ExtractionRun
    from app.services.extraction_runs import listing_incomplete

    # An upcoming event listed on page 3, stored by an earlier import.
    later = make_event(
        clemson_source.city, website=clemson_source, title="Clemson talk 3-0",
        external_source_id="30030", start_date=date(2027, 1, 13), start_time=time(10),
        canonical_url="https://events.clemson.edu/event/30030-talk",
    )
    db_session.commit()

    result = await _run_with_page_two(db_session, clemson_source, UNREADABLE_PAGE_TWO[kind])

    warnings = _warnings(result)
    assert result.status == "success"
    assert any(w.startswith("pagination_stopped_at_unread_page:2:") for w in warnings)
    if kind != "html":
        assert any(w.startswith(f"pagination_stopped_at_unread_page:2:{kind}") for w in warnings)
    assert listing_incomplete(result.warnings)
    run = db_session.get(ExtractionRun, result.run_id)
    assert not run.events_missing
    db_session.refresh(later)
    assert later.title == "Clemson talk 3-0"
    assert not later.is_cancelled
    assert (later.start_date, later.start_time) == (date(2027, 1, 13), time(10))


@pytest.mark.asyncio
async def test_empty_page_without_any_stated_page_count_is_the_end(db_session, clemson_source):
    def no_meta(number):
        return {"data": _page(number)["data"]}

    result = await _run_with_page_two(
        db_session, clemson_source, lambda: _json({"data": []}), pages=no_meta
    )
    assert not any("unread_page" in w for w in _warnings(result))


@pytest.mark.asyncio
async def test_complete_walk_counts_an_unlisted_upcoming_event_as_missing(
    db_session, clemson_source, make_event
):
    """Control for the test above: a walk that reaches the end does count an
    upcoming event the feed no longer lists."""
    from datetime import date, time

    from app.models.extraction_run import ExtractionRun

    make_event(
        clemson_source.city, website=clemson_source, title="Clemson talk 9-0",
        external_source_id="30090", start_date=date(2027, 1, 19), start_time=time(10),
        canonical_url="https://events.clemson.edu/event/30090-talk",
    )
    db_session.commit()
    result = await _run_with_page_two(db_session, clemson_source, lambda: _json(_page(2)))
    run = db_session.get(ExtractionRun, result.run_id)
    assert not any("unread_page" in w for w in _warnings(result))
    assert run.events_missing == 1


def _page_three_handler(page_three):
    def handler(request: httpx.Request) -> httpx.Response:
        if "/live/json/events" not in str(request.url):
            return httpx.Response(404)
        number = int(request.url.params.get("page", "1"))
        return page_three() if number == 3 else _json(_page(number))

    return handler


@pytest.mark.asyncio
async def test_empty_last_advertised_page_without_meta_keeps_its_events(
    db_session, clemson_source, make_event
):
    from datetime import date, time

    from app.models.extraction_run import ExtractionRun

    later = make_event(
        clemson_source.city, website=clemson_source, title="Clemson talk 3-1",
        external_source_id="30031", start_date=date(2027, 1, 13), start_time=time(11),
        canonical_url="https://events.clemson.edu/event/30031-talk",
    )
    db_session.commit()
    with patched_http_fetch(_page_three_handler(lambda: _json({"data": []}))):
        result = await run_extraction(db_session, clemson_source, triggered_by_user_id=None)

    assert "pagination_stopped_at_unread_page:3:no_records_of_3_pages" in _warnings(result)
    run = db_session.get(ExtractionRun, result.run_id)
    assert not run.events_missing
    db_session.refresh(later)
    assert not later.is_cancelled and later.start_date == date(2027, 1, 13)


@pytest.mark.asyncio
async def test_page_that_says_the_listing_shrank_is_the_end(db_session, clemson_source):
    shrunk = {**_page(3), "data": [], "meta": {**_page(3)["meta"], "total_pages": 2}}
    with patched_http_fetch(_page_three_handler(lambda: _json(shrunk))):
        result = await run_extraction(db_session, clemson_source, triggered_by_user_id=None)
    assert not any("unread_page" in w for w in _warnings(result))


TRUNCATED = "invalid_json_apparent_truncation"


@pytest.mark.parametrize(
    ("body", "kind"),
    [
        ('{"meta": {"total_pages": 3}, "data": [{"title": "Cut', TRUNCATED),
        ('{"meta": {"total_pages": 3}, "data": [{"title": "Cut"}, \n  \n', TRUNCATED),
        # A raw newline inside a string early in a long body is a fault at
        # that point, not a truncation.
        ('{"data": [{"title": "Line\nbreak"}], "pad": "' + "x" * 200 + '"}', "invalid_json_at_"),
        ('Warning: something\n{"data": []}', "invalid_json_prefix"),
        ('{"data": []}{"data": []}', "invalid_json_extra_data"),
        ('{"data": [1, 2,, 3], "pad": "' + "x" * 80 + '"}', "invalid_json_at_"),
    ],
)
def test_unreadable_json_reason_says_where_it_broke_without_content(body, kind):
    from app.services.extraction_runs import _unread_page_reason

    response = make_response(body, final_url=FEED, content_type="application/json")
    reason = _unread_page_reason(
        response, 3, stated_here=None, stated_before=3, json_feed=True
    )
    assert reason.startswith(kind)
    assert f":{len(body.encode())}_bytes:encoding_none" in reason
    assert "Cut" not in reason and "Warning" not in reason


def test_invalid_utf8_inside_a_string_is_not_an_unreadable_body():
    from app.services.extraction_runs import _unread_page_reason

    body = b'{"meta": {"total_pages": 3}, "data": [], "note": "caf\xe9"}'
    response = make_response(body, final_url=FEED, content_type="application/json")
    reason = _unread_page_reason(
        response, 2, stated_here=None, stated_before=3, json_feed=True
    )
    # Decoded with replacement characters, so it parses: the page is reported
    # as empty within the stated count, not as broken JSON.
    assert reason == "no_records_of_3_pages"


@pytest.mark.parametrize(
    ("body", "headers", "expected"),
    [
        (__import__("zlib").compress(b'{"data": []}'), {}, "invalid_json_prefix_zlib"),
        (b"\x28\xb5\x2f\xfd" + b"\x00" * 20, {}, "invalid_json_prefix_zstd"),
        (b"<html>oops</html>", {}, "invalid_json_prefix_html"),
        (b"\x8b\x05\x80\x00\xff" * 4, {"Content-Encoding": "br"}, "invalid_json_prefix_binary"),
        (b"Warning: notice\n{}", {}, "invalid_json_prefix_text"),
    ],
)
def test_prefix_reason_names_how_the_body_starts_and_its_encoding(body, headers, expected):
    from app.services.extraction_runs import _unread_page_reason

    response = make_response(body, final_url=FEED, content_type="application/json",
                             headers=headers)
    reason = _unread_page_reason(
        response, 4, stated_here=None, stated_before=28, json_feed=True
    )
    assert reason.startswith(f"{expected}:{len(body)}_bytes:encoding_")
    assert reason.endswith("encoding_br" if headers else "encoding_none")
    assert "oops" not in reason and "Warning" not in reason


@pytest.mark.parametrize(
    ("header", "label"),
    [
        (None, "none"),
        ("gzip", "gzip"),
        ("gzip, br", "gzip-br"),
        ("X-GZIP", "x-gzip"),
        ("secret-token-abc", "unknown"),
        ("gzip, caf\u00e9", "gzip-unknown"),
    ],
)
def test_encoding_label_uses_only_known_coding_names(header, label):
    from app.services.extraction_runs import _encoding_label

    assert _encoding_label({"Content-Encoding": header} if header else {}) == label


def test_body_start_kind_checks_the_zlib_window_and_empty_bodies():
    from app.services.extraction_runs import _body_start_kind

    # CM 8 with a valid checksum but CINFO 8 (> 7) is not a zlib header.
    assert (0x88 * 256 + 0x1C) % 31 == 0
    assert _body_start_kind(b"\x88\x1c rest") != "zlib"
    assert _body_start_kind(__import__("zlib").compress(b"{}")) == "zlib"
    assert _body_start_kind(b"") == "empty"
    assert _body_start_kind(b"  \n") == "empty"


def test_still_gzip_reason_keeps_the_encoding_label():
    from app.services.extraction_runs import _unread_page_reason

    body = gzip.compress(b'{"data": []}')
    response = make_response(body, final_url=FEED, content_type="application/json",
                             headers={"Content-Encoding": "gzip"})
    reason = _unread_page_reason(response, 2, stated_here=None, stated_before=3, json_feed=True)
    assert reason == f"still_gzip:{len(body)}_bytes:encoding_gzip"
