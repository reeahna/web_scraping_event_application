import dataclasses
from datetime import date

from app.extraction.normalize import normalize_candidate
from app.extraction.transform import apply_transformations, parse_date_value, parse_time_value
from app.extraction.types import EventCandidate
from app.extraction.validate import validate_candidate
from app.schemas.extraction import SiteConfiguration, TransformationRuleConfig

CONFIG = SiteConfiguration(pattern_name="json_ld_event", listing_url="https://example.com/events")


def _raw_candidate(**raw_overrides) -> EventCandidate:
    raw = {
        "title": "  A Title  ",
        "canonical_url": "/events/x",
        "description": "<p>Hello <script>alert(1)</script>world</p>",
        "start_datetime": "2025-06-01",
        "end_datetime": None,
        "start_time": None,
        "end_time": None,
        "venue": "  Some   Venue  ",
        "address": None,
        "image": "/img/x.jpg",
        "source_category": None,
        "external_source_id": None,
    }
    raw.update(raw_overrides)
    return EventCandidate(
        raw=raw,
        title=None,
        canonical_url=None,
        description=None,
        start_date=None,
        start_time=None,
        end_date=None,
        end_time=None,
        timezone=None,
        venue=None,
        address=None,
        image_url=None,
        latitude=None,
        longitude=None,
        source_category=None,
        external_source_id=None,
        field_source_paths={},
        transformation_history=(),
        source_page="https://example.com/events",
        extraction_pattern="json_ld_event",
        warnings=(),
        raw_record_hash="deadbeef",
    )


def test_whitespace_normalization_on_title_and_venue():
    normalized = normalize_candidate(_raw_candidate(), CONFIG)
    assert normalized.title == "A Title"
    assert normalized.venue == "Some Venue"


def test_unicode_normalization_transformation():
    rules = [
        TransformationRuleConfig(field="title", kind="unicode_normalize", params={"form": "NFKC"})
    ]
    result, history = apply_transformations("café", rules)  # e + combining acute
    assert result == "café"
    assert history == ["unicode_normalize"]


def test_relative_urls_converted_to_absolute():
    normalized = normalize_candidate(_raw_candidate(), CONFIG)
    assert normalized.canonical_url == "https://example.com/events/x"
    assert normalized.image_url == "https://example.com/img/x.jpg"


def test_deterministic_date_parsing_repeated_calls_match():
    first = parse_date_value("June 1, 2025", ["%B %d, %Y"])
    second = parse_date_value("June 1, 2025", ["%B %d, %Y"])
    assert first == second == date(2025, 6, 1)


def test_date_parsing_falls_back_to_iso_when_no_format_matches():
    assert parse_date_value("2025-06-01", []) == date(2025, 6, 1)


def test_unparseable_date_produces_warning_not_a_crash():
    normalized = normalize_candidate(_raw_candidate(start_datetime="not a date"), CONFIG)
    assert normalized.start_date is None
    assert any("unparseable_start_date" in w for w in normalized.warnings)


def test_configured_site_timezone_applied_when_no_explicit_offset():
    config = SiteConfiguration(
        pattern_name="json_ld_event",
        listing_url="https://example.com/events",
        timezone="America/Chicago",
    )
    normalized = normalize_candidate(_raw_candidate(), config)
    assert normalized.timezone == "America/Chicago"


def test_explicit_offset_is_converted_to_the_site_timezone():
    config = SiteConfiguration(
        pattern_name="json_ld_event",
        listing_url="https://example.com/events",
        timezone="America/Chicago",
    )
    # 7 PM at UTC-4 (New York in June) is 6 PM in Chicago.
    normalized = normalize_candidate(
        _raw_candidate(start_datetime="2025-06-01T19:00:00-04:00"), config
    )
    assert normalized.start_time is not None
    assert normalized.start_time.tzinfo is None  # stored as naive wall-clock time
    assert normalized.start_time.isoformat() == "18:00:00"
    assert normalized.start_date.isoformat() == "2025-06-01"


def test_never_invents_missing_optional_fields():
    normalized = normalize_candidate(_raw_candidate(venue=None, address=None, image=None), CONFIG)
    assert normalized.venue is None
    assert normalized.address is None
    assert normalized.image_url is None


def test_description_sanitized_of_script_tags():
    normalized = normalize_candidate(_raw_candidate(), CONFIG)
    assert "<script" not in (normalized.description or "").lower()
    assert "world" in normalized.description


def test_invalid_coordinates_rejected():
    candidate = _raw_candidate()
    normalized = normalize_candidate(candidate, CONFIG)
    normalized = dataclasses.replace(normalized, latitude=200.0, longitude=0.0)
    result = validate_candidate(normalized, CONFIG)
    assert not result.is_valid
    assert any("latitude" in err for err in result.errors)


def test_missing_required_field_rejected():
    config = SiteConfiguration(
        pattern_name="json_ld_event",
        listing_url="https://example.com/events",
        required_fields=["title", "start_date", "canonical_url", "venue"],
    )
    normalized = normalize_candidate(_raw_candidate(venue=None), config)
    result = validate_candidate(normalized, config)
    assert not result.is_valid
    assert any("venue" in err for err in result.errors)


def test_one_invalid_candidate_does_not_affect_another_valid_one():
    valid = normalize_candidate(_raw_candidate(), CONFIG)
    invalid = normalize_candidate(_raw_candidate(title=None), CONFIG)
    valid_result = validate_candidate(valid, CONFIG)
    invalid_result = validate_candidate(invalid, CONFIG)
    assert valid_result.is_valid
    assert not invalid_result.is_valid


def test_time_parsing_accepts_iso_time_with_offset():
    parsed = parse_time_value("19:00:00-05:00", [])
    assert parsed is not None
    assert parsed.hour == 19


def test_parse_date_value_strips_ordinal_suffixes():
    # strptime cannot parse "6th"; the parser drops the ordinal first.
    assert parse_date_value("Sunday Sep 6th, 2026 @ 07:00 PM", ["%A %b %d, %Y @ %I:%M %p"]) == date(
        2026, 9, 6
    )
    assert parse_date_value("June 1st, 2025", ["%B %d, %Y"]) == date(2025, 6, 1)
    assert parse_date_value("22nd December 2025", ["%d %B %Y"]) == date(2025, 12, 22)


def test_html_entities_in_text_fields_are_decoded():
    candidate = normalize_candidate(
        _raw_candidate(title="Smith 2 &amp;amp; Ed 3: Rock &amp; Roll", venue="Bear&#8217;s Place"),
        CONFIG,
    )
    assert candidate.title == "Smith 2 & Ed 3: Rock & Roll"
    assert candidate.venue == "Bear’s Place"


def test_a_transformation_that_cannot_run_is_skipped_with_a_warning():
    # A config saved before regex rules were checked can still hold a pattern
    # the safe-regex guard refuses. The value is kept as extracted and the
    # candidate carries a warning instead of the whole preview crashing.
    config = SiteConfiguration(
        pattern_name="json_ld_event",
        listing_url="https://example.com/events",
        transformations=[
            TransformationRuleConfig(
                field="title",
                kind="regex_extract_group",
                params={"pattern": "(a+)+$", "group": 1},
            )
        ],
    )
    result = normalize_candidate(_raw_candidate(title="A Title"), config)
    assert result.title == "A Title"
    assert any(w.startswith("transformation_skipped:title:") for w in result.warnings)


def test_line_break_tags_in_a_venue_or_address_become_commas():
    # UC Berkeley's calendar joins a place's lines with "<br/>", which the
    # event card showed as literal text.
    normalized = normalize_candidate(
        _raw_candidate(
            venue="RSF Fieldhouse Court A<br/> RSF Fieldhouse Court B",
            address="2301 Bancroft Way&lt;br /&gt;Berkeley, CA<BR>",
        ),
        CONFIG,
    )
    assert normalized.venue == "RSF Fieldhouse Court A, RSF Fieldhouse Court B"
    assert normalized.address == "2301 Bancroft Way, Berkeley, CA"


def test_a_venue_without_line_breaks_is_unchanged():
    normalized = normalize_candidate(_raw_candidate(venue="Bar <Brew> & Co"), CONFIG)
    assert normalized.venue == "Bar <Brew> & Co"
