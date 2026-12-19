from datetime import UTC, datetime, time, timedelta

import pytest

TODAY = datetime.now(UTC).date()
TOMORROW = TODAY + timedelta(days=1)


def _listing(city) -> str:
    """The public listing URL for a town.

    "/" is the town chooser and shows no events at all, so a test asserting an
    event is present there would fail, and one asserting it is absent would
    pass for the wrong reason.
    """
    return f"/city/{city.slug}"


def _visible_event(make_city, make_website, make_event, **event_overrides):
    city = make_city()
    website = make_website(city, is_active=True, approved_pattern={"pattern_name": "x"})
    event = make_event(
        city,
        website=website,
        start_date=event_overrides.pop("start_date", TOMORROW),
        **event_overrides,
    )
    return city, website, event


class TestStylesheetLoading:
    def test_stylesheet_link_present_on_homepage(self, client):
        resp = client.get("/")
        assert resp.status_code == 200
        assert '<link rel="stylesheet" href="/static/style.css" />' in resp.text

    def test_stylesheet_returns_200_with_css_content_type(self, client):
        resp = client.get("/static/style.css")
        assert resp.status_code == 200
        assert "text/css" in resp.headers["content-type"]


class TestHumanReadableDateTime:
    def test_homepage_card_shows_human_readable_date_and_time_not_raw_values(
        self, client, make_city, make_website, make_event
    ):
        city, _, event = _visible_event(
            make_city,
            make_website,
            make_event,
            title="Readable Date Event",
            start_date=TOMORROW,
            start_time=time(18, 0),
        )
        resp = client.get(_listing(city))
        assert resp.status_code == 200
        # The page also carries schema.org JSON-LD (an ItemList of its events),
        # where ISO 8601 dates are required; this is about what a person reads,
        # so exclude that block, as the detail-page test below does.
        import re as _re

        visible = _re.sub(
            r'<script type="application/ld\+json">.*?</script>', "", resp.text, flags=_re.S
        )
        assert "Readable Date Event" in visible
        assert event.start_date.isoformat() not in visible
        assert "18:00:00" not in visible
        assert "6:00 PM" in visible

    def test_detail_page_shows_human_readable_date_and_time_not_raw_values(
        self, client, make_city, make_website, make_event
    ):
        city, _, event = _visible_event(
            make_city,
            make_website,
            make_event,
            title="Readable Detail Event",
            start_date=TOMORROW,
            start_time=time(9, 30),
        )
        resp = client.get(f"/events/{event.id}")
        assert resp.status_code == 200
        # The page also carries schema.org JSON-LD, where an ISO 8601 date is
        # required; this is about what a person reads, so exclude that block.
        import re as _re

        visible = _re.sub(
            r'<script type="application/ld\+json">.*?</script>', "", resp.text, flags=_re.S
        )
        # <time datetime="..."> holds the ISO value for machines; readers see
        # only the words inside it.
        visible = _re.sub(r' datetime="[^"]*"', "", visible)
        assert event.start_date.isoformat() not in visible
        assert "09:30:00" not in visible
        assert "9:30 AM" in visible


class TestImageFallback:
    def test_event_with_image_renders_img_tag(self, client, make_city, make_website, make_event):
        city, _, event = _visible_event(
            make_city,
            make_website,
            make_event,
            title="Image Event",
            image_url="https://example.com/poster.jpg",
        )
        resp = client.get(_listing(city))
        assert f'<img src="{event.image_url}" alt=""' in resp.text
        assert "event-card-image-fallback" not in resp.text.split("Image Event")[0][-600:]

    def test_event_without_image_shows_no_picture(
        self, client, make_city, make_website, make_event
    ):
        city, _, event = _visible_event(
            make_city, make_website, make_event, title="No Image Event", image_url=None
        )
        resp = client.get(_listing(city))
        assert "No Image Event" in resp.text
        card = resp.text.split("No Image Event")[1].split("</a>")[0]
        assert "event-card-image" not in card

        detail = client.get(f"/events/{event.id}")
        assert "event-feature-noimage" in detail.text
        assert "event-detail-image" not in detail.text


class TestFilterValuesPreserved:
    def test_selected_filters_round_trip_into_form_controls(
        self, client, make_city, make_website, make_event, make_category
    ):
        city, website, event = _visible_event(make_city, make_website, make_event)
        category = make_category(name="Round Trip Category", slug="round-trip-category")
        make_event(city, website=website, category=category, start_date=TOMORROW)

        resp = client.get(
            f"{_listing(city)}?category_id={category.id}"
            f"&date_from={TOMORROW.isoformat()}&date_to={TOMORROW.isoformat()}&upcoming_only=1"
        )
        assert resp.status_code == 200
        # No city control: the town is pinned by the route.
        assert 'name="city_id"' not in resp.text
        assert f'value="{category.id}" selected' in resp.text
        assert f'value="{TOMORROW.isoformat()}"' in resp.text
        assert 'name="upcoming_only" value="1" checked' in resp.text


class TestEmptyState:
    def test_town_with_nothing_listed_says_so_without_clear_filters(self, client, make_city):
        city = make_city(name="Empty City", slug="empty-city")
        resp = client.get(_listing(city))
        assert resp.status_code == 200
        assert "Nothing listed in Empty City yet" in resp.text
        # Nothing is filtered, so there is nothing to clear.
        assert "No events match these filters" not in resp.text
        empty = resp.text.split('class="empty-state"', 1)[1].split("</div>", 1)[0]
        assert "Clear filters" not in empty
        assert 'href="/" class="filter-clear-link">Browse all towns' in resp.text
        assert 'role="status"' in resp.text

    def test_town_with_nothing_listed_points_to_nearby_towns(self, client, make_city):
        city = make_city(name="Empty City", slug="empty-city",
                         default_latitude=40.0, default_longitude=-86.0)
        make_city(name="Next Door", slug="next-door",
                  default_latitude=40.05, default_longitude=-86.0)
        resp = client.get(_listing(city))
        assert 'href="#nearby-towns-heading" class="filter-clear-link"' in resp.text

    def test_search_with_no_match_names_the_search(
        self, client, make_city, make_website, make_event
    ):
        city, _, _ = _visible_event(make_city, make_website, make_event, title="Present Event")
        resp = client.get(f"{_listing(city)}?q=zzzz")
        assert "No events match “zzzz”" in resp.text
        assert f'href="{_listing(city)}" class="filter-clear-link">Clear the search' in resp.text
        assert "No events match these filters" not in resp.text

    def test_search_text_is_escaped(self, client, make_city, make_website, make_event):
        city, _, _ = _visible_event(make_city, make_website, make_event, title="Present Event")
        resp = client.get(f"{_listing(city)}?q=%3Cb%3Ex%3C/b%3E")
        assert "<b>x</b>" not in resp.text
        assert "&lt;b&gt;x&lt;/b&gt;" in resp.text

    def test_filters_with_no_match_offer_clear_filters(
        self, client, make_city, make_website, make_event, make_category
    ):
        city, _, _ = _visible_event(make_city, make_website, make_event, title="Present Event")
        category = make_category(name="Unused", slug="unused")
        resp = client.get(f"{_listing(city)}?category_id={category.id}")
        assert "No events match these filters" in resp.text
        # Clearing returns to this town unfiltered, not to the chooser.
        assert f'href="{_listing(city)}" class="filter-clear-link"' in resp.text

    def test_empty_date_window_points_to_the_other_days(
        self, client, make_city, make_website, make_event
    ):
        city, _, _ = _visible_event(
            make_city, make_website, make_event, title="Later Event",
            start_date=TODAY + timedelta(days=20),
        )
        resp = client.get(f"{_listing(city)}/today")
        assert "Nothing listed for today yet" in resp.text
        assert "1 upcoming event in" in resp.text
        assert "See everything coming up in" in resp.text

    @pytest.mark.parametrize("view", ["", "map"])
    def test_page_past_the_end_links_back_to_page_one(
        self, client, make_city, make_website, make_event, make_category, view
    ):
        """The link goes to page one of the same list: the search, the other
        filters and the map view all survive, and the page it opens lists the
        events."""
        import html as _html
        import re as _re
        from urllib.parse import parse_qs, urlparse

        category = make_category(name="Kept Category", slug="kept-category")
        city, _, _ = _visible_event(
            make_city, make_website, make_event, title="Present Event", category=category
        )
        query = f"q=Present&category_id={category.id}&page=50"
        if view:
            query += f"&view={view}"
        resp = client.get(f"{_listing(city)}?{query}")
        assert "This page is past the end of the list" in resp.text
        href = _html.unescape(
            _re.search(r'<a href="([^"]+)" class="filter-clear-link">Back to the first page',
                       resp.text).group(1)
        )
        target = urlparse(href)
        params = parse_qs(target.query)
        assert target.path == _listing(city)
        assert params["q"] == ["Present"]
        assert params["category_id"] == [str(category.id)]
        assert "page" not in params
        assert params.get("view") == (["map"] if view else None)

        first = client.get(href)
        assert first.status_code == 200
        assert "past the end of the list" not in first.text
        assert "Present Event" in first.text
        assert ('id="event-map"' in first.text) == bool(view)

    def test_events_present_hides_empty_state(self, client, make_city, make_website, make_event):
        city, _, _ = _visible_event(make_city, make_website, make_event, title="Present Event")
        resp = client.get(_listing(city))
        assert "No events match these filters" not in resp.text
        assert "Nothing listed in" not in resp.text


class TestResultsHeadingNamesTheSearch:
    def test_heading_names_the_search(self, client, make_city, make_website, make_event):
        city, _, _ = _visible_event(make_city, make_website, make_event, title="Jazz Night")
        resp = client.get(f"{_listing(city)}?q=jazz")
        assert '1 event <span class="results-query">for “jazz”</span>' in resp.text

    def test_heading_without_search_is_just_the_count(
        self, client, make_city, make_website, make_event
    ):
        city, _, _ = _visible_event(make_city, make_website, make_event, title="Jazz Night")
        resp = client.get(_listing(city))
        assert 'class="results-query"' not in resp.text


class TestBrokenPictureFallback:
    def test_public_pages_load_the_picture_fallback(self, client):
        resp = client.get("/")
        assert '<script src="/static/js/image-fallback.js" defer></script>' in resp.text
        assert client.get("/static/js/image-fallback.js").status_code == 200


class TestTimeZoneShown:
    def test_card_and_detail_show_the_towns_time_zone(
        self, client, make_city, make_website, make_event
    ):
        from datetime import date

        city = make_city(name="Bloomington", slug="bloomington-in",
                         timezone="America/Indiana/Indianapolis")
        website = make_website(city, is_active=True, approved_pattern={"pattern_name": "x"})
        summer = date(TODAY.year + 1, 7, 10)
        event = make_event(city, website=website, title="Zone Event",
                           start_date=summer, start_time=time(19, 0))

        listing = client.get(_listing(city)).text
        assert '7:00 PM <span class="event-tz">EDT</span>' in listing
        detail = client.get(f"/events/{event.id}").text
        assert '7:00 PM</time> <span class="event-tz">EDT</span>' in detail

    def test_no_zone_shown_for_an_unconfigured_town_or_untimed_event(
        self, client, make_city, make_website, make_event
    ):
        city, _, event = _visible_event(
            make_city, make_website, make_event, title="UTC Event", start_time=time(19, 0)
        )
        assert 'class="event-tz"' not in client.get(_listing(city)).text
        assert 'class="event-tz"' not in client.get(f"/events/{event.id}").text


class TestTownNamedOnceOnCards:
    def test_card_names_the_town_when_the_venue_does_not(
        self, client, make_city, make_website, make_event
    ):
        city = make_city(name="Bloomington", slug="bloomington-in")
        website = make_website(city, is_active=True, approved_pattern={"pattern_name": "x"})
        make_event(city, website=website, title="Campus Talk", venue="Assembly Hall",
                   start_date=TOMORROW)
        page = client.get(_listing(city)).text
        card = page.split("<h3>Campus Talk</h3>", 1)[1].split("</a>", 1)[0]
        assert "<span>Assembly Hall</span>" in card
        assert card.count("Bloomington") == 1

    def test_card_does_not_repeat_a_town_the_venue_already_names(
        self, client, make_city, make_website, make_event
    ):
        city = make_city(name="Bloomington", slug="bloomington-in")
        website = make_website(city, is_active=True, approved_pattern={"pattern_name": "x"})
        make_event(city, website=website, title="Jazz Night",
                   venue="The Bluebird, Bloomington", start_date=TOMORROW)
        page = client.get(_listing(city)).text
        card = page.split("<h3>Jazz Night</h3>", 1)[1].split("</a>", 1)[0]
        assert card.count("Bloomington") == 1


class TestMultiDayGroupHeadings:
    """Running ("Until") events sort first; when a page has any, each group
    gets a small heading so the switch to dated events is clear."""

    def _town(self, make_city, make_website):
        city = make_city(name="Ithaca", slug="ithaca-ny")
        website = make_website(city, is_active=True, approved_pattern={"pattern_name": "x"})
        return city, website

    def test_both_headings_when_page_has_both_groups(
        self, client, make_city, make_website, make_event
    ):
        city, website = self._town(make_city, make_website)
        make_event(city, website=website, title="Lantern Exhibit",
                   canonical_url="https://example.com/a",
                   start_date=TODAY - timedelta(days=5), end_date=TODAY + timedelta(days=5))
        make_event(city, website=website, title="Poetry Reading",
                   canonical_url="https://example.com/b",
                   start_date=TODAY + timedelta(days=2))
        page = client.get(_listing(city)).text
        multi = page.index('id="events-multi-day">Multi-day events</h3>')
        single = page.index('id="events-single-day">Single-day events</h3>')
        assert multi < page.index("<h3>Lantern Exhibit</h3>") < single
        assert single < page.index("<h3>Poetry Reading</h3>")
        assert page.count('class="event-grid event-grid-grouped"') == 2

    def test_no_headings_without_running_events(
        self, client, make_city, make_website, make_event
    ):
        city, website = self._town(make_city, make_website)
        make_event(city, website=website, title="Poetry Reading",
                   start_date=TODAY + timedelta(days=2))
        page = client.get(_listing(city)).text
        assert "<h3>Poetry Reading</h3>" in page
        assert "event-group-heading" not in page
        assert '<ol class="event-grid" aria-labelledby="results">' in page

    def test_only_multi_day_heading_when_every_event_is_running(
        self, client, make_city, make_website, make_event
    ):
        city, website = self._town(make_city, make_website)
        make_event(city, website=website, title="Lantern Exhibit",
                   start_date=TODAY - timedelta(days=5), end_date=TODAY + timedelta(days=5))
        page = client.get(_listing(city)).text
        assert "Multi-day events</h3>" in page
        assert "Single-day events" not in page
