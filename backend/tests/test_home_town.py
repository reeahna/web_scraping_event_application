"""Keeping each source to the town it was added for."""

import json
from types import SimpleNamespace

import httpx
import pytest

from app.config import get_settings
from app.models.event import Event
from app.models.extraction_run import ExtractionRun
from app.schemas.extraction import SiteConfiguration
from app.services.extraction_runs import preview_extraction, run_extraction
from app.services.home_town import (
    address_town,
    at_other_school_event,
    campus_named_elsewhere,
    from_other_campus_calendar,
    hide_out_of_town_events,
    is_away_game,
    is_outside_home_town,
    names_nearby_town,
    names_other_campus,
    names_other_county,
    title_names_other_town,
    venue_at_other_school,
)
from app.services.website_configuration import approve_configuration
from tests.extraction_helpers import html_handler, patched_http_fetch


@pytest.fixture(autouse=True)
def _home_town_filter_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "home_town_filter_enabled", True)


@pytest.mark.parametrize(
    "address,expected",
    [
        ("849 South Auto Mall Road, Bloomington, IN, 47401", ("Bloomington", "IN")),
        ("30 Library Dr., Bethlehem, PA 18015", ("Bethlehem", "PA")),
        ("Indiana Memorial Union, 900 E 7th St, Bloomington, Indiana", ("Bloomington", "IN")),
        ("Waldron Arts Center 122 S. Walnut Street, Bloomington, IN", ("Bloomington", "IN")),
        ("Zoellner Arts Center, Bethlehem, PA, USA", ("Bethlehem", "PA")),
        ("Bloomington", None),
        ("205 Locust Lane, Nashville", ("Nashville", None)),
        ("Lawrence County Courthouse Square 1005 15th St, Bedford", ("Bedford", None)),
        ("Monroe County Publc Library, 303 E. Kirkwood Ave., Bloomington", ("Bloomington", None)),
        ("Waldron Arts Center, Rose Firebay", None),  # no street before it
        ("12 Main St, Kirkwood Ave", None),  # a street, not a town
        ("Assembly Hall", None),
        # Newspaper-style state abbreviations, as athletics calendars write them.
        ("Terre Haute, Ind.", ("Terre Haute", "IN")),
        ("Bethlehem, Pa.", ("Bethlehem", "PA")),
        ("Winston-Salem, N.C.", ("Winston-Salem", "NC")),
        ("Main Hall, Mo", None),  # no period: not read as a state
        (
            "Turnberry Marina, 19735 Turnberry Way, Aventura, Aventura, Florida - 33180",
            ("Aventura", "FL"),
        ),
        ("Washington, D.C. (Medstar Capitals IcePlex)", ("Washington", "DC")),
        ("Hobey Baker Rink, Princeton, NJ (Main Rink)", ("Princeton", "NJ")),
        ("Oldfather Hall Room 107, and online at Zoom (https://unl.zoom.us/x)", None),
        ("Building 550, Peterson Laboratory", None),
        ("Room 12, Lilly Library", None),
        ("100 Main St, Lab", None),
        (None, None),
    ],
)
def test_address_town(address, expected):
    assert address_town(address) == expected


@pytest.mark.parametrize(
    "address,outside",
    [
        ("1413 East 17th Street, Bloomington, IN, 47408", False),
        ("123 Main St, Bloominton, IN", False),  # a typo is still the town
        ("1 Main St Bloomington, IN 47401", False),  # no comma before the town
        ("10 W Market St, Indianapolis, IN, 46204", True),
        ("701 Wabash Ave, Terre Haute, IN, 47807", True),
        ("100 N Center St, Bloomington, IL 61701", True),  # same name, other state
        ("Lawrence County Courthouse Square 1005 15th St, Bedford", True),
        ("303 E. Kirkwood Ave., Bloomington", False),
        ("Assembly Hall", False),  # no town named: kept
        ("1140 IN-135, Greenwood, IN, 46143", True),
        # Eventbrite sometimes gives the town and ZIP but no state.
        ("1140 IN-135, Greenwood, 46142", True),
        ("111 S Walnut St, Bloomington, 47401", False),
        ("5129 S Emerson Ave, Indianapolis,, IN, 46237", True),
        ("1395 Jordan St, Suite B, Ellettsville, 47429", True),
        ("1395 Jordan St, Suite B, Bloomington, 47401", False),
        (None, False),
    ],
)
def test_is_outside_home_town(address, outside):
    assert (
        is_outside_home_town(address=address, venue=None, town="Bloomington", state="Indiana")
        is outside
    )


@pytest.mark.parametrize(
    "venue,address,outside",
    [
        # An aggregator that puts its own town in every address: the venue
        # names where the event really is (Bloomington Online, Nov 2026).
        ("Athens, Ga.", "Bloomington, IN", True),
        ("Seattle, WA", "Bloomington, IN", True),
        ("Lucas Oil Stadium, Indianapolis, IN", "Bloomington, IN", True),
        ("Stadium, Bloomington, IL", "Bloomington, IN", True),  # same name, other state
        # Local venues are kept, however they are written.
        ("Simon Skjodt Assembly Hall, 1001 E 17th St, Bloomington, IN 47408",
         "Bloomington, IN", False),
        ("Bloomington, Ind.", "Bloomington, IN", False),
        ("The Sip Craft Beer Pub, 5920 W State Rd 46, Bloomington", "Bloomington, IN", False),
        ("Ellettsville Branch Library", "Bloomington, IN", False),
        ("Monroe County Public Library (Indiana)", "Bloomington, IN", False),
        ("IMU Dogwood & Redbud Rooms", "Bloomington, IN", False),
        ("Kentucky Room, Indiana Memorial Union", "Bloomington, IN", False),
        # A venue naming another town without its state does not outweigh an
        # address in the home town.
        ("Nashville Room, 10 Main St, Nashville", "111 S Walnut St, Bloomington, IN", False),
        # The address still decides first, as before.
        ("Buskirk-Chumley Theater", "10 W Market St, Indianapolis, IN, 46204", True),
        # With no town in the address, the venue is read as before.
        ("Lucas Oil Stadium, Indianapolis, IN", None, True),
        ("Assembly Hall", None, False),
    ],
)
def test_venue_naming_another_town_outweighs_a_home_town_address(venue, address, outside):
    assert (
        is_outside_home_town(address=address, venue=venue, town="Bloomington", state="Indiana")
        is outside
    )


@pytest.mark.parametrize(
    "address,outside",
    [
        ("120 N Dubuque St, Iowa City, IA, 52245", False),
        ("1100 3rd St SE, Cedar Rapids, IA, 52401", True),
        ("Terre Haute, Ind.", True),
        ("Iowa City, Iowa", False),
    ],
)
def test_is_outside_home_town_for_any_town(address, outside):
    assert (
        is_outside_home_town(address=address, venue=None, town="Iowa City", state="Iowa")
        is outside
    )


@pytest.mark.parametrize(
    "url,other",
    [
        ("https://events.iu.edu/indianapolis/event/1-llsa-gb", True),
        ("https://events.iu.edu/studentaffairs-indianapolis/event/2-mat-pilates", True),
        ("https://events.iu.edu/southbend/event/3-cpr", True),
        ("https://events.iu.edu/iunstuactivities/event/4-redhawk-welcome", True),
        ("https://events.iu.edu/east/event/5-follow-the-pack", True),
        ("https://events.iu.edu/campus-center/event/6-imu-recruitment", False),
        ("https://events.iu.edu/academicdatesiub/event/7-refund", False),
        ("https://events.iu.edu/live/event/8-back-to-school-bash", False),
        ("https://cougarlife.kokomo.iu.edu/event/12757561", True),
        ("https://events.iu.edu/nw-arsc/event/2454466-honors-program-orientation", True),
        ("https://events.iu.edu/ius-acadaffairs/event/2466193-evcaa-open-tea-time", True),
        ("https://events.iu.edu/news-media/event/1-x", False),
        ("https://www.iusb.edu/events/1", True),
        ("https://beinvolved.indiana.edu/event/1", False),
        ("https://example.com/indianapolis/event/9", False),  # only campus calendars
        (None, False),
    ],
)
def test_other_campus_calendar(url, other):
    assert from_other_campus_calendar(url) is other


@pytest.mark.parametrize(
    "title,other",
    [
        ("IU Indy Garden Volunteer Hours", True),
        ("9/4 Indiana University Southeast Men’s Golf", False),  # caught by its calendar
        ("IU Southeast Open House", True),
        ("IUS Grenadier Welcome", True),
        ("IU Auditorium: Wicked", False),
        ("Indiana Daily Student Open House", False),
    ],
)
def test_other_campus_title_on_a_shared_calendar(title, other):
    url = "https://events.iu.edu/live/event/1-x"
    assert from_other_campus_calendar(url, title) is other
    assert from_other_campus_calendar("https://example.com/live/event/1-x", title) is False


@pytest.mark.parametrize(
    "title,away",
    [
        ("10/9 Indiana University Women’s Rowing at Iowa (Scrimmage)", True),
        # A school named by its state or nickname alone.
        ("California Men’s Soccer at Portland", True),
        ("California Women’s Swimming & Diving at UGA Midseason Invitational", True),
        ("California Men’s Basketball at the Haas Pavilion", False),
        ("California Women’s Basketball vs Gonzaga", False),
        ("9/6 1:00 PM Indiana University Women's Soccer at Ohio", True),
        ("Lehigh University Football at Georgetown", True),
        ("Lehigh University Women's Golf at Charge At Quail Valley", True),
        ("9/6 3:00 PM Indiana University Women's Volleyball vs #22 Tennessee", False),
        ("IU Football Watch Party: IU at Purdue", False),
        ("International Night at IU Men's Soccer", False),
        ("Paul Page Memorial Golf Outing 2026 at Hickory Stick", False),
        ("Lions Club 2026 Golf Tournament at Arrowhead Golf Course", False),
        # A tournament named for another host is away; the school's own is not.
        (
            "10/12 Indiana University Men\u2019s Golf Purdue Fall Invitational"
            " - Kampen-Cosler Golf Course",
            True,
        ),
        (
            "10/12 Indiana University Women\u2019s Golf vs Illini Women\u2019s Invitational"
            " at Medinah - Medinah Country Club",
            True,
        ),
        ("Indiana University Baseball Round Rock Classic", True),
        ("Indiana University Men's Golf Indiana Invitational", False),
        ("IU Women's Golf IU Fall Classic", False),
        ("Indiana University Men's Golf Hoosier Invitational - IU Golf Course", False),
        ("Indiana University Women's Tennis Bloomington Shootout", False),  # names the town
        ("Indiana University Football vs Purdue Old Oaken Bucket Classic", False),
        ("Lions Club Golf Classic", False),
        ("State Street Golf Classic", False),
        ("IU Swimming Watch Party: Purdue Invitational", False),
        (None, False),
    ],
)
def test_is_away_game(title, away):
    assert is_away_game(title, "Bloomington") is away


# --- the import -------------------------------------------------------------

JSONLD_CONFIG = SiteConfiguration(
    pattern_name="json_ld_event", listing_url="https://example.com/events"
)


def _event(name: str, slug: str, town: str) -> dict:
    return {
        "@context": "https://schema.org",
        "@type": "Event",
        "name": name,
        "startDate": "2030-06-01T19:00:00-05:00",
        "url": f"https://example.com/events/{slug}",
        "location": {
            "@type": "Place",
            "name": "The Venue",
            "address": {
                "@type": "PostalAddress",
                "streetAddress": "1 Main Street",
                "addressLocality": town,
                "addressRegion": "IN",
                "postalCode": "47401",
            },
        },
    }


def _handler(*events: dict):
    blocks = "".join(
        f'<script type="application/ld+json">{json.dumps(e)}</script>' for e in events
    )
    body = f"<html><head><title>Events</title>{blocks}</head><body></body></html>"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=body, headers={"content-type": "text/html"})

    return handler


async def _approved(db_session, make_city, make_website, make_user, config=JSONLD_CONFIG):
    city = make_city(name="Bloomington", slug="bloomington", state_or_region="Indiana")
    website = make_website(city, name="Eventbrite", base_url="https://example.com")
    admin = make_user(email="approver@example.com")
    website.configuration = config.model_dump(mode="json")
    db_session.commit()
    with patched_http_fetch(html_handler("jsonld_single_event.html")):
        await preview_extraction(db_session, website)
    approve_configuration(db_session, website, approved_by_user_id=admin.id)
    return website


@pytest.mark.asyncio
async def test_import_leaves_out_events_in_other_towns(
    db_session, make_city, make_website, make_user
):
    website = await _approved(db_session, make_city, make_website, make_user)
    handler = _handler(
        _event("Jazz Night", "jazz", "Bloomington"),
        _event("Indy Brewfest", "brew", "Indianapolis"),
        _event("Terre Haute Fair", "fair", "Terre Haute"),
    )
    with patched_http_fetch(handler):
        result = await run_extraction(db_session, website, triggered_by_user_id=None)

    assert [e.title for e in db_session.query(Event)] == ["Jazz Night"]
    run = db_session.get(ExtractionRun, result.run_id)
    assert "outside_home_town_excluded:2" in run.warnings


@pytest.mark.asyncio
async def test_import_takes_down_out_of_town_copies_imported_before(
    db_session, make_city, make_website, make_user, monkeypatch
):
    website = await _approved(db_session, make_city, make_website, make_user)
    handler = _handler(
        _event("Jazz Night", "jazz", "Bloomington"),
        _event("Indy Brewfest", "brew", "Indianapolis"),
    )
    monkeypatch.setattr(get_settings(), "home_town_filter_enabled", False)
    with patched_http_fetch(handler):
        await run_extraction(db_session, website, triggered_by_user_id=None)
    assert db_session.query(Event).filter_by(is_active=True).count() == 2

    monkeypatch.setattr(get_settings(), "home_town_filter_enabled", True)
    with patched_http_fetch(handler):
        await run_extraction(db_session, website, triggered_by_user_id=None)
    db_session.expire_all()
    assert [e.title for e in db_session.query(Event).filter_by(is_active=True)] == ["Jazz Night"]


@pytest.mark.asyncio
async def test_a_source_with_its_own_geographic_filter_is_left_to_it(
    db_session, make_city, make_website, make_user
):
    config = JSONLD_CONFIG.model_copy(
        update={
            "geographic_filters": {"localities": ["Bloomington", "Indianapolis"]},
        }
    )
    config = SiteConfiguration.model_validate(config.model_dump())
    website = await _approved(db_session, make_city, make_website, make_user, config=config)
    handler = _handler(
        _event("Jazz Night", "jazz", "Bloomington"),
        _event("Indy Brewfest", "brew", "Indianapolis"),
    )
    with patched_http_fetch(handler):
        await run_extraction(db_session, website, triggered_by_user_id=None)

    assert sorted(e.title for e in db_session.query(Event)) == ["Indy Brewfest", "Jazz Night"]


def test_cleanup_dry_run_changes_nothing_then_apply_deactivates(
    db_session, make_city, make_event
):
    city = make_city(name="Bloomington", slug="bloomington", state_or_region="Indiana")
    make_event(city, title="Jazz Night", canonical_url="https://x/1",
               address="1 Main St, Bloomington, IN 47401")
    make_event(city, title="Indy Brewfest", canonical_url="https://x/2",
               address="1 Main St, Indianapolis, IN 46204")
    make_event(city, title="Campus Talk", canonical_url="https://x/3", venue="Assembly Hall")
    make_event(city, title="IU Indy Volleyball",
               canonical_url="https://events.iu.edu/athletics-indianapolis/event/1-vb")
    make_event(city, title="10/12 Indiana University Men's Golf Purdue Fall Invitational",
               canonical_url="https://events.iu.edu/live/event/2-golf")

    found = hide_out_of_town_events(db_session, apply=False)
    assert [e.title for e in found] == [
        "Indy Brewfest",
        "IU Indy Volleyball",
        "10/12 Indiana University Men's Golf Purdue Fall Invitational",
    ]
    assert db_session.query(Event).filter_by(is_active=True).count() == 5

    hide_out_of_town_events(db_session, apply=True)
    db_session.expire_all()
    active = sorted(e.title for e in db_session.query(Event).filter_by(is_active=True))
    assert active == ["Campus Talk", "Jazz Night"]


@pytest.mark.asyncio
async def test_scheduler_sweep_takes_down_out_of_town_events(db_session, make_city, make_event):
    from app.scheduler.runtime import SchedulerRuntime

    city = make_city(name="Bloomington", slug="bloomington", state_or_region="Indiana")
    make_event(city, title="Jazz Night", canonical_url="https://x/1",
               address="1 Main St, Bloomington, IN 47401")
    make_event(city, title="Paint and Sip", canonical_url="https://x/2",
               address="1140 IN-135, Greenwood, IN, 46143")

    runtime = SchedulerRuntime(holder="test")
    await runtime._home_town_sweep_tick()  # not the leader: leaves everything
    db_session.expire_all()
    assert db_session.query(Event).filter_by(is_active=True).count() == 2

    runtime._is_leader = True
    await runtime._home_town_sweep_tick()
    db_session.expire_all()
    assert [e.title for e in db_session.query(Event).filter_by(is_active=True)] == ["Jazz Night"]


@pytest.mark.parametrize(
    "title,town,away",
    [
        ("Iowa Ice Hockey at Nebraska", "Iowa City", True),
        ("Iowa Ice Hockey at SIUE", "Iowa City", True),
        ("Iowa Volleyball vs. USC", "Iowa City", False),
        ("Pickup Basketball at SRSC", "Bloomington", False),
        ("Pickup Basketball at the Rec", "Iowa City", False),
        ("Football - Clemson at Duke", "Clemson", True),
        ("Women’s Basketball - Clemson at Georgetown", "Clemson", True),
        ("Women’s Basketball - Clemson vs. UNC Asheville", "Clemson", False),
        ("Basketball - Pickup at Fike", "Clemson", False),
        ("Chicago Clemson Club - Watch Party", "Clemson", True),
        ("Northern California Clemson Club - Watch Parties", "Clemson", True),
        ("Clemson Club - Watch Party", "Clemson", False),
        ("Football Watch Party at the Tiger Den", "Clemson", False),
    ],
)
def test_town_team_away_game(title, town, away):
    assert is_away_game(title, town) is away


@pytest.mark.parametrize(
    "title,other",
    [
        ("10/17 1:00 PM Indiana University Kokomo Volleyball vs Kentucky Christian", True),
        ("10/17 4:00 PM IU Indy Men’s Soccer vs Milwaukee", True),
        ("IUK Women’s Volleyball 10/17/26", True),
        ("10/16 7:30 PM Indiana University Women’s Soccer vs #5 Michigan State", False),
        ("IU East Asian Studies Center Film Night", False),
        ("IU McKinney Robert H. Staton Moot Court Finals & Reception", True),
        ("PFW Blood Drive - NMDP SIG", True),
        ("Free Community Head & Neck Cancer Screening - Indianapolis", True),
        ("Indianapolis Colts Watch Party", False),
        ("Global Jags GO: Indiana State Museum", True),
        ("IUI-THWS Transatlantic Student Dialogue", True),
        ("The Indianapolis Common Read Community Conversation", True),
        ("Kelley Dallas–Fort Worth: Coffee & Connections", True),
        ("Finance and Business Networking | Elevating Your Potential - Indianapolis", True),
        ("Kelley Women’s Council Build Your Own Bouquet", False),
        ("Kelley School of Business Career Fair", False),
        ("Ft. Wayne Indoor Golf Outing", True),
        ("Campus Community Common Read Discussion: The Illustrated Man", False),
        ("Jaguars vs Colts Watch Party", False),
    ],
)
def test_title_naming_another_campus(title, other):
    assert names_other_campus(title, "Bloomington") is other
    assert names_other_campus(title, "Iowa City") is False


@pytest.mark.parametrize(
    "title,other",
    [
        ("Practice for Women's VB Club @ Purdue Indy", True),
        ("Purdue Fort Wayne Mastodons Watch", True),
        ("Purdue Indy 500 Watch Party", False),
        ("Advisor Drop In - Indianapolis", True),
        ("Indianapolis Colts Watch Party", False),
        ("Purdue Women's Volleyball vs Indiana", False),
    ],
)
def test_names_other_purdue_campus(title, other):
    assert names_other_campus(title, "West Lafayette") is other


@pytest.mark.parametrize(
    "title,other",
    [
        ("Los Angeles Canes | 2026 ACC Championship Game Watch", True),
        ("Louisville Canes | 2026 ACC Championship Game Watch", True),
        ("Miami Canes | Holiday Social", False),
        ("Canes | Watch Party at the Rat", False),
        ("Candy Canes | Holiday Craft Night", False),
    ],
)
def test_names_other_canes_chapter(title, other):
    assert names_other_campus(title, "Coral Gables") is other


@pytest.mark.parametrize(
    "title,other",
    [
        ("UF Jacksonville Meet & Greet - Brass Tacks Coffee Co.", True),
        ("UF Health Jacksonville Info Session", True),
        ("Jacksonville Jaguars Watch Party", False),
    ],
)
def test_names_uf_jacksonville(title, other):
    assert names_other_campus(title, "Gainesville") is other


@pytest.mark.parametrize(
    "title,away",
    [
        ("University of Loyola Chicago Club Softball Series", True),
        ("University of Illinois Urbana-Champaign Mock Trial Tournament", True),
        ("Drake University Mock Trial Tournament", True),
        ("University of Iowa Mock Trial Tournament", False),
        ("Iowa City Jazz Series", False),
        ("Penn State University Lecture Series", False),
    ],
)
def test_other_schools_tournament(title, away):
    from types import SimpleNamespace

    city = SimpleNamespace(
        name="Iowa City", universities=[SimpleNamespace(name="University of Iowa")]
    )
    assert at_other_school_event(title, city) is away
    assert at_other_school_event(title, SimpleNamespace(name="Iowa City", universities=[])) is False


@pytest.mark.parametrize(
    "title,away",
    [
        ("Lehigh University Men's Rowing vs Head of the Schuylkill", True),
        ("Lehigh University Women's Rowing vs Head of the Charles", True),
        ("Lehigh University Men's Rowing vs Head of the Lehigh", False),
        ("Lehigh University Men's Soccer vs Boston U.", False),
        ("Lehigh University Women's Golf vs Landfall Tradition - Country Club of Landfall",
         True),
        ("Lehigh University Women's Golf vs Lehigh Invitational", False),
        ("IU vs Michigan Away Game Tailgate", True),
        ("IU Football Watch Party: Away Game vs Michigan", False),
        ("Away Games v.s. Ohio University", True),
        ("Away Games: A Band Night", False),
        ("D2 at University of Illinois", True),
        ("D2 Hockey vs Iowa State", False),
        ("Ice Hockey Game @ Indiana 12/4", True),
        ("Ice Hockey Club Game vs. Indiana 12/5", False),
        ("Board Game @ The Bluebird", False),
    ],
)
def test_away_regatta(title, away):
    assert is_away_game(title, "Bethlehem") is away


@pytest.mark.parametrize(
    "title,town,other",
    [
        ("Daviess County Together: A Conversation on Caring", "Bloomington", True),
        ("Brown County Fall Hike", "Bloomington", True),
        ("Monroe County Fair", "Bloomington", False),
        ("Lehigh County Historical Society Talk", "Bethlehem", False),
        ("Prince George's County Job Fair", "College Park", False),
        ("Daviess County Together", "Springfield", False),  # no home county known
        ("Palm Beach County Canes | College Football Playoff Game Watch", "Coral Gables", True),
        ("Miami-Dade County Fair Night", "Coral Gables", False),
        ("A Talk on Daviess County History", "Bloomington", False),
        ("Hoosier Health Check- Scott County", "Bloomington", True),
        ("Free Flu Shots - Monroe County", "Bloomington", False),
    ],
)
def test_title_naming_another_county(title, town, other):
    assert names_other_county(title, town) is other


@pytest.mark.parametrize(
    "title,venue,town,nearby",
    [
        ("Union Board Global Connections Presents: Ramyana", "Regal Greenwood & RPX",
         "Bloomington", True),
        ("Mini Professional Trip - Cedar Rapids", "Van Meter Inc", "Iowa City", True),
        ("Indianapolis Colts Watch Party", "IMU Georgian Room", "Bloomington", False),
        ("Trip Recap - Greenwood Edition", "IMU", "Bloomington", False),
        ("Movie Night", "Regal Greenwood & RPX", "Bethlehem", False),  # no list for town
        ("Sports Cards and More Holiday Shopping Show",
         "Orland Park Civic Center, 14750 S Ravinia Ave, Orland Park", "Evanston", True),
        ("Naperville Trip Info Session", "Norris University Center", "Evanston", False),
        ("Card Game Night for Adults (18+)",
         "Community Room, Owen County Public Library, 10 S Montgomery St, Spencer, United States",
         "Bloomington", True),
        ("Paint Your Person (adults 18+)",
         "Civilian Brewing Corps, 14 N Washington St, Spencer, United States", "Bloomington", True),
        ("Spencer Lecture in Ethics", "Spencer Hall, IU Campus", "Bloomington", False),
    ],
)
def test_venue_or_title_naming_nearby_town(title, venue, town, nearby):
    assert names_nearby_town(title, venue, town) is nearby


@pytest.mark.parametrize(
    "venue,away",
    [
        ("University of Illinois", True),
        ("MIchigan State rec center", True),
        ("Wayne state college", True),
        ("University of Iowa Field House", False),
        ("IMU State Room East", False),
        ("Hawkeye Rec Fields", False),
        (None, False),
    ],
)
def test_venue_at_other_school(venue, away):
    from types import SimpleNamespace

    city = SimpleNamespace(
        name="Iowa City", universities=[SimpleNamespace(name="University of Iowa")]
    )
    assert venue_at_other_school(venue, city) is away
    assert venue_at_other_school(venue, SimpleNamespace(name="Iowa City", universities=[])) is False


@pytest.mark.parametrize(
    "title,outside",
    [
        ("Mosaic Lamp Workshop in Allentown, Pennsylvania", True),
        ("Holiday Market in Bethlehem, PA", False),
        ("Life in Bethlehem, Pa.", False),
        ("Made in America, Inc", False),  # not a state
        ("Study Abroad in Paris, France", False),  # not a state
        ("Mosaic Lamp Workshop", False),
    ],
)
def test_title_names_other_town(title, outside):
    city = SimpleNamespace(name="Bethlehem", state_or_region="PA")
    assert title_names_other_town(title, city) is outside


@pytest.mark.parametrize(
    ("venue", "source_category", "other"),
    [
        # IU Northwest's student-activities feed, cross-posted to IU's shared calendar.
        ("Hawthorn Hall 400", "IU Northwest Student Activities Calendar", True),
        ("Indiana University Northwest", None, True),
        ("Community Project", "IU Northwest Student Activities Calendar", True),
        ("IUPUI Campus Center", None, True),
        # Bloomington's own, and names that are not a campus.
        ("Indiana Memorial Union", "IU Bloomington Featured Events", False),
        ("Global & International Studies Building", "Culture and languages", False),
        ("East Asian Studies Center", None, False),
        # A building or a school says nothing certain: the School of Medicine
        # teaches in Bloomington too. Left for a person to check.
        ("Medical Education and Research Building", "Health and wellness", False),
        ("IUSM-FW", "Health and wellness", False),
    ],
)
def test_campus_named_in_venue_or_source_category(venue, source_category, other):
    assert campus_named_elsewhere(venue, source_category, "Bloomington") is other
    assert campus_named_elsewhere(venue, source_category, "Iowa City") is False


def test_sweep_takes_down_an_event_whose_source_category_names_another_campus(
    db_session, make_city, make_event
):
    city = make_city(name="Bloomington", slug="bloomington", state_or_region="Indiana")
    gary = make_event(city, title="IUNited Meetings [Fall 2026]", venue="Hawthorn Hall 400",
                      canonical_url="https://events.iu.edu/live/events/2400428-iunited")
    gary.source_category = "IU Northwest Student Activities Calendar"
    make_event(city, title="Pilates Club", venue="Medical Education and Research Building",
               canonical_url="https://events.iu.edu/medicine/event/2368339-pilates-club")
    db_session.commit()

    found = hide_out_of_town_events(db_session, apply=False)
    assert [e.title for e in found] == ["IUNited Meetings [Fall 2026]"]


@pytest.mark.parametrize(
    ("title", "venue", "town"),
    [
        ("Tour – Sea Turtle Hospital", "Whitney Laboratory Sea Turtle Hospital, St. Augustine",
         "Gainesville"),
        ("Collegiate Racing Series Homestead Miami", "Homestead Miami Speedway",
         "West Lafayette"),
        ("California Women’s Basketball vs Nebraska", ", Chase Center", "Berkeley"),
        ("Mattin Novice State Tournament - Fundraising", "Glass City Center", "Ann Arbor"),
    ],
)
def test_dec16_venues_in_nearby_towns_are_away(title, venue, town):
    assert names_nearby_town(title, venue, town)


def test_a_mitchell_indiana_venue_is_away_from_bloomington():
    venue = "Heartbrew Coffee and Romance Bookstore, 1503 Wilkins Way, Mitchell, United States"
    assert names_nearby_town("A Story with the Grinch", venue, "Bloomington")
    assert not names_nearby_town("Talk", "Mitchell Hall, Bloomington, IN", "Bloomington")
    assert not names_nearby_town("Joni Mitchell Tribute", "The Bishop", "Bloomington")


@pytest.mark.parametrize(
    ("title", "venue", "town"),
    [
        ("Florida Gators Women's Basketball vs Jacksonville", "Exactech Arena", "Gainesville"),
        ("Men's Basketball - Purdue vs. Miami (OH)", "Mackey Arena", "West Lafayette"),
        ("California Men’s Basketball vs Southern", "Haas Pavilion", "Berkeley"),
        ("Toledo Rockets Watch Party", "Blind Pig", "Ann Arbor"),
    ],
)
def test_dec16_home_venues_are_kept(title, venue, town):
    assert not names_nearby_town(title, venue, town)
