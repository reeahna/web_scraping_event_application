"""Keep each source to the town it was added for.

Eventbrite's city pages ("/d/in--bloomington/all-events/") list everything
within a wide radius, so a Bloomington source brings in Indianapolis, Columbus
and Terre Haute events, and a Bethlehem one brings in Allentown and Easton.
This leaves out an event whose own address names a different town.

It only acts on clear evidence. An address is read for a "Town, ST" pair
("849 S Auto Mall Rd, Bloomington, IN, 47401"); an event with no address, or
one that never names a town and state (a university calendar listing only
"Assembly Hall"), is kept. A one-letter slip in the town's name
("Bloominton") still counts as the town.

A campus calendar that serves several campuses gives no address at all, but
its links name the calendar each event came from; events.iu.edu files IU
Indianapolis, South Bend, Southeast and the other campuses under their own
calendars, so those are left out of an IU Bloomington source by link.

An admin who sets a geographic filter on a source has said exactly what that
source covers, so a source with one is left to it.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from app.core.us_states import US_STATES

# Postal code -> lower-case name, from the one table in app.core.us_states.
_STATES = {abbr: name.lower() for abbr, name in US_STATES.items()}
_STATE_NAMES = {name: abbr for abbr, name in _STATES.items()}

def state_abbreviation(value: str | None) -> str:
    """"Indiana" -> "IN", "in" -> "IN". Anything that is not a US state (a
    Canadian province, a country) comes back as it was written."""
    text = (value or "").strip()
    if text.upper() in _STATES:
        return text.upper()
    return _STATE_NAMES.get(text.lower(), text)


# Newspaper-style abbreviations, as athletics calendars write venues:
# "Terre Haute, Ind.". Matched only with their closing period.
_AP_STATES = {
    "ala": "AL", "ariz": "AZ", "ark": "AR", "calif": "CA", "colo": "CO", "conn": "CT",
    "del": "DE", "fla": "FL", "ga": "GA", "ill": "IL", "ind": "IN", "kan": "KS",
    "kans": "KS", "ky": "KY", "la": "LA", "md": "MD", "mass": "MA", "mich": "MI",
    "minn": "MN", "miss": "MS", "mo": "MO", "mont": "MT", "neb": "NE", "nebr": "NE",
    "nev": "NV", "n.h": "NH", "n.j": "NJ", "n.m": "NM", "n.y": "NY", "n.c": "NC",
    "n.d": "ND", "okla": "OK", "ore": "OR", "pa": "PA", "r.i": "RI", "s.c": "SC",
    "s.d": "SD", "tenn": "TN", "tex": "TX", "vt": "VT", "va": "VA", "wash": "WA",
    "w.va": "WV", "wis": "WI", "wyo": "WY", "d.c": "DC",
}

# "Town, ST", "Town, ST 47401", "Town, Indiana, 47401", "Aventura, Florida - 33180",
# "Washington, D.C. (Medstar Capitals IcePlex)". The town is the last
# comma-separated part before the state.
_STATE_ALTERNATIVES = "|".join(
    [
        *sorted(
            (re.escape(a.title()) + r"\." for a in _AP_STATES), key=len, reverse=True
        ),
        *sorted([*_STATES, *(n.title() for n in _STATE_NAMES)], key=len, reverse=True),
    ]
)
_TOWN_STATE = re.compile(
    rf"(?:^|,)\s*([^,]*?)\s*,\s*({_STATE_ALTERNATIVES})\.?"
    r"(?=\s*(?:,|-?\s*\d{5}|$|\s*USA?\b|\s*United States\b))",
)


# Host -> the calendars (first path segment of an event link) that belong to a
# different campus town than the one the source was added for.
_OTHER_CAMPUS_CALENDARS = {
    "events.iu.edu": re.compile(
        r"indianapolis|iupui|herron|southeast|southbend|kokomo|northwest|fortwayne|"
        # Regional campuses also prefix their units: "nw-arsc" is IU Northwest's.
        r"columbus|^east$|^ius(-|$)|^iusb|^iuk|^iue|^iun|^(nw|sb|se|fw|kok)-",
        re.IGNORECASE,
    ),
}


# Hosts that belong to another campus outright: IU Kokomo's student-life site
# ("cougarlife.kokomo.iu.edu") and the like.
_OTHER_CAMPUS_HOSTS = re.compile(
    r"(^|\.)(indianapolis|southeast|southbend|kokomo|northwest|fortwayne|columbus|east)"
    r"\.iu\.edu$|(^|\.)(iupui|iusb|iun|ius|iue|iuk|pfw)\.edu$"
)


# Host -> titles that name a different campus. Some shared calendars (the
# central "live" one, departments) carry other campuses' events too, and then
# only the title says so: "IU Indy Garden Volunteer Hours".
_OTHER_CAMPUS_TITLES = {
    "events.iu.edu": re.compile(
        r"\b(IU Indy|IU Indianapolis|IUPUI|IUPUC|IU (Southeast|South Bend|Kokomo|Northwest|East|"
        r"Fort Wayne|Columbus)|IUS|IUSB|IUK|IUE|IUN|IUFW)\b"
    ),
}


# Town -> titles that name a different campus of the same university, whatever
# the source: an athletics or esports feed lists every campus's games
# ("Indiana University Kokomo Volleyball vs ...", "IU Indy Men's Soccer vs ...").
_OTHER_CAMPUS_TITLES_BY_TOWN = {
    "bloomington": re.compile(
        r"\b(IU|Indiana University) (Indy|Indianapolis|Southeast|South Bend|Kokomo|Northwest|"
        r"East(?! Asian)|Fort Wayne|Columbus|McKinney)\b|\b(IUPUI|IUPUC|IUK|IUSB|IUN|IUFW|PFW)\b|"
        # IU Indianapolis's international-student programs: "Global Jags GO: ...".
        r"\bGlobal Jags\b|\bIUI\b|\bIndianapolis Common Read\b|\b(Ft\.|Fort) Wayne\b|"
        # A Kelley alumni chapter's own city: "Kelley Dallas–Fort Worth: Coffee & Connections".
        r"^\s*Kelley (Dallas|Chicago|New York|Atlanta|Denver|Seattle|Houston|Austin|Boston|"
        r"Washington|San Francisco|Los Angeles|Charlotte|Nashville|Louisville|Cincinnati|"
        r"Minneapolis|Phoenix|Detroit|Columbus|Cleveland|St\. Louis)\b|"
        # Another city named as the place: "Free Community ... Screening - Indianapolis".
        r"[-–]\s*(Indianapolis|Indy|Fort Wayne|Evansville|South Bend|Gary)\s*$"
    ),
    # "Practice for Women's VB Club @ Purdue Indy".
    "west lafayette": re.compile(
        # "Advisor Drop In - Indianapolis": the Indianapolis campus's own listing.
        r"\bPurdue (Indy|Indianapolis|Fort Wayne|Northwest)\b(?! ?500)|[-–]\s*Indianapolis\s*$"
    ),
    # Alumni chapters elsewhere: "Los Angeles Canes | 2026 ACC Championship Game Watch".
    "coral gables": re.compile(
        r"^\s*(?!(Miami|Candy)\b)[A-Z][A-Za-z.]*( [A-Z][A-Za-z.]*)? Canes \|"
    ),
    # "UF Jacksonville Meet & Greet - Brass Tacks Coffee Co.".
    "gainesville": re.compile(r"\bUF (Health )?Jacksonville\b"),
}


def names_other_campus(title: str | None, town: str | None) -> bool:
    """True when the title names another campus of the home town's university."""
    pattern = _OTHER_CAMPUS_TITLES_BY_TOWN.get((town or "").casefold())
    return bool(title and pattern and pattern.search(title))


# Town -> the names of its university's other campuses, as a venue or a
# source's own category writes them out: IU's shared calendar carries IU
# Northwest's student-activities feed ("IU Northwest Student Activities
# Calendar", venue "Indiana University Northwest"). Only a campus named in full
# counts: a building name or a school (the School of Medicine teaches in
# Bloomington too) says nothing certain, so those are left for a person.
_OTHER_CAMPUS_NAMES_BY_TOWN = {
    "bloomington": re.compile(
        r"\b(IU|Indiana University) (Indy|Indianapolis|Southeast|South Bend|Kokomo|Northwest|"
        r"East(?! Asian)|Fort Wayne|Columbus)\b|\b(IUPUI|IUPUC|Purdue Fort Wayne)\b"
    ),
}


def campus_named_elsewhere(
    venue: str | None, source_category: str | None, town: str | None
) -> bool:
    """True when the venue or the source's category names another campus of
    the home town's university."""
    pattern = _OTHER_CAMPUS_NAMES_BY_TOWN.get((town or "").casefold())
    if pattern is None:
        return False
    return any(pattern.search(value) for value in (venue, source_category) if value)


# Town -> nearby towns a venue or a trailing title part can name without a state:
# "Regal Greenwood & RPX", "Mini Professional Trip - Cedar Rapids".
_NEARBY_TOWNS = {
    "bloomington": re.compile(
        r"\b(Greenwood|Indianapolis|Martinsville|Bedford|Owen County)\b|"
        r",\s*(Spencer|Mitchell),\s*(IN|Indiana|United States)\b"
    ),
    "iowa city": re.compile(r"\b(Cedar Rapids|Des Moines)\b"),
    "evanston": re.compile(r"\b(Orland Park|Naperville|Schaumburg|Joliet)\b"),
    # "Tour – Sea Turtle Hospital" at UF's Whitney Laboratory in St. Augustine.
    "gainesville": re.compile(r"\b(Whitney Laboratory|St\.? Augustine)\b"),
    # "Collegiate Racing Series Homestead Miami" at Homestead-Miami Speedway.
    "west lafayette": re.compile(r"\bHomestead[- ]Miami\b"),
    # Cal's games at San Francisco's Chase Center.
    "berkeley": re.compile(r"\bChase Center\b"),
    # Toledo's Glass City Center.
    "ann arbor": re.compile(r"\b(Glass City Center|Toledo)\b"),
}


def names_nearby_town(title: str | None, venue: str | None, town: str | None) -> bool:
    """True when the venue, or the title's last dash-separated part, names a
    nearby town rather than the home town."""
    pattern = _NEARBY_TOWNS.get((town or "").casefold())
    if pattern is None:
        return False
    tail = re.split(r"\s[-–]\s", title or "")[-1] if re.search(r"\s[-–]\s", title or "") else ""
    return bool(pattern.search(venue or "") or pattern.fullmatch(tail.strip()))


# Town -> its own county. A title that opens with another county is held there:
# "Daviess County Together: A Conversation on ..." on IU's rural-engagement
# calendar, listed for Bloomington.
_HOME_COUNTIES = {
    "bloomington": {"monroe"},
    "iowa city": {"johnson"},
    "coral gables": {"miami-dade", "dade"},
    "bethlehem": {"northampton", "lehigh"},
    "college park": {"prince george's", "prince george’s", "prince georges"},
    "champaign": {"champaign"},
}
_LEADING_COUNTY = re.compile(r"^\s*([A-Z][\w'’.]*(?: [A-Z][\w'’.]*)?) County\b")
# Or closes with one after a dash: "Hoosier Health Check- Scott County".
_TRAILING_COUNTY = re.compile(r"[-–:]\s*([A-Z][\w'’.]*(?: [A-Z][\w'’.]*)?) County\s*$")


def names_other_county(title: str | None, town: str | None) -> bool:
    """True when the title opens or ends with a county other than the home town's."""
    home = _HOME_COUNTIES.get((town or "").casefold())
    match = _LEADING_COUNTY.search(title or "") or _TRAILING_COUNTY.search(title or "")
    return bool(home and match and match.group(1).casefold() not in home)


def from_other_campus_calendar(url: str | None, title: str | None = None) -> bool:
    """True when an event link sits under another campus's calendar, or its
    title names another campus."""
    if not url:
        return False
    parts = urlsplit(url)
    host = (parts.hostname or "").casefold()
    if _OTHER_CAMPUS_HOSTS.search(host):
        return True
    pattern = _OTHER_CAMPUS_CALENDARS.get(host)
    if pattern is None:
        return False
    first = parts.path.strip("/").split("/", 1)[0]
    if first and pattern.search(first):
        return True
    title_pattern = _OTHER_CAMPUS_TITLES.get(host)
    return bool(title and title_pattern and title_pattern.search(title))


# A school team "at" an opponent is an away game ("Indiana University Women's
# Rowing at Iowa"); "vs" is a home one. A watch party for an away game is in
# town, so it is kept.
_SPORTS = (
    r"football|basketball|soccer|volleyball|baseball|softball|field hockey|ice hockey|hockey|"
    r"rowing|golf|tennis|swimming|diving|wrestling|track|track and field|cross country|"
    r"lacrosse|gymnastics|water polo"
)
_AWAY_GAME = re.compile(
    rf"\b(university|college|IU|state)\b.*?\b({_SPORTS})\s+(at|@)\s|"
    # Or a school named only by its state or nickname: "California Men's Soccer
    # at Portland". "at the ..." or "at home" names a place, not an opponent.
    rf"\b(men|women)['\u2019]?s\s+({_SPORTS})(\s*&\s*({_SPORTS}))?\s+(at|@)\s+"
    r"(?!the\b|home\b)[A-Z]",
    re.IGNORECASE,
)
# A tailgate held at the other team's stadium: "IU vs Michigan Away Game Tailgate".
# Or a club's own listing: "Away Games v.s. Ohio University".
_AWAY_TAILGATE = re.compile(
    # "D2 at University of Illinois": a club hockey team's road game.
    r"\baway game tailgate\b|^\s*away games? (v\.?s\.?|at|@)\s|^\s*D[123] at\s"
    # "Ice Hockey Game @ Indiana 12/4".
    r"|\b(hockey|soccer|lacrosse|rugby|volleyball|basketball|baseball|softball) game @\s",
    re.IGNORECASE
)
_WATCH_PARTY = re.compile(r"\b(watch|viewing|screening)\b", re.IGNORECASE)

# A team entered in a tournament named for its host: "Indiana University Men's
# Golf Purdue Fall Invitational", "... Golf vs Illini Women's Invitational at
# Medinah". The school's own ("IU Fall Classic", "Indiana Invitational") names
# the school or the town, so one that names neither is away. The team is a
# "Men's"/"Women's" one, or baseball or softball: "Lions Club Golf Classic"
# names no school and "State Street Golf Classic" no team, and football has no
# invitationals ("Football vs Purdue ... Classic" is a home game).
_SCHOOL_SPORT = re.compile(
    rf"^(?P<school>.*?\b(university|college|IU|state)\b.*?)"
    rf"(\b(men|women)['\u2019]?s\s+({_SPORTS})|\b(baseball|softball))\b(?P<rest>.*)$",
    re.IGNORECASE,
)
_HOSTED_TOURNAMENT = re.compile(
    r"\b(invitational|classic|intercollegiate|shootout)\b", re.IGNORECASE
)
# Golf tournaments also go by "Tradition": "Women's Golf vs Landfall Tradition".
_GOLF_TOURNAMENT = re.compile(r"\bgolf\b.*\btradition\b", re.IGNORECASE)
_NOT_A_NAME = {
    "university", "college", "of", "the", "and", "at", "men", "mens", "women", "womens",
    "s", "am", "pm",
}


def _words(text: str) -> set[str]:
    words = re.findall(r"[a-z]+", text.casefold().replace("\u2019", "").replace("'", ""))
    return {w for w in words if w not in _NOT_A_NAME}


def _home_names(school: str, town: str | None) -> set[str]:
    """Words that name the home side: the school's own ("indiana"), its
    initials ("iu") and the town's."""
    names = _words(school)
    initials = "".join(w[0] for w in re.findall(r"\b[A-Z][a-z]+\b", school)
                       if w.casefold() not in {"men", "mens", "women", "womens", "the", "of"})
    if len(initials) >= 2:
        names.add(initials.casefold())
    if town:
        names |= _words(town)
    return names


def _at_other_schools_tournament(title: str, town: str | None) -> bool:
    match = _SCHOOL_SPORT.search(title)
    if match is None or not (
        _HOSTED_TOURNAMENT.search(match.group("rest")) or _GOLF_TOURNAMENT.search(title)
    ):
        return False
    return not (_words(match.group("rest")) & _home_names(match.group("school"), town))


# A home-town team "at" somewhere, named by the town rather than "University":
# "Iowa Ice Hockey at Nebraska" in Iowa City. "Pickup Basketball at the SRSC"
# names no town, so it stays.
_TOWN_TEAM_AT = re.compile(
    rf"^(?P<team>.*?)\b({_SPORTS})\s+(at|@)\s+(?!the\b)", re.IGNORECASE
)


# The same with the sport first: "Football - Clemson at Duke", "Women's
# Basketball - Clemson at Georgetown". The team must name the town, so
# "Basketball - Pickup at Fike" stays.
_SPORT_TEAM_AT = re.compile(
    rf"^\s*((men|women)['\u2019]?s\s+)?({_SPORTS})\s*[-\u2013:]\s*"
    r"(?P<team>[^-\u2013:]+?)\s+(at|@)\s+(?!the\b|home\b)",
    re.IGNORECASE,
)


def _town_team_away(title: str, town: str | None) -> bool:
    if not town:
        return False
    match = _TOWN_TEAM_AT.search(title) or _SPORT_TEAM_AT.search(title)
    if match is None:
        return False
    return bool(_words(match.group("team")) & _words(town))


# A watch party held by one of the school's clubs in another place: "Chicago
# Clemson Club - Watch Party". The town's own club ("Clemson Club - Watch
# Party") names no other place, so it stays.
_REMOTE_CLUB_WATCH = re.compile(
    r"^\s*(?P<place>.+?)\s+(?P<school>[\w]+)\s+club\s*[-\u2013:]\s*watch part(y|ies)\b",
    re.IGNORECASE,
)


def _remote_club_watch_party(title: str, town: str | None) -> bool:
    match = _REMOTE_CLUB_WATCH.search(title)
    if match is None or not town:
        return False
    town_words = _words(town)
    return bool(_words(match.group("school")) & town_words) and not (
        _words(match.group("place")) & town_words
    )


# A regatta named for another river: "Lehigh University Men's Rowing vs Head of
# the Schuylkill". One named for the home town's own river names the school or
# the town ("Head of the Lehigh"), so it stays.
_HEAD_OF_THE = re.compile(
    r"^(?P<school>.*?)\browing\b.*\bhead of the (?P<river>[\w ]+?)\s*$", re.IGNORECASE
)


def _away_regatta(title: str, town: str | None) -> bool:
    match = _HEAD_OF_THE.search(title)
    if match is None:
        return False
    return not (_words(match.group("river")) & _home_names(match.group("school"), town))


def is_away_game(title: str | None, town: str | None = None) -> bool:
    if not title:
        return False
    if _remote_club_watch_party(title, town):
        return True
    if _WATCH_PARTY.search(title):
        return False
    return (
        bool(_AWAY_GAME.search(title) or _AWAY_TAILGATE.search(title))
        or _at_other_schools_tournament(title, town)
        or _town_team_away(title, town)
        or _away_regatta(title, town)
    )


def _state_code(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip().rstrip(".")
    if value.upper() in _STATES:
        return value.upper()
    return _STATE_NAMES.get(value.casefold()) or _AP_STATES.get(value.casefold())


def _simplify(town: str) -> str:
    town = town.casefold().replace(".", "")
    town = re.sub(r"\bsaint\b", "st", town)
    return " ".join(town.split())


def _within_one_edit(a: str, b: str) -> bool:
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    i = j = edits = 0
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            i += 1
            j += 1
            continue
        edits += 1
        if edits > 1:
            return False
        if len(a) == len(b):
            i += 1
        j += 1
    return edits + (len(b) - j) <= 1


# Words that end a street, room or building name rather than a town.
_NOT_A_TOWN = re.compile(
    r"\b(st|street|ave|avenue|rd|road|dr|drive|blvd|boulevard|ln|lane|way|pl|place|ct|court|"
    r"pkwy|parkway|hwy|highway|pike|trail|circle|sq|square|room|rm|suite|ste|floor|fl|hall|"
    r"building|bldg|center|centre|auditorium|theater|theatre|campus|park|lobby|gallery|"
    # "Building 550, Peterson Laboratory".
    r"lab|labs|laboratory|laboratories|library|arena|stadium|museum|pavilion|annex|studio)\.?$",
    re.IGNORECASE,
)


_UNIT = re.compile(r"(suite|ste|unit|apt|#|floor|fl|room|rm)\.?\s*#?\s*\w{1,5}", re.IGNORECASE)


def _trailing_town(address: str) -> str | None:
    """'Lawrence County Courthouse Square 1005 15th St, Bedford': a street
    with a number, then a part that is only a name. Local listings often
    stop at the town and leave the state off."""
    parts = [p.strip() for p in address.split(",") if p.strip()]
    # "1140 IN-135, Greenwood, 46142": a ZIP code after the town, no state.
    if len(parts) >= 3 and re.fullmatch(r"\d{5}(-\d{4})?", parts[-1]):
        parts = parts[:-1]
    # "1395 Jordan St, Suite B, North Liberty": a suite or unit between.
    if len(parts) >= 3 and _UNIT.fullmatch(parts[-2]):
        del parts[-2]
    if len(parts) < 2 or not re.search(r"\d", parts[-2]):
        return None
    last = parts[-1]
    if not re.fullmatch(r"[A-Za-z][A-Za-z .'\-]*", last) or _NOT_A_TOWN.search(last):
        return None
    return last


def address_town(address: str | None) -> tuple[str, str | None] | None:
    """The (town, state code) an address names, or None when it names none.
    The state is None when the address gives a town but no state.

    The last "Town, ST" pair wins, since a venue name in front can itself
    contain a comma."""
    if not address:
        return None
    # "Indianapolis,, IN" and "(Delaware Township), NJ" as some listings write them.
    # "Washington, D.C. (Medstar Capitals IcePlex)": a trailing note in parentheses.
    # Dropped only when what is left ends with a town and state.
    note = re.match(r"^(.*?)\s*\([^()]*\)\s*$", address)
    if note and any(m.end() == len(note.group(1)) for m in _TOWN_STATE.finditer(note.group(1))):
        address = note.group(1)
    address = re.sub(r"[()]", "", re.sub(r",\s*(,\s*)+", ", ", address.replace("\n", ", ")))
    matches = list(_TOWN_STATE.finditer(address))
    if not matches:
        town = _trailing_town(address)
        return (town, None) if town else None
    town, state = matches[-1].group(1), matches[-1].group(2)
    # "123 Main St Bloomington" without a comma before the town: take the
    # trailing words that are not a street.
    town = re.sub(r"^.*\d\S*\s+", "", town).strip()
    code = _state_code(state)
    if not re.fullmatch(r"[A-Za-z][A-Za-z .'\-]*", town) or code is None:
        return None
    return town, code


def is_outside_home_town(
    *, address: str | None, venue: str | None, town: str | None, state: str | None
) -> bool:
    """True only when the event's own address names a town other than `town`
    (or the same town name in another state).

    The venue is read when the address names no town. It is also read when
    the address names the home town but the venue itself names another town
    *and its state* ("Athens, Ga."): some aggregators fill every event's
    address with their own town, while the venue says where the event is."""
    if not town:
        return False
    found_address = address_town(address)
    if found_address is not None and _names_other_town(found_address, town, state):
        return True
    found_venue = address_town(venue)
    if found_venue is None:
        return False
    if found_address is None:
        return _names_other_town(found_venue, town, state)
    return found_venue[1] is not None and _names_other_town(found_venue, town, state)


def _names_other_town(found: tuple[str, str | None], town: str, state: str | None) -> bool:
    found_town, found_state = found
    home_state = _state_code(state)
    if home_state and found_state and found_state != home_state:
        return True
    a, b = _simplify(found_town), _simplify(town)
    # "1 Main St Bethlehem, PA" has no comma between street and town, so the
    # town is only the end of what was read.
    last_words = " ".join(a.split()[-len(b.split()):])
    same_town = b in (a, last_words) or (len(b) >= 6 and _within_one_edit(last_words, b))
    return not same_town


# Another school's club tournament a team travels to: "University of Loyola
# Chicago Club Softball Series", "Drake University Mock Trial Tournament".
_SCHOOL_HOSTED = re.compile(
    r"^\s*(?P<school>university of [\w .&'-]+?|[\w .&'-]+? (university|college))\b"
    r".*\b(tournament|invitational|regatta|classic|club \w+ series)\s*$",
    re.IGNORECASE,
)


def at_other_school_event(title: str | None, city) -> bool:
    """True when the title opens with a school that is not one of the town's
    own (as listed on the city) and names a tournament it hosts. A town with
    no schools listed is left alone."""
    if not title or city is None:
        return False
    match = _SCHOOL_HOSTED.search(title)
    universities = getattr(city, "universities", None) or []
    if match is None or not universities:
        return False
    home = _words(city.name or "")
    for university in universities:
        home |= _home_names(university.name, None)
    return not (_words(match.group("school")) & home)


# A venue at another school: "University of Illinois", "MIchigan State rec center"
# for an Iowa City club's away meet.
# The school's name must hold a lowercase letter, so "IMU State Room" is not one.
_VENUE_SCHOOL = re.compile(
    r"\b[Uu]niversity of (?P<of>[A-Z][\w-]+)|\b(?P<state>[A-Z][\w-]*[a-z][\w-]*) [Ss]tate\b"
)


def venue_at_other_school(venue: str | None, city) -> bool:
    """True when the venue names a university other than the town's own (as
    listed on the city). A town with no schools listed is left alone."""
    universities = getattr(city, "universities", None) or []
    match = _VENUE_SCHOOL.search(venue or "")
    if match is None or not universities:
        return False
    home = _words(city.name or "")
    for university in universities:
        home |= _home_names(university.name, None)
    return not (_words(match.group("of") or match.group("state")) & home)


# A title that closes by naming where it is: "Mosaic Lamp Workshop in
# Allentown, Pennsylvania".
_TITLE_IN_TOWN = re.compile(rf"\bin ([A-Z][\w .'-]*, (?:{_STATE_ALTERNATIVES})\.?)\s*$")


def title_names_other_town(title: str | None, city) -> bool:
    """True when the title ends "in Town, State" and that is not the city."""
    match = _TITLE_IN_TOWN.search(title or "")
    if match is None or city is None:
        return False
    return is_outside_home_town(
        address=match.group(1), venue=None, town=city.name, state=city.state_or_region
    )


def candidate_outside_home_town(candidate, city) -> bool:
    if is_away_game(candidate.title, city.name if city is not None else None):
        return True
    if from_other_campus_calendar(candidate.canonical_url, candidate.title):
        return True
    if names_other_campus(candidate.title, city.name if city is not None else None):
        return True
    if campus_named_elsewhere(
        candidate.venue, candidate.source_category, city.name if city is not None else None
    ):
        return True
    if names_other_county(candidate.title, city.name if city is not None else None):
        return True
    if names_nearby_town(
        candidate.title, candidate.venue, city.name if city is not None else None
    ):
        return True
    if at_other_school_event(candidate.title, city):
        return True
    if venue_at_other_school(candidate.venue, city):
        return True
    if city is None:
        return False
    if title_names_other_town(candidate.title, city):
        return True
    return is_outside_home_town(
        address=candidate.address,
        venue=candidate.venue,
        town=city.name,
        state=city.state_or_region,
    )


def event_outside_home_town(event) -> bool:
    city = event.city
    if is_away_game(event.title, city.name if city is not None else None):
        return True
    if from_other_campus_calendar(event.canonical_url, event.title):
        return True
    if names_other_campus(event.title, city.name if city is not None else None):
        return True
    if campus_named_elsewhere(
        event.public_venue, event.source_category, city.name if city is not None else None
    ):
        return True
    if names_other_county(event.title, city.name if city is not None else None):
        return True
    if names_nearby_town(event.title, event.public_venue, city.name if city is not None else None):
        return True
    if at_other_school_event(event.title, city):
        return True
    if venue_at_other_school(event.public_venue, city):
        return True
    if city is None:
        return False
    if title_names_other_town(event.title, city):
        return True
    return is_outside_home_town(
        address=event.public_address,
        venue=event.public_venue,
        town=city.name,
        state=city.state_or_region,
    )


def source_has_own_geographic_filter(website) -> bool:
    config = website.approved_pattern or {}
    geo = config.get("geographic_filters") if isinstance(config, dict) else None
    if not geo:
        return False
    from app.schemas.geographic import GeographicFilterConfig

    try:
        return GeographicFilterConfig.model_validate(geo).has_any_rule()
    except ValueError:
        return False


def hide_out_of_town_events(db: Session, *, apply: bool) -> list[Any]:
    """Active events whose address names another town; deactivated when
    `apply` is set. Sources with their own geographic filter are skipped.
    Clears what was imported before the import-time check existed. Reads the
    events in batches (app.services.event_sweeps), so memory stays flat as the
    events table grows."""
    from app.services.event_sweeps import active_event_batches

    found: list[Any] = []
    for batch in active_event_batches(db):
        for event in batch:
            if event.website is not None and source_has_own_geographic_filter(event.website):
                continue
            if event_outside_home_town(event):
                found.append(event)
                if apply:
                    event.is_active = False
        # Committing each batch keeps its work if the process is stopped part
        # way, and lets the unchanged events of the batch be freed.
        if apply:
            db.commit()
    return found
