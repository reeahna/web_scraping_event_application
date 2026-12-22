"""Titles that differ only in their apostrophes are the same title.

Found on the live site on Dec 22, 2026: athletics calendars type "Men's" and
the campus calendars that copy them type "Men\u2019s" (or the other way round),
so the same game showed twice in Providence (110 cards), Cambridge, Gainesville
and Atlanta. The titles below are the real pairs.
"""

from __future__ import annotations

import html
import re
import unicodedata
from datetime import UTC, datetime, time, timedelta

import pytest

from app.repositories.public_events import list_public_events
from app.services.fingerprints import title_key, update_fingerprint_and_duplicates

TODAY = datetime.now(UTC).date()
TOMORROW = TODAY + timedelta(days=1)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        # Brown Athletics and Events@Brown.
        (
            "Brown University Men's Basketball vs Stony Brook",
            "Brown University Men\u2019s Basketball vs Stony Brook",
        ),
        # Harvard Athletics and Harvard College.
        (
            "Harvard University Women's Ice Hockey vs LIU",
            "Harvard University Women\u2019s Ice Hockey vs LIU",
        ),
        # Stephen C. O'Connell Center and University of Florida.
        (
            "Florida Gators Women's Basketball vs. Kentucky",
            "Florida Gators Women\u2019s Basketball vs Kentucky",
        ),
        # A modifier letter apostrophe and an HTML entity.
        ("Don\u02bct Drop the Ball", "Don&#8217;t Drop the Ball"),
        # No apostrophe at all.
        ("Brown University Mens Basketball vs Yale", "Brown University Men's Basketball vs Yale"),
    ],
)
def test_apostrophe_variants_match(first, second):
    assert title_key(first) == title_key(second)


def test_apostrophes_join_the_word_rather_than_split_it():
    assert title_key("Men's Basketball") == "mens basketball"
    assert title_key("Rock 'n' Roll") == "rock n roll"


def _previous_title_key(value):
    """title_key before this change, to show which stored keys stay valid."""
    value = html.unescape(value or "").replace("&", " and ")
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", value.casefold()).split())


@pytest.mark.parametrize(
    "title",
    [
        "HEIST!", "Rock &amp; Roll Night", "Café Tacuba", "Ångström Lecture",
        "Bach\u2013Handel Night", "Straße Fest", "\u97f3\u697d\u4f1a", "Jazz \u201cLive\u201d",
        "", None,
    ],
)
def test_titles_without_an_apostrophe_keep_their_stored_key(title):
    # Only titles holding an apostrophe get a new key, so every other stored
    # normalized_title stays valid while sources re-import at different times.
    assert title_key(title) == _previous_title_key(title)


def test_existing_rules_still_hold():
    assert title_key("HEIST!") == title_key("Heist") == "heist"
    assert title_key("Rock &amp; Roll Night") == title_key("Rock and Roll Night")
    assert title_key("Café Tacuba") == "cafe tacuba"
    # A title with no Latin letters or digits still has no key, so it never
    # matches another such title.
    assert title_key("\u97f3\u697d\u4f1a") == ""


def test_different_titles_stay_different():
    assert title_key("Men's Basketball") != title_key("Women's Basketball")
    assert title_key("Mens Basketball vs Yale") != title_key("Men's Basketball vs Penn")


def test_known_collisions_need_the_same_day_time_and_town_to_matter():
    # Dropping the apostrophe makes a few real words meet ("She'll" and
    # "Shell"). A listing only folds two events that also share the town, the
    # day and the time (or have no time), and the hidden copy stays reachable.
    # In the Dec 22 live feeds (14,142 events) every merge was an apostrophe
    # variant of the same title.
    assert title_key("She'll Be Coming") == title_key("Shell Be Coming")


def _site(make_website, city, name):
    return make_website(
        city, name=name, is_active=True, approved_pattern={"pattern_name": "static_html"},
        source_display_name=name,
    )


def test_the_game_from_two_sources_is_listed_once_and_flagged(
    db_session, make_city, make_website, make_event
):
    city = make_city()
    athletics = _site(make_website, city, "Brown Athletics")
    campus = _site(make_website, city, "Events@Brown")
    kept = make_event(
        city, website=campus, title="Brown University Men\u2019s Basketball vs Stony Brook",
        canonical_url="https://events.brown.edu/event/1", start_date=TOMORROW,
        start_time=time(16, 0),
    )
    copy = make_event(
        city, website=athletics, title="Brown University Men's Basketball vs Stony Brook",
        canonical_url="https://brownbears.com/calendar.aspx?game_id=21113", start_date=TOMORROW,
        start_time=time(16, 0),
    )
    update_fingerprint_and_duplicates(db_session, kept)
    matches = update_fingerprint_and_duplicates(db_session, copy)

    assert [m.id for m in matches] == [kept.id]
    db_session.refresh(kept)
    assert kept.duplicate_status == copy.duplicate_status == "possible_duplicate"
    events, total, _ = list_public_events(db_session, today=TODAY)
    assert total == 1
    assert [e.id for e in events] == [kept.id]


def test_two_games_at_different_times_both_stay(
    db_session, make_city, make_website, make_event
):
    city = make_city()
    athletics = _site(make_website, city, "Harvard Athletics")
    campus = _site(make_website, city, "Harvard College")
    for site, title, url, start in (
        (athletics, "Women's Ice Hockey vs LIU", "https://a/1", time(15, 0)),
        (campus, "Women\u2019s Ice Hockey vs LIU", "https://c/1", time(19, 0)),
    ):
        event = make_event(
            city, website=site, title=title, canonical_url=url, start_date=TOMORROW,
            start_time=start,
        )
        update_fingerprint_and_duplicates(db_session, event)

    _, total, _ = list_public_events(db_session, today=TODAY)
    assert total == 2


def test_a_stored_old_key_is_reconciled_on_the_next_import(
    db_session, make_city, make_website, make_event
):
    """While sources re-import at different times, one copy can still hold the
    key written before this change. Its next import recomputes the key and
    the pair folds and is flagged then."""
    city = make_city()
    athletics = _site(make_website, city, "Brown Athletics")
    campus = _site(make_website, city, "Events@Brown")
    updated = make_event(
        city, website=campus, title="Brown University Men\u2019s Squash vs Columbia",
        canonical_url="https://events.brown.edu/event/2", start_date=TOMORROW,
        start_time=time(12, 0),
    )
    update_fingerprint_and_duplicates(db_session, updated)
    stale = make_event(
        city, website=athletics, title="Brown University Men's Squash vs Columbia",
        canonical_url="https://brownbears.com/calendar.aspx?game_id=2", start_date=TOMORROW,
        start_time=time(12, 0),
    )
    stale.normalized_title = _previous_title_key(stale.title)
    db_session.commit()

    # Before the stale copy re-imports, both show: today's behaviour, no worse.
    assert list_public_events(db_session, today=TODAY)[1] == 2

    assert [m.id for m in update_fingerprint_and_duplicates(db_session, stale)] == [updated.id]
    db_session.refresh(updated)
    assert updated.duplicate_status == stale.duplicate_status == "possible_duplicate"
    assert list_public_events(db_session, today=TODAY)[1] == 1
