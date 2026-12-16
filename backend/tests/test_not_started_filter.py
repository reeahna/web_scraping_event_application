"""The "Not started yet" filter (query parameter upcoming_only=1).

It keeps only events that have not begun in their own town, on top of the
default rule that hides ended events. Each test pins the clock
(public_events._utcnow) to a Bloomington wall-clock time.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

import pytest

from app.repositories import public_events
from app.repositories.public_events import list_public_events, town_today

INDY = "America/Indiana/Indianapolis"
LA = "America/Los_Angeles"

# Friday Nov 20 2026 (EST, UTC-5).
FRI = date(2026, 11, 20)
THU = FRI - timedelta(days=1)
SAT = FRI + timedelta(days=1)


def _at(monkeypatch, moment: datetime) -> None:
    monkeypatch.setattr(public_events, "_utcnow", lambda: moment)


def _indy_local(day: date, hour: int, minute: int = 0) -> datetime:
    midnight = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return midnight + timedelta(hours=hour + 5, minutes=minute)


@pytest.fixture
def town(make_city, make_website):
    city = make_city(name="Bloomington", slug="bloomington-in", timezone=INDY)
    site = make_website(
        city, name="IU", is_active=True, approved_pattern={"pattern_name": "livewhale_json"}
    )
    return city, site


_urls = iter(range(10_000))


def _event(make_event, town, title, **values):
    city, site = town
    return make_event(
        city, website=site, title=title, canonical_url=f"https://x/{next(_urls)}", **values
    )


def _listed(db_session, city, *, not_started: bool) -> set[str]:
    events, _, _ = list_public_events(
        db_session, today=town_today(city), city_id=city.id, upcoming_only=not_started
    )
    return {e.title for e in events}


@pytest.fixture
def friday_4pm(monkeypatch, make_event, town):
    """The table from the findings doc, viewed on Friday at 4 PM in Bloomington."""
    _event(make_event, town, "Tomorrow", start_date=SAT, start_time=time(19))
    _event(make_event, town, "Later today", start_date=FRI, start_time=time(19))
    _event(make_event, town, "Under way", start_date=FRI, start_time=time(14),
           end_time=time(18))
    _event(make_event, town, "Ended", start_date=FRI, start_time=time(10),
           end_time=time(12))
    _event(make_event, town, "Started, no end time", start_date=FRI, start_time=time(15))
    _event(make_event, town, "No time today", start_date=FRI)
    _event(make_event, town, "Midnight means no time", start_date=FRI, start_time=time(0))
    _event(make_event, town, "All day today", start_date=FRI, all_day=True)
    _event(make_event, town, "Festival day 2 of 3", start_date=THU, end_date=SAT)
    _event(make_event, town, "Starts at 4 PM sharp", start_date=FRI, start_time=time(16))
    _at(monkeypatch, _indy_local(FRI, 16))


def test_not_started_yet_rule(db_session, town, friday_4pm):
    city, _ = town
    assert _listed(db_session, city, not_started=True) == {
        "Tomorrow",
        "Later today",
        "No time today",
        "Midnight means no time",
    }


def test_default_listing_is_unchanged(db_session, town, friday_4pm):
    city, _ = town
    assert _listed(db_session, city, not_started=False) == {
        "Tomorrow",
        "Later today",
        "Under way",
        "Started, no end time",
        "No time today",
        "Midnight means no time",
        "All day today",
        "Festival day 2 of 3",
        "Starts at 4 PM sharp",
    }


def test_event_drops_out_the_minute_it_starts(monkeypatch, db_session, make_event, town):
    city, _ = town
    _event(make_event, town, "Seven o'clock", start_date=FRI, start_time=time(19))
    _at(monkeypatch, _indy_local(FRI, 18, 59))
    assert _listed(db_session, city, not_started=True) == {"Seven o'clock"}
    _at(monkeypatch, _indy_local(FRI, 19, 0))
    assert _listed(db_session, city, not_started=True) == set()
    assert _listed(db_session, city, not_started=False) == {"Seven o'clock"}


def test_overnight_show_already_under_way_is_left_out(
    monkeypatch, db_session, make_event, town
):
    city, _ = town
    _event(make_event, town, "Late show", start_date=FRI, start_time=time(22),
           end_time=time(2))
    _at(monkeypatch, _indy_local(FRI, 21))
    assert _listed(db_session, city, not_started=True) == {"Late show"}
    # 1 AM Saturday: still on, so the default listing keeps it, but it started.
    _at(monkeypatch, _indy_local(SAT, 1))
    assert _listed(db_session, city, not_started=False) == {"Late show"}
    assert _listed(db_session, city, not_started=True) == set()


def test_uses_the_town_clock_not_utc(monkeypatch, db_session, make_event, town):
    city, _ = town
    _event(make_event, town, "Eight PM", start_date=FRI, start_time=time(20))
    # 7:30 PM in Bloomington is 00:30 UTC on Saturday; it has not started yet.
    _at(monkeypatch, _indy_local(FRI, 19, 30))
    assert _listed(db_session, city, not_started=True) == {"Eight PM"}


def test_event_in_another_zone_uses_its_own_clock(
    monkeypatch, db_session, make_event, town
):
    city, _ = town
    # Stored in Pacific time: 6 PM there is 9 PM in Bloomington.
    _event(make_event, town, "West coast stream", start_date=FRI, start_time=time(18),
           timezone=LA)
    _at(monkeypatch, _indy_local(FRI, 20))  # 5 PM Pacific
    assert _listed(db_session, city, not_started=True) == {"West coast stream"}
    _at(monkeypatch, _indy_local(FRI, 21, 30))  # 6:30 PM Pacific
    assert _listed(db_session, city, not_started=True) == set()


def test_town_page_label_and_filter(client, monkeypatch, db_session, make_event, town):
    city, _ = town
    _event(make_event, town, "Later today", start_date=FRI, start_time=time(19))
    _event(make_event, town, "Under way", start_date=FRI, start_time=time(14),
           end_time=time(18))
    _at(monkeypatch, _indy_local(FRI, 16))
    page = client.get(f"/city/{city.slug}?upcoming_only=1")
    assert page.status_code == 200
    assert "Not started yet" in page.text
    assert "Upcoming only" not in page.text
    assert "Later today" in page.text
    assert "Under way" not in page.text
