"""The same event listed by several sources shows once on the public site."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

from app.repositories.public_events import (
    get_public_event,
    list_public_events,
    list_public_sources,
    public_event_ids,
    upcoming_counts_by_city,
)
from app.services.fingerprints import title_key

TODAY = datetime.now(UTC).date()
TOMORROW = TODAY + timedelta(days=1)


def _site(make_website, city, name):
    return make_website(
        city, name=name, is_active=True, approved_pattern={"pattern_name": "static_html"},
        source_display_name=name,
    )


def _setup(make_city, make_website):
    city = make_city()
    return city, _site(make_website, city, "Theatre"), _site(make_website, city, "Visitors Bureau")


def _event(make_event, city, site, title, url, **values):
    return make_event(
        city, website=site, title=title, canonical_url=url,
        normalized_title=title_key(title), start_date=values.pop("start_date", TOMORROW),
        **values,
    )


def _listed(db_session, **filters):
    events, total, _ = list_public_events(db_session, today=TODAY, **filters)
    assert total == len(events)
    return [(e.title, e.website_id) for e in events]


def test_title_key_ignores_case_punctuation_and_entities():
    assert title_key("HEIST!") == title_key("Heist") == "heist"
    assert title_key("Rock &amp; Roll Night") == title_key("Rock and Roll Night")
    assert title_key("Don&#8217;t Drop the Ball") == title_key("Don’t Drop the Ball")
    assert title_key("Café Tacuba") == "cafe tacuba"


def test_same_event_from_two_sources_is_listed_once(
    db_session, make_city, make_website, make_event
):
    city, theatre, bureau = _setup(make_city, make_website)
    first = _event(make_event, city, theatre, "Heist", "https://theatre/heist")
    _event(make_event, city, bureau, "HEIST!", "https://bureau/heist",
           venue="Waldron Arts Center", start_time=time(0, 0))
    _event(make_event, city, bureau, "Other Show", "https://bureau/other")

    assert _listed(db_session) == [("Heist", theatre.id), ("Other Show", bureau.id)]
    assert upcoming_counts_by_city(db_session, today=TODAY) == {city.id: 2}
    assert first.id in public_event_ids(db_session, today=TODAY, limit=10)
    assert len(public_event_ids(db_session, today=TODAY, limit=10)) == 2


def test_the_hidden_copy_stays_reachable(db_session, make_city, make_website, make_event):
    city, theatre, bureau = _setup(make_city, make_website)
    _event(make_event, city, theatre, "Heist", "https://theatre/heist")
    copy = _event(make_event, city, bureau, "Heist", "https://bureau/heist")

    # At its own URL, and under its own source's filter.
    assert get_public_event(db_session, copy.id, today=TODAY) is not None
    assert _listed(db_session, source_id=bureau.id) == [("Heist", bureau.id)]
    assert {s.id for s in list_public_sources(db_session, today=TODAY)} == {
        theatre.id, bureau.id,
    }


def test_two_showings_at_different_times_both_stay(
    db_session, make_city, make_website, make_event
):
    city, theatre, _ = _setup(make_city, make_website)
    _event(make_event, city, theatre, "Annie", "https://theatre/annie-2pm", start_time=time(14))
    _event(make_event, city, theatre, "Annie", "https://theatre/annie-7pm", start_time=time(19))

    assert len(_listed(db_session)) == 2


def test_different_days_or_towns_are_not_repeats(
    db_session, make_city, make_website, make_event
):
    city, theatre, bureau = _setup(make_city, make_website)
    other_city = make_city(name="Other Town", slug="other-town")
    other_site = _site(make_website, other_city, "Other Theatre")
    _event(make_event, city, theatre, "Annie", "https://theatre/annie-1")
    _event(make_event, city, bureau, "Annie", "https://bureau/annie-2",
           start_date=TOMORROW + timedelta(days=1))
    _event(make_event, other_city, other_site, "Annie", "https://other/annie")

    assert len(_listed(db_session)) == 3


def test_a_hidden_earlier_copy_does_not_hide_the_visible_one(
    db_session, make_city, make_website, make_event
):
    city, theatre, bureau = _setup(make_city, make_website)
    _event(make_event, city, theatre, "Heist", "https://theatre/heist", is_active=False)
    _event(make_event, city, bureau, "Heist", "https://bureau/heist")

    assert _listed(db_session) == [("Heist", bureau.id)]


def test_a_filter_that_drops_the_kept_copy_shows_the_other_one(
    db_session, make_city, make_website, make_event, make_category
):
    city, theatre, bureau = _setup(make_city, make_website)
    music = make_category(name="Probe Music", slug="probe-music")
    arts = make_category(name="Probe Arts", slug="probe-arts")
    _event(make_event, city, theatre, "Jazz Night", "https://theatre/jazz", category=music)
    _event(make_event, city, bureau, "Jazz Night!", "https://bureau/jazz", category=arts)

    assert _listed(db_session) == [("Jazz Night", theatre.id)]
    # Each filter removes the theatre's copy; the bureau's must take its place
    # rather than the event vanishing.
    for filters in (
        {"exclude_source_ids": (theatre.id,)},
        {"category_id": arts.id},
        {"exclude_category_ids": (music.id,)},
        {"search": "Night!"},
    ):
        assert _listed(db_session, **filters) == [("Jazz Night!", bureau.id)], filters


def _run(make_event, city, site, title, url, start, days, **values):
    return _event(
        make_event, city, site, title, url, start_date=TODAY + timedelta(days=start),
        end_date=TODAY + timedelta(days=start + days), start_time=time(17), **values,
    )


def test_an_exhibition_published_once_per_open_day_is_listed_once(
    db_session, make_city, make_website, make_event
):
    # events.iu.edu lists "Beyond Gray Walls" once per open day, each copy with
    # its own eight-week run.
    city, museum, _ = _setup(make_city, make_website)
    first = _run(make_event, city, museum, "Beyond Gray Walls", "https://iu/1", -15, 56,
                 venue="MAXWELL HALL")
    _run(make_event, city, museum, "Beyond Gray Walls", "https://iu/2", -12, 56,
         venue="Maxwell Hall")
    _run(make_event, city, museum, "Beyond Gray Walls", "https://iu/3", -9, 56,
         venue="MAXWELL HALL")

    assert _listed(db_session) == [("Beyond Gray Walls", museum.id)]
    assert upcoming_counts_by_city(db_session, today=TODAY) == {city.id: 1}
    assert public_event_ids(db_session, today=TODAY, limit=10) == [first.id]


def test_a_later_copy_shows_once_the_earlier_run_has_ended(
    db_session, make_city, make_website, make_event
):
    city, gallery, _ = _setup(make_city, make_website)
    _run(make_event, city, gallery, "Ozolins and Nelson", "https://soag/1", -31, 30)
    _run(make_event, city, gallery, "Ozolins and Nelson", "https://soag/2", -28, 30)

    assert _listed(db_session) == [("Ozolins and Nelson", gallery.id)]
    [shown] = list_public_events(db_session, today=TODAY)[0]
    assert shown.canonical_url == "https://soag/2"


def test_separate_runs_and_other_venues_both_stay(
    db_session, make_city, make_website, make_event
):
    city, gallery, bureau = _setup(make_city, make_website)
    # Two camps of the same name a week apart: the runs do not overlap.
    _run(make_event, city, gallery, "Winter Camp", "https://camp/1", 1, 4)
    _run(make_event, city, gallery, "Winter Camp", "https://camp/2", 8, 4)
    # The same title at two venues at once.
    _run(make_event, city, bureau, "Holiday Lights", "https://lights/park", 1, 20,
         venue="Bryan Park")
    _run(make_event, city, bureau, "Holiday Lights", "https://lights/zoo", 2, 20,
         venue="City Zoo")

    assert len(_listed(db_session)) == 4


def test_a_one_day_event_inside_a_run_stays(
    db_session, make_city, make_website, make_event
):
    city, gallery, _ = _setup(make_city, make_website)
    _run(make_event, city, gallery, "Open Studio", "https://studio/run", -2, 30)
    _event(make_event, city, gallery, "Open Studio", "https://studio/day",
           start_date=TOMORROW, start_time=time(19))

    assert len(_listed(db_session)) == 2


def test_overlapping_runs_from_different_sources_times_or_venues_stay(
    db_session, make_city, make_website, make_event
):
    # Review of #190: only copies of one long run collapse.
    city, gallery, bureau = _setup(make_city, make_website)
    _run(make_event, city, gallery, "Winter Camp", "https://gallery/camp", 1, 20, venue="Hall")
    # Another source's listing of a same-named run.
    _run(make_event, city, bureau, "Winter Camp", "https://bureau/camp", 2, 20, venue="Hall")
    # A morning session and an evening session of the same camp.
    _event(make_event, city, gallery, "Winter Camp", "https://gallery/camp-am",
           start_date=TODAY + timedelta(days=1), end_date=TODAY + timedelta(days=21),
           start_time=time(9), venue="Hall")
    # A copy with no venue does not hide a run at a known venue, or the reverse.
    _run(make_event, city, gallery, "Winter Camp", "https://gallery/camp-tbd", 3, 20)

    assert len(_listed(db_session)) == 4


def test_a_chain_of_overlapping_copies_still_covers_every_date(
    db_session, make_city, make_website, make_event
):
    # Copies every four days: the first does not overlap the last. The site
    # shows the first; a visitor looking at dates after it ends sees the next
    # copy still running.
    city, gallery, _ = _setup(make_city, make_website)
    for start in range(0, 28, 4):
        _run(make_event, city, gallery, "Salon", f"https://soag/{start}", start, 20,
             venue="SOAG")

    def shown(**filters):
        events, _, _ = list_public_events(db_session, today=TODAY, **filters)
        return [e.canonical_url for e in events]

    assert shown() == ["https://soag/0"]
    assert shown(date_from=TODAY + timedelta(days=21)) == ["https://soag/4"]
    assert shown(date_from=TODAY + timedelta(days=41)) == ["https://soag/24"]


def test_a_weekly_club_listed_through_one_end_date_is_listed_once(
    db_session, make_city, make_website, make_event
):
    # Purdue BoilerLink lists "ES@P Open Circuit" from each meeting through
    # Apr 24, weeks apart.
    city, club, _ = _setup(make_city, make_website)
    _run(make_event, city, club, "ES@P Open Circuit", "https://bl/1", -60, 160, venue="MSEE")
    _run(make_event, city, club, "ES@P Open Circuit", "https://bl/2", -46, 146, venue="MSEE")
    _run(make_event, city, club, "ES@P Open Circuit", "https://bl/3", -18, 118, venue="MSEE")

    assert _listed(db_session) == [("ES@P Open Circuit", club.id)]


def test_back_to_back_long_sessions_stay(db_session, make_city, make_website, make_event):
    # Second review of #190: three-week camp or course sessions from one source,
    # same title, time and venue, that overlap but are not one run republished.
    city, gallery, _ = _setup(make_city, make_website)
    # Same length, starting a week apart.
    _run(make_event, city, gallery, "Summer Camp", "https://camp/a", 1, 21, venue="Studio")
    _run(make_event, city, gallery, "Summer Camp", "https://camp/b", 8, 21, venue="Studio")
    # Different length and a different end date, starting days apart.
    _run(make_event, city, gallery, "Drawing Course", "https://course/a", 1, 21,
         venue="Studio")
    _run(make_event, city, gallery, "Drawing Course", "https://course/b", 3, 28,
         venue="Studio")

    assert len(_listed(db_session)) == 4


def test_overlapping_short_sessions_from_one_source_stay(
    db_session, make_city, make_website, make_event
):
    # Review of #190: two week-long camp sessions from one source, same title,
    # time and venue, a few days apart, are distinct sessions.
    city, gallery, _ = _setup(make_city, make_website)
    _run(make_event, city, gallery, "Art Camp", "https://camp/week-1", 1, 6, venue="Studio")
    _run(make_event, city, gallery, "Art Camp", "https://camp/week-2", 4, 6, venue="Studio")
    # A 13-day run is still short.
    _run(make_event, city, gallery, "Workshop Series", "https://ws/1", 1, 13, venue="Studio")
    _run(make_event, city, gallery, "Workshop Series", "https://ws/2", 3, 13, venue="Studio")

    assert len(_listed(db_session)) == 4
