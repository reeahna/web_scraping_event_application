"""Sharing an event to social platforms from its public page."""

import html
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

TOMORROW = datetime.now(UTC).date() + timedelta(days=1)


def _event(make_city, make_website, make_event, **overrides):
    city = make_city()
    website = make_website(city, is_active=True, approved_pattern={"pattern_name": "x"})
    return city, make_event(city, website=website, start_date=TOMORROW, **overrides)


def _share_links(page: str) -> dict[str, str]:
    block = page.split('class="event-share"', 1)[1].split("</div>", 1)[0]
    return {
        key: html.unescape(href)
        for key, href in re.findall(r'class="share-pill share-(\w+)" href="([^"]+)"', block)
    }


class TestShareRow:
    def test_signed_out_visitor_gets_share_links(
        self, client, make_city, make_website, make_event
    ):
        _, event = _event(make_city, make_website, make_event, title="Jazz & Blues Night")
        page = client.get(f"/events/{event.id}").text

        links = _share_links(page)
        assert set(links) == {
            "x", "facebook", "bluesky", "linkedin", "reddit", "whatsapp", "email"
        }
        assert '/static/js/event-share.js' in page
        # The JS-only buttons start hidden so they never appear dead without JS.
        assert re.search(r'class="share-pill share-native" hidden', page)
        assert re.search(r'class="share-pill share-copy" hidden', page)

    def test_links_carry_the_configured_event_url_and_title(
        self, client, make_city, make_website, make_event
    ):
        city, event = _event(make_city, make_website, make_event, title="Jazz & Blues Night")
        page = client.get(f"/events/{event.id}").text
        links = _share_links(page)

        canonical = re.search(r'<link rel="canonical" href="([^"]+)"', page)
        event_url = (
            html.unescape(canonical.group(1)) if canonical else f"/events/{event.id}"
        )
        assert event_url.endswith(f"/events/{event.id}")

        x = parse_qs(urlsplit(links["x"]).query)
        assert x["url"] == [event_url]
        assert x["text"][0].startswith("Jazz & Blues Night")
        assert city.name in x["text"][0]

        assert parse_qs(urlsplit(links["facebook"]).query)["u"] == [event_url]
        assert parse_qs(urlsplit(links["linkedin"]).query)["url"] == [event_url]
        assert parse_qs(urlsplit(links["reddit"]).query)["title"] == ["Jazz & Blues Night"]
        assert event_url in parse_qs(urlsplit(links["whatsapp"]).query)["text"][0]
        assert links["email"].startswith("mailto:?")
        assert event_url in parse_qs(urlsplit(links["email"]).query)["body"][0]

    def test_share_url_ignores_the_request_host(
        self, client, make_city, make_website, make_event
    ):
        _, event = _event(make_city, make_website, make_event)
        page = client.get(f"/events/{event.id}", headers={"Host": "evil.example"}).text
        assert "evil.example" not in page.split('class="event-share"', 1)[1]

    def test_external_share_links_open_in_new_tab_safely(
        self, client, make_city, make_website, make_event
    ):
        _, event = _event(make_city, make_website, make_event)
        page = client.get(f"/events/{event.id}").text
        block = page.split('class="event-share"', 1)[1].split("</div>", 1)[0]
        for tag in re.findall(r'<a class="share-pill share-(?!email)\w+"[^>]*>', block):
            assert 'target="_blank"' in tag
            assert 'rel="noopener noreferrer"' in tag


class TestSocialPreview:
    def test_event_image_is_the_preview_image(
        self, client, make_city, make_website, make_event
    ):
        _, event = _event(
            make_city, make_website, make_event, image_url="https://example.com/poster.jpg"
        )
        page = client.get(f"/events/{event.id}").text
        assert '<meta property="og:image" content="https://example.com/poster.jpg"' in page
        assert '<meta name="twitter:card" content="summary_large_image"' in page


class TestShareTextVenue:
    """The share text names the venue people will go to, so a post reads on
    its own: title, day, venue, town."""

    def test_venue_sits_between_the_date_and_the_town(
        self, client, make_city, make_website, make_event
    ):
        city, event = _event(
            make_city, make_website, make_event,
            title="Jazz Night", venue="Buskirk-Chumley Theater",
        )
        page = client.get(f"/events/{event.id}").text
        text = parse_qs(urlsplit(_share_links(page)["x"]).query)["text"][0]

        parts = text.split(" · ")
        assert parts[0] == "Jazz Night"
        assert parts[2:] == ["Buskirk-Chumley Theater", city.name]
        # The native share sheet gets the same line.
        assert f'data-share-text="{html.escape(text)}"' in page

    def test_administrator_venue_correction_wins(
        self, client, make_city, make_website, make_event
    ):
        _, event = _event(
            make_city, make_website, make_event,
            venue="Scraped Hall", corrected_venue="Corrected Auditorium",
        )
        page = client.get(f"/events/{event.id}").text
        text = parse_qs(urlsplit(_share_links(page)["x"]).query)["text"][0]
        assert "Corrected Auditorium" in text
        assert "Scraped Hall" not in text

    def test_missing_or_placeholder_venue_is_left_out(
        self, make_city, make_website, make_event
    ):
        from app.services.seo import event_share_text

        city = make_city()
        website = make_website(city, is_active=True, approved_pattern={"pattern_name": "x"})
        for venue in (None, "", "  ", "Venue TBD", "TBA"):
            event = make_event(
                city, website=website, title="Talk", start_date=TOMORROW, venue=venue
            )
            parts = event_share_text(event).split(" · ")
            assert len(parts) == 3, venue
            assert parts[0] == "Talk" and parts[2] == city.name, venue

    def test_all_seven_platforms_and_both_buttons_remain(
        self, client, make_city, make_website, make_event
    ):
        _, event = _event(make_city, make_website, make_event, venue="Hall")
        page = client.get(f"/events/{event.id}").text
        assert set(_share_links(page)) == {
            "x", "facebook", "bluesky", "linkedin", "reddit", "whatsapp", "email"
        }
        assert "share-native" in page and "share-copy" in page


def _vevents(body: bytes):
    from icalendar import Calendar

    calendar = Calendar.from_ical(body)
    return calendar, [c for c in calendar.walk() if c.name == "VEVENT"]


class TestAddToCalendar:
    """/events/{id}/event.ics: one event, the same entry the town feed holds."""

    def test_event_page_links_to_its_own_calendar_file(
        self, client, make_city, make_website, make_event
    ):
        _, event = _event(make_city, make_website, make_event)
        page = client.get(f"/events/{event.id}").text
        assert re.search(
            rf'<a href="/events/{event.id}/event.ics" class="nav-button event-add-calendar"'
            rf' download="event-{event.id}.ics">',
            page,
        )
        assert "Add to calendar" in page

    def test_timed_event_in_its_own_zone_with_corrections(
        self, client, make_city, make_website, make_event
    ):
        from datetime import time

        city = make_city(timezone="America/Indiana/Indianapolis")
        website = make_website(city, is_active=True, approved_pattern={"pattern_name": "x"})
        other = make_event(city, website=website, title="Not me", start_date=TOMORROW)
        event = make_event(
            city, website=website, title="Jazz Night", start_date=TOMORROW,
            start_time=time(19, 30), end_time=time(21, 0),
            timezone="America/Indiana/Indianapolis",
            venue="Old Hall", corrected_venue="Buskirk-Chumley Theater",
            corrected_address="114 E Kirkwood Ave",
        )

        resp = client.get(f"/events/{event.id}/event.ics")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/calendar")
        assert resp.headers["content-disposition"] == (
            f'attachment; filename="event-{event.id}.ics"'
        )
        calendar, items = _vevents(resp.content)
        assert str(calendar["method"]) == "PUBLISH"
        assert len(items) == 1  # only this event, not the town
        item = items[0]
        assert str(item["summary"]) == "Jazz Night"
        assert "Not me" not in resp.text and str(other.id) not in str(item["uid"])
        start = item["dtstart"].dt
        assert (start.date(), start.hour, start.minute) == (TOMORROW, 19, 30)
        assert str(start.tzinfo) == "America/Indiana/Indianapolis"
        assert (item["dtend"].dt.hour, item["dtend"].dt.minute) == (21, 0)
        assert str(item["location"]) == "Buskirk-Chumley Theater, 114 E Kirkwood Ave"
        assert str(item["url"]).endswith(f"/events/{event.id}")
        assert "BEGIN:VTIMEZONE" in resp.text

    def test_all_day_multi_day_event_uses_dates(
        self, client, make_city, make_website, make_event
    ):
        from datetime import date, timedelta

        _, event = _event(
            make_city, make_website, make_event,
            all_day=True, end_date=TOMORROW + timedelta(days=2),
        )
        _, (item,) = _vevents(client.get(f"/events/{event.id}/event.ics").content)
        assert item["dtstart"].dt == TOMORROW
        assert type(item["dtstart"].dt) is date
        # iCalendar's end date is exclusive: the day after the last day.
        assert item["dtend"].dt == TOMORROW + timedelta(days=3)
        assert "not announced" not in str(item["description"])

    def test_timed_multi_day_event_runs_to_its_last_day(
        self, client, make_city, make_website, make_event
    ):
        from datetime import time, timedelta

        _, event = _event(
            make_city, make_website, make_event,
            start_time=time(10, 0), end_time=time(16, 0),
            end_date=TOMORROW + timedelta(days=1),
        )
        _, (item,) = _vevents(client.get(f"/events/{event.id}/event.ics").content)
        assert item["dtstart"].dt.date() == TOMORROW
        assert item["dtend"].dt.date() == TOMORROW + timedelta(days=1)
        assert item["dtend"].dt.hour == 16

    def test_time_tbd_is_a_dated_entry_that_says_so(
        self, client, make_city, make_website, make_event
    ):
        from datetime import date

        _, event = _event(make_city, make_website, make_event, all_day=False)
        _, (item,) = _vevents(client.get(f"/events/{event.id}/event.ics").content)
        assert type(item["dtstart"].dt) is date
        assert str(item["description"]).startswith("Start time not announced yet.")

    def test_unknown_zone_falls_back_to_the_town(
        self, client, make_city, make_website, make_event
    ):
        from datetime import time

        city = make_city(timezone="America/Chicago")
        website = make_website(city, is_active=True, approved_pattern={"pattern_name": "x"})
        event = make_event(
            city, website=website, start_date=TOMORROW, start_time=time(18, 0),
            timezone="Mars/Olympus_Mons",
        )
        resp = client.get(f"/events/{event.id}/event.ics")
        assert resp.status_code == 200
        _, (item,) = _vevents(resp.content)
        assert str(item["dtstart"].dt.tzinfo) == "America/Chicago"
        assert item["dtstart"].dt.hour == 18

    def test_hidden_archived_past_and_missing_events_are_404(
        self, client, make_city, make_website, make_event
    ):
        from datetime import timedelta

        city = make_city()
        website = make_website(city, is_active=True, approved_pattern={"pattern_name": "x"})
        hidden = make_event(city, website=website, start_date=TOMORROW, is_active=False)
        archived = make_event(city, website=website, start_date=TOMORROW, archived=True)
        past = make_event(
            city, website=website, start_date=TOMORROW - timedelta(days=30)
        )
        for event_id in (hidden.id, archived.id, past.id, 999_999):
            # Same answer as the event page itself.
            page = client.get(f"/events/{event_id}")
            ics = client.get(f"/events/{event_id}/event.ics")
            assert page.status_code == ics.status_code == 404, event_id
            ics_html = client.get(
                f"/events/{event_id}/event.ics", headers={"Accept": "text/html"}
            )
            assert ics_html.status_code == 404
            assert "text/html" in ics_html.headers["content-type"]
        bad_id = client.get("/events/abc/event.ics", headers={"Accept": "text/html"})
        assert bad_id.status_code == 404

    def test_town_feed_entry_matches_the_single_download(
        self, client, make_city, make_website, make_event
    ):
        from datetime import time

        city = make_city(slug="match-town", timezone="America/New_York")
        website = make_website(city, is_active=True, approved_pattern={"pattern_name": "x"})
        event = make_event(
            city, website=website, start_date=TOMORROW, start_time=time(20, 0),
            venue="Hall",
        )
        _, (single,) = _vevents(client.get(f"/events/{event.id}/event.ics").content)
        _, feed = _vevents(client.get("/city/match-town/events.ics").content)
        (same,) = [c for c in feed if str(c["uid"]) == str(single["uid"])]
        for key in ("summary", "location", "url", "description"):
            assert str(same[key]) == str(single[key]), key
        assert same["dtstart"].dt == single["dtstart"].dt


class TestMidnightMeansTimeUnknown:
    """Several sources give 00:00 when they have no time; the rest of the app
    reads it that way, so calendar files do too, in both download paths."""

    def _entries(self, client, event, slug):
        _, (single,) = _vevents(client.get(f"/events/{event.id}/event.ics").content)
        _, feed = _vevents(client.get(f"/city/{slug}/events.ics").content)
        (in_feed,) = [c for c in feed if str(c["uid"]) == str(single["uid"])]
        return single, in_feed

    def _town(self, make_city, make_website, slug):
        city = make_city(slug=slug, timezone="America/Indiana/Indianapolis")
        website = make_website(city, is_active=True, approved_pattern={"pattern_name": "x"})
        return city, website

    def test_bare_midnight_start_is_a_dated_entry_with_the_note(
        self, client, make_city, make_website, make_event
    ):
        from datetime import date, time

        city, website = self._town(make_city, make_website, "midnight-a")
        for end_time in (None, time(0, 0)):
            event = make_event(
                city, website=website, start_date=TOMORROW, start_time=time(0, 0),
                end_time=end_time, title=f"Midnight {end_time}",
            )
            for item in self._entries(client, event, "midnight-a"):
                assert type(item["dtstart"].dt) is date, end_time
                assert item["dtstart"].dt == TOMORROW
                assert "dtend" not in item
                assert str(item["description"]).startswith("Start time not announced yet.")

    def test_midnight_with_a_real_end_time_stays_timed(
        self, client, make_city, make_website, make_event
    ):
        from datetime import time

        city, website = self._town(make_city, make_website, "midnight-b")
        event = make_event(
            city, website=website, start_date=TOMORROW, start_time=time(0, 0),
            end_time=time(2, 0), end_date=TOMORROW,
        )
        for item in self._entries(client, event, "midnight-b"):
            assert (item["dtstart"].dt.date(), item["dtstart"].dt.hour) == (TOMORROW, 0)
            assert item["dtend"].dt.hour == 2
            assert "not announced" not in str(item["description"])

    def test_genuine_timed_and_all_day_events_are_unchanged(
        self, client, make_city, make_website, make_event
    ):
        from datetime import date, time

        city, website = self._town(make_city, make_website, "midnight-c")
        timed = make_event(
            city, website=website, start_date=TOMORROW, start_time=time(0, 30),
            title="Late show",
        )
        all_day = make_event(
            city, website=website, start_date=TOMORROW, start_time=time(0, 0),
            all_day=True, title="Festival",
        )
        for item in self._entries(client, timed, "midnight-c"):
            assert (item["dtstart"].dt.hour, item["dtstart"].dt.minute) == (0, 30)
            assert "not announced" not in str(item["description"])
        for item in self._entries(client, all_day, "midnight-c"):
            assert type(item["dtstart"].dt) is date
            assert "not announced" not in str(item["description"])
