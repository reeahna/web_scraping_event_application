"""Reading a venue name and address out of a schema.org `location`.

Event markup publishes `location` in several shapes, all valid schema.org:

* a Place object: `{"@type": "Place", "name": "...", "address": {...}}`
* a bare string: `"location": "Memorial Hall"`
* a list mixing a Place with a VirtualLocation (hybrid events), or several
  Places;
* a Place with only an address and no name.

A plain `location.name` lookup only handles the first, so events from pages
using the others were stored with no venue and shown as "Venue TBD".
"""

from __future__ import annotations

import re
from typing import Any

from app.extraction.sanitize import strip_to_text

# Placeholders a source writes when it doesn't know the venue yet. They mean
# "no venue", so an event carrying one is still looked up on its own page.
_PLACEHOLDER_RE = re.compile(
    r"^\s*(tba|tbd|tbc|n/?a|none|to be (announced|determined|confirmed)|location tbd|"
    r"venue tbd|venue tba|location tba|see (the )?(event )?descriptions?)\.?\s*$",
    re.IGNORECASE,
)

_MAX_VENUE_LENGTH = 200

# The kind of session an online venue may name: "Virtual workshop",
# "Online class".
_SESSION_KIND = (
    r" (workshops?|sessions?|meetings?|class(es)?|programs?|seminars?|lectures?|"
    r"presentations?|trainings?|webinars?|events?|gatherings?|talks?|tours?)"
)

# A venue or address that names an online platform or stream and no place:
# "Online", "Zoom", "Livestream", "Via Live Webcast", "Virtual workshop". It is not a physical
# venue. A value that also names a place ("Kirk Hall and Online") is a hybrid
# event's and does not match.
_ONLINE_ONLY_RE = re.compile(
    # Northwestern's calendar can put the time before the place: "All Day Online",
    # "1:00 PM - 2:00 PM Online".
    r"^\s*(all day\s+|\d{1,2}(:\d\d)?\s*[ap]\.?m\.?\s*[-\u2013]\s*"
    r"\d{1,2}(:\d\d)?\s*[ap]\.?m\.?\s+)?"
    r"\(?\s*(via\s+)?((online|virtual)( event| only|" + _SESSION_KIND + r")?|zoom( meeting)?|"
    r"microsoft teams|teams|webex|google meet|livestream|web(inar)?|internet|tbd online|"
    r"to be announced online|(live\s+)?web\s*cast|live[- ]?stream(ed)?|"
    # NYC Parks lists its online meetings at "Virtual/Online Events".
    r"(virtual\s*/\s*online|online\s*/\s*virtual)( events?| workshops?)?)"
    # "Webinar (Online)". ("Online via Zoom" names two platforms and stays listed
    # unless it is for instructors, #125.)
    r"(\s*\(\s*(online|virtual)\s*\))?\s*\)?\s*\.?\s*$",
    re.IGNORECASE,
)


# An online venue followed by a note on how to join, and no place: "Virtual
# workshop - see reminder email for link", "Online (link sent after you
# register)". Every word of the note must be joining-instruction wording, and
# it must name a link, email or registration, so any place in the note keeps
# the location as it is: "Online - Kirk Hall, registration required" and
# "Online - Main Library, email for link" are hybrid venues, not online ones.
_JOIN_NOTE_SPLIT_RE = re.compile(r"\s+[-\u2013\u2014]\s+|\s*[:;,(|]\s*")
_JOIN_NOTE_KEY_RE = re.compile(
    r"\b(links?|e-?mails?|emailed|register(ed|ing)?|registration|rsvp|invite|invitation|"
    r"instructions|details|login|sign[- ]?up)\b",
    re.IGNORECASE,
)
_JOIN_NOTE_WORDS = frozenset(
    {
        "link", "links", "email", "emails", "e-mail", "e-mails", "emailed", "register",
        "registered", "registering", "registration", "registrants", "rsvp", "invite",
        "invitation", "instructions", "details", "login", "log-in", "sign-up", "signup",
        "sign", "up", "see", "check", "your", "you", "the", "a", "an", "for", "to", "in",
        "on", "of", "upon", "after", "before", "once", "with", "by", "will", "be", "is",
        "are", "sent", "provided", "shared", "given", "available", "required", "needed",
        "please", "reminder", "confirmation", "calendar", "event", "meeting", "session",
        "workshop", "zoom", "teams", "webex", "google", "meet", "access", "join", "joining",
        "info", "information", "more", "and", "or", "who", "those", "attendees",
        "participants", "receive", "get", "request", "requested",
    }
)


def _online_with_join_note(text: str) -> bool:
    parts = _JOIN_NOTE_SPLIT_RE.split(text, maxsplit=1)
    if len(parts) != 2:
        return False
    head, note = parts[0].strip(), parts[1].strip(" )")
    if not head or not _ONLINE_ONLY_RE.match(head) or not _JOIN_NOTE_KEY_RE.search(note):
        return False
    words = re.findall(r"[^\s.,;:!()\[\]/&+]+", note.casefold())
    return bool(words) and all(word in _JOIN_NOTE_WORDS for word in words)


def is_placeholder_venue(value: Any) -> bool:
    return isinstance(value, str) and bool(_PLACEHOLDER_RE.match(value))


# Meeting links and joining details: a Zoom, Teams, Google Meet or Webex link
# lets anyone join the meeting, and a meeting ID or passcode is a credential.
# Neither is a place, and neither may be shown publicly as a venue.
_MEETING_HOST = (
    r"(?:[a-z0-9-]+\.)*(?:zoom\.us|zoomgov\.com|teams\.microsoft\.com|teams\.live\.com|"
    r"meet\.google\.com|webex\.com)"
)
_MEETING_URL_RE = re.compile(
    r"(?:https?://)?" + _MEETING_HOST + r"(?:[/?#][^\s<>\"')\]]*)?", re.IGNORECASE
)
_MEETING_CREDENTIAL_RE = re.compile(
    r"\b(?:meeting|webinar|conference)\s*(?:id|number|no\.?|#)\s*[:#]?\s*\d[\d\s-]{4,}\d"
    r"|\bpass\s*code\b\s*[:=#]?\s*\S+"
    r"|\b(?:password|pwd|access\s*code|pin)\s*[:=#]\s*\S+",
    re.IGNORECASE,
)

# Online wording left around a removed meeting link: "and online at Zoom (...)",
# "Join via Zoom". It is trimmed from the ends of what is left, so only the
# place remains. A place that merely contains one of these words keeps it.
_ONLINE_WORDING = frozenset(
    {
        "online", "virtual", "zoom", "teams", "webex", "meet", "livestream", "livestreamed",
        "stream", "streamed", "streaming", "webcast", "webcasts", "webinar", "internet",
        "via", "on", "through", "at", "using", "in", "with", "and", "or", "the", "a", "an", "to",
        "be", "announced", "tbd", "only", "event", "events", "meeting", "meetings", "session",
        "sessions", "call", "conference", "link", "links", "register", "registration", "required",
        "for", "microsoft", "google", "live", "web", "cast", "join", "click", "here"
    }
)


def has_meeting_details(value: Any) -> bool:
    """True when a value holds a meeting link, meeting ID or passcode."""
    if not isinstance(value, str):
        return False
    return bool(_MEETING_URL_RE.search(value) or _MEETING_CREDENTIAL_RE.search(value))


def _trim_online_words(text: str) -> str:
    """Drops online wording and separators left at either end once a link is
    removed: "Rockefeller Library and zoom:" becomes "Rockefeller Library"."""
    parts = re.split(r"(\s+|[,;:|/()\[\]&+-])", text)

    def removable(part: str) -> bool:
        word = part.casefold().strip(".")
        return not word.isalnum() or word in _ONLINE_WORDING

    kept = [n for n, part in enumerate(parts) if part.strip() and not removable(part)]
    if not kept:
        return ""
    first, last = kept[0], kept[-1]
    trimmed = "".join(parts[first : last + 1])
    # Close a bracket the kept text opened: "Lits Building (Historic Store)".
    for opener, closer in (("(", ")"), ("[", "]")):
        if trimmed.count(opener) > trimmed.count(closer):
            trimmed += closer
    return trimmed.strip()


def without_meeting_details(value: Any) -> tuple[Any, bool]:
    """The value with meeting links, meeting IDs and passcodes taken out, and
    whether any were found. A value that held nothing else comes back as None.
    A value without meeting details is returned unchanged."""
    if not has_meeting_details(value):
        return value, False
    text = strip_to_text(_MEETING_URL_RE.sub(" ", value)) or ""
    text = _MEETING_URL_RE.sub(" ", text)
    text = _MEETING_CREDENTIAL_RE.sub(" ", text)
    text = re.sub(r"\(\s*\)|\[\s*\]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = _trim_online_words(text)
    if not text or _ONLINE_ONLY_RE.match(text) or _online_with_join_note(text):
        return None, True
    return text, True


def is_online_only_location(value: Any) -> bool:
    """True when a venue or address names only an online platform, stream or
    meeting link."""
    if not isinstance(value, str):
        return False
    text = strip_to_text(value)
    if not text:
        return False
    if _ONLINE_ONLY_RE.match(text) or _online_with_join_note(text):
        return True
    if has_meeting_details(value):
        cleaned, _ = without_meeting_details(value)
        return cleaned is None
    return False


def has_venue(raw: dict[str, Any]) -> bool:
    value = raw.get("venue")
    if not isinstance(value, str):
        return False
    text = strip_to_text(value)
    return bool(text) and not is_placeholder_venue(text)


def clean_venue(value: Any, title: str | None = None) -> str | None:
    """A usable venue name, or None for empty, placeholder, overlong (a
    paragraph, not a name) or title-repeating values."""
    if not isinstance(value, str):
        return None
    text = strip_to_text(value)
    if not text or len(text) < 2 or len(text) > _MAX_VENUE_LENGTH:
        return None
    if is_placeholder_venue(text):
        return None
    if title and text.casefold() == title.strip().casefold():
        return None
    return text


def address_text(value: Any) -> str | None:
    """A PostalAddress (or plain string) as one line."""
    if isinstance(value, str):
        return strip_to_text(value) or None
    if isinstance(value, dict):
        parts = [
            value.get("streetAddress"),
            value.get("addressLocality"),
            value.get("addressRegion"),
            value.get("postalCode"),
        ]
        texts = (str(p).strip() for p in parts if isinstance(p, str | int))
        joined = ", ".join(t for t in texts if t)
        return joined or None
    if isinstance(value, list) and value:
        return address_text(value[0])
    return None


def _is_virtual(node: dict[str, Any]) -> bool:
    types = node.get("@type")
    if isinstance(types, str):
        types = [types]
    return isinstance(types, list) and any("virtuallocation" in str(t).lower() for t in types)


def venue_from_location(value: Any) -> tuple[str | None, str | None]:
    """(venue name, address) from a schema.org `location` of any shape. A
    VirtualLocation is not a venue; a Place with only an address yields
    (None, address)."""
    if isinstance(value, str):
        return clean_venue(value), None
    if isinstance(value, list):
        address: str | None = None
        for item in value:
            venue, item_address = venue_from_location(item)
            if venue:
                return venue, item_address
            address = address or item_address
        return None, address
    if isinstance(value, dict):
        if _is_virtual(value):
            return None, None
        return clean_venue(value.get("name")), address_text(value.get("address"))
    return None, None
