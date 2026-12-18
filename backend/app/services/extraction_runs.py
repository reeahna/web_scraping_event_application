"""ExtractionRunService / ExtractionPreviewService / EventPersistenceService.

Three plain functions — `run_detection`, `preview_extraction`,
`run_extraction` — not three classes, matching this codebase's existing
service-module style (see app.services.categorization, app.services.
websites). This is the only module that opens a Session; every fetch/
detect/extract/normalize/validate/dedup step it calls into (app.extraction.*)
is pure, Session-free, and independently unit-testable against fixtures.

Separation between detection, preview, and persistence is structural, not
just conventional:
  - run_detection never imports or calls anything that writes an Event row.
  - preview_extraction's body never calls repositories.event at all, so
    there is no code path by which a preview could persist anything.
  - run_extraction hard-guards on `website.approved_pattern` being set
    before doing anything else, and reads configuration exclusively from
    that frozen snapshot — never the live `configuration` draft.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.config import get_settings
from app.core.exceptions import AppError
from app.core.onboarding import (
    ACTIVE,
    DETECTED,
    DETECTING,
    DRAFT,
    FAILING,
    NEEDS_REVIEW,
    UNSUPPORTED,
)
from app.core.onboarding import can_transition as _can_transition
from app.core.redaction import REDACTED, ephemeral_secret
from app.core.timezones import local_date, resolve_zone_name
from app.core.url_safety import same_origin
from app.extraction.browser import (
    BrowserRenderFetchStrategy,
    BrowserStructuredResponseFetchStrategy,
)
from app.extraction.dedup import dedupe_within_run
from app.extraction.detail_pages import (
    DETAIL_SELECTORS_DISABLED_WARNING,
    detail_page_venue_rows,
    enrich_with_detail_pages,
    has_detail_field_selectors,
)
from app.extraction.detection import run_detection as detect_patterns
from app.extraction.diagnostics import (
    describe_zero_event_response,
    log_zero_event_diagnostics,
)
from app.extraction.event_page_fallback import fill_from_event_pages
from app.extraction.feed_links import feed_links
from app.extraction.fetch import (
    FetchStrategy,
    HttpFetchStrategy,
    content_type_allowed,
    describe_block_reason,
)
from app.extraction.inference.quality import evaluate_preview_quality
from app.extraction.inference.types import PreviewQualityResult
from app.extraction.normalize import normalize_candidate
from app.extraction.pagination import build_pagination_strategy, stated_total_pages
from app.extraction.recurrence import expand_candidates
from app.extraction.registry import REGISTRY
from app.extraction.request_recipe import (
    TOKEN_MAX_BYTES,
    parse_token,
    render_recipe,
    with_token,
)
from app.extraction.types import (
    EventCandidate,
    ExtractionResult,
    FetchRequest,
    FetchResponse,
    PatternDetectionResult,
    ValidationResult,
)
from app.extraction.unsupported import build_report
from app.extraction.validate import validate_candidate
from app.models.website import Website
from app.repositories.event import (
    count_upcoming_events_not_seen,
    create_event_from_candidate,
    described_event_urls,
    event_urls_with_time,
    event_urls_with_venue,
    find_existing_event_for_candidate,
    update_event,
)
from app.repositories.event_page_checks import recent_no_venue_urls, record_no_venue_pages
from app.repositories.event_provenance import record_import_provenance
from app.repositories.extraction_run import create_extraction_run
from app.repositories.unsupported_site_report import (
    create_unsupported_site_report,
    record_report_occurrence,
    should_create_new_report,
)
from app.schemas.browser import BrowserPlan, NetworkIdleAction, WaitForSelectorAction
from app.schemas.extraction import FetchConfig, SiteConfiguration
from app.services.attendability import candidate_not_attendable_reason
from app.services.categorization import active_rules_cached, reload_cached_rules
from app.services.geographic_filter import (
    annotate_candidate_geography,
    geo_needs_review,
    geo_should_drop,
)
from app.services.home_town import candidate_outside_home_town
from app.services.notifications import (
    SEVERITY_ERROR,
    SEVERITY_INFO,
    SEVERITY_WARNING,
    build_dedup_fingerprint,
    notify,
)
from app.services.rbac import users_with_permission
from app.services.websites import transition_website

CONSECUTIVE_FAILURE_THRESHOLD = 3
# Saving an import commits once per this many events, rather than three times
# per event (event, duplicate keys, provenance) as it used to. Every commit is
# a disk sync, so this is most of the speedup. A batch stays small so the
# write lock is held only briefly: pages keep reading during an import (WAL),
# and a sign-in or other write from the site waits a fraction of a second at
# most, not for the whole import.
IMPORT_COMMIT_BATCH_SIZE = 50


def _review_recipients(db: Session) -> list:
    return users_with_permission(db, "sites.approve")


def _website_action_url(website: Website) -> str:
    return f"/admin/websites/{website.id}"


# Notification.message is String(1000); the reason clause is capped well under
# that so the surrounding sentence is never what gets cut off.
_REASON_MAX_CHARS = 400

_FAILURE_REASON_PROSE = {
    "no_pattern_matched": "no detector matched the page structure",
    "browser_rendering_disabled": (
        "the page needs browser rendering, which is disabled for this deployment"
    ),
}


def _reason_prose(reason: str | None) -> str:
    """Turn a machine failure code into a phrase an operator can act on.

    Failure notifications used to say only *that* something failed, leaving the
    reader to open the extraction run to find out why. `describe_block_reason`
    deliberately returns None for codes it considers self-explanatory to a
    developer (`http_403`), so this adds the plain-language rendering that a
    notification needs.
    """
    if not reason:
        return "no reason was recorded"
    if reason in _FAILURE_REASON_PROSE:
        return _FAILURE_REASON_PROSE[reason]
    explanation = describe_block_reason(reason)
    if explanation:
        return explanation
    prefix, _, detail = reason.partition(":")
    if prefix == "challenge_marker":
        return f"the page returned an anti-bot challenge ({detail})"
    if prefix == "browser_error":
        return f"browser rendering raised {detail}"
    if prefix == "ssrf_blocked":
        return f"the URL was refused by SSRF protection ({detail})"
    if reason.startswith("http_"):
        return f"the site responded with HTTP {reason.removeprefix('http_')}"
    return reason


def _truncate_reason(text: str) -> str:
    if len(text) <= _REASON_MAX_CHARS:
        return text
    return text[: _REASON_MAX_CHARS - 1].rstrip() + "…"


def _failure_detail(*, blocked_reason: str | None, error_summary: str | None) -> str:
    """The 'why' sentence appended to a failure notification.

    Prefers the block reason (a fetch never happened) over candidate-level
    validation errors (the fetch worked, the data didn't).
    """
    if blocked_reason:
        return _truncate_reason(f"Reason: {_reason_prose(blocked_reason)}.")
    if error_summary:
        return _truncate_reason(f"Reason: {error_summary}")
    return "No specific error was recorded — open the extraction run for the full response."


def _draft_fetch_config(website: Website) -> FetchConfig:
    if website.configuration:
        try:
            return SiteConfiguration.model_validate(website.configuration).fetch
        except Exception:
            pass
    return FetchConfig()


# Patterns a discovered feed may be detected as. Only real feeds count, so a
# linked HTML page can never stand in for the listing.
_FEED_PATTERNS = frozenset({"ics_calendar", "rss_atom_events"})
_FEED_CONTENT_TYPES = (
    "text/calendar",
    "text/plain",
    "application/rss+xml",
    "application/atom+xml",
    "application/xml",
    "text/xml",
    "application/octet-stream",
)
# A discovered feed must carry at least this many entries, so a one-event
# "add to calendar" download is never taken for the calendar's feed.
_MIN_FEED_ENTRIES = 2


async def follow_advertised_feed(
    page: FetchResponse,
    notes: list[str] | None = None,
) -> tuple[FetchResponse, PatternDetectionResult] | None:
    """When a listing page links its own calendar feed (iCalendar or RSS/Atom),
    fetch that feed through the SSRF-safe HTTP strategy and detect it. Returns
    the feed's response and detection when a feed pattern recognises it, else
    None. At most MAX_FEED_CANDIDATES fetches; never follows a page that was
    itself blocked. When `notes` is given, one line per feed explains why it
    was or wasn't used, so an admin can see what was tried."""
    notes = notes if notes is not None else []
    if page.blocked_reason is not None or not page.text:
        return None
    links = feed_links(page.text, page.final_url)
    if not links:
        notes.append("feed: the page links no iCalendar or RSS/Atom feed")
        return None
    fetch_config = FetchConfig(allowed_content_types=_FEED_CONTENT_TYPES)
    fetch = HttpFetchStrategy()
    for url in links:
        response = await fetch.fetch(FetchRequest(url=url), fetch_config)
        if response.blocked_reason is not None:
            notes.append(f"feed {url}: blocked ({response.blocked_reason})")
            continue
        if response.status_code != 200:
            notes.append(f"feed {url}: HTTP {response.status_code}")
            continue
        detection = detect_patterns(response)
        if detection.pattern_name not in _FEED_PATTERNS:
            notes.append(
                f"feed {url}: not a calendar feed "
                f"(content type {response.content_type or 'unknown'})"
            )
            continue
        lowered = response.text.lower()
        entries = (
            lowered.count("begin:vevent")
            if detection.pattern_name == "ics_calendar"
            else lowered.count("<item") + lowered.count("<entry")
        )
        if entries < _MIN_FEED_ENTRIES:
            notes.append(f"feed {url}: only {entries} entr{'y' if entries == 1 else 'ies'}")
            continue
        notes.append(f"feed {url}: used ({detection.pattern_name}, {entries} entries)")
        return response, detection
    return None


def _home_town_filter_applies(config: SiteConfiguration) -> bool:
    """The home-town check runs where no admin-set geographic filter already
    says what the source covers."""
    return get_settings().home_town_filter_enabled and not (
        config.geographic_filters and config.geographic_filters.has_any_rule()
    )


def _left_out_of_town(
    config: SiteConfiguration, website: Website
) -> Callable[[EventCandidate], bool]:
    """The same geographic and home-town decisions the import acts on after
    extraction, asked before an event page is fetched, so the page-lookup
    budget is spent only on events the run will keep."""
    home_town = _home_town_filter_applies(config)

    def excluded(candidate: EventCandidate) -> bool:
        if geo_should_drop(candidate):
            return True
        return home_town and candidate_outside_home_town(candidate, website.city)

    return excluded


def _import_filter_reason(
    config: SiteConfiguration, website: Website
) -> Callable[[EventCandidate], str | None]:
    """Which of the import's filters would leave a valid event out, in the
    order run_extraction applies them: the geographic filter, the home-town
    check, then attendability. None when all three keep it. Duplicates and
    updates to stored events are decided only by an import."""
    home_town = _home_town_filter_applies(config)
    attendability = get_settings().attendability_filter_enabled

    def reason(candidate: EventCandidate) -> str | None:
        if geo_should_drop(candidate):
            return "geographic filter"
        if home_town and candidate_outside_home_town(candidate, website.city):
            return "outside home town"
        if attendability:
            return candidate_not_attendable_reason(candidate)
        return None

    return reason


def _fallback_timezone(website: Website) -> str | None:
    if website.timezone_override:
        return website.timezone_override
    if website.city is not None:
        return website.city.timezone
    return None


def _response_metadata(response: FetchResponse) -> dict:
    metadata = {
        "status_code": response.status_code,
        "content_type": response.content_type,
        "redirect_count": len(response.redirect_history),
        "body_hash": response.body_hash,
        "truncated": response.truncated,
    }
    if response.pagination:
        # Token-free browser-pagination diagnostics (pages, total, stop reason,
        # per-page rows) for the run detail view.
        metadata["pagination"] = response.pagination
    return metadata


def _run_response_metadata(
    website: Website, config: SiteConfiguration, outcome: _PipelineOutcome, *, run_type: str
) -> dict | None:
    """The last response's metadata, plus, when the run read no events, a
    sanitized description of what the source sent (app.extraction.diagnostics)
    so the run shows whether it was blocked, empty or a different page."""
    if outcome.last_response is None:
        return None
    metadata = _response_metadata(outcome.last_response)
    if not outcome.outcomes:
        diagnostics = describe_zero_event_response(outcome.last_response, config)
        metadata["zero_event_diagnostics"] = diagnostics
        log_zero_event_diagnostics(website.id, run_type, diagnostics)
    return metadata


def _pagination_warning(response: FetchResponse | None) -> str | None:
    if response is None or not response.pagination:
        return None
    p = response.pagination
    return (
        f"browser_pagination: {p.get('pages_fetched')} page(s), "
        f"reported total {p.get('reported_total')}, "
        f"captured {p.get('captured_records')} ({p.get('unique_records')} unique); "
        f"stop reason {p.get('stop_reason')}"
    )


# --- Detection ------------------------------------------------------------


@dataclass(frozen=True)
class DetectionOutcome:
    """A detection's ExtractionResult plus the response and raw detection it
    was derived from — configuration inference needs the response body, and
    re-fetching it would be a second, pointless request against the site."""

    result: ExtractionResult
    response: FetchResponse
    detection: PatternDetectionResult
    listing_url: str


async def run_detection(
    db: Session, website: Website, *, correlation_id: str | None = None
) -> ExtractionResult:
    outcome = await run_detection_detailed(db, website, correlation_id=correlation_id)
    return outcome.result


async def run_detection_detailed(
    db: Session, website: Website, *, correlation_id: str | None = None
) -> DetectionOutcome:
    listing_url = website.event_listing_url or website.base_url
    if not listing_url:
        raise AppError("Website has no listing URL or base URL to detect against.", status_code=409)

    started_at = datetime.now(UTC)
    fetch = HttpFetchStrategy()
    response = await fetch.fetch(FetchRequest(url=listing_url), _draft_fetch_config(website))
    detection = detect_patterns(response)
    if detection.pattern_name in (None, "generic_html_cards") and not response.blocked_reason:
        # The page is unreadable, or readable only by scraping its markup. If
        # it links its own calendar feed, the feed *is* the source — dated,
        # structured and far cheaper to process than a long rendered listing —
        # and everything below runs against it.
        feed_notes: list[str] = []
        followed = await follow_advertised_feed(response, feed_notes)
        if followed is not None:
            response, detection = followed
            listing_url = response.final_url
        detection.evidence["feed_notes"] = feed_notes
    completed_at = datetime.now(UTC)

    # A "no confident winner" result can still carry a plausible-but-below-
    # threshold candidate (detection.evidence["winner"] is set whenever some
    # detector matched at all, even if the merged result was demoted to
    # needs_review). Blocked responses never have a usable winner, so they
    # always fall through to UNSUPPORTED regardless of `needs_review`.
    has_plausible_candidate = (
        response.blocked_reason is None
        and detection.pattern_name is None
        and detection.needs_review
        and detection.evidence.get("winner") is not None
    )
    if response.blocked_reason is not None:
        status = "blocked"
    elif detection.pattern_name is not None:
        status = "success"
    elif has_plausible_candidate:
        status = "needs_review"
    else:
        status = "unsupported"

    onboarding_target = (
        DETECTED
        if status == "success"
        else NEEDS_REVIEW
        if status == "needs_review"
        else UNSUPPORTED
    )

    # DRAFT can only ever move to DETECTING first — DETECTED/NEEDS_REVIEW/
    # UNSUPPORTED are all reached from there, never directly from DRAFT.
    if website.onboarding_status == DRAFT:
        transition_website(db, website, DETECTING)

    if status == "success":
        proposed_configuration = _build_proposed_configuration(website, detection, listing_url)
        website.proposed_pattern = {
            "detection": _detection_dict(detection, completed_at),
            "configuration": proposed_configuration.model_dump(mode="json"),
        }
    else:
        website.proposed_pattern = {
            "detection": _detection_dict(detection, completed_at),
            "configuration": None,
        }

    if _can_transition(website.onboarding_status, onboarding_target):
        transition_website(db, website, onboarding_target)

    db.commit()

    # Created before the unsupported-report write below so the report can
    # reference a real run id (same ordering rationale as run_extraction's
    # EventProvenance rows).
    run = create_extraction_run(
        db,
        website_id=website.id,
        configuration_version=website.configuration_version,
        pattern_name=detection.pattern_name,
        run_type="detection",
        status=status,
        source_url=listing_url,
        final_url=response.final_url,
        warnings=list(detection.warnings),
        detector_evidence=detection.evidence,
        response_metadata=_response_metadata(response),
        started_at=started_at,
        completed_at=completed_at,
        correlation_id=correlation_id,
    )

    if onboarding_target == UNSUPPORTED:
        report_data = build_report(
            website_id=website.id,
            submitted_url=listing_url,
            response=response,
            detection=detection,
            failure_reason=response.blocked_reason or "no_pattern_matched",
        )
        if should_create_new_report(db, website.id, report_data.fingerprint):
            create_unsupported_site_report(db, report_data, extraction_run_id=run.id)
        else:
            record_report_occurrence(db, website.id, report_data.fingerprint, run_id=run.id)

        if detection.browser_required:
            notify(
                db,
                notification_type="website_browser_required",
                severity=SEVERITY_WARNING,
                title=f"{website.name}: browser rendering required",
                message=(
                    f"Detection on '{website.name}' indicates this site requires browser "
                    "rendering, which isn't supported yet. Recommended next step: revisit "
                    "once Playwright support is added."
                ),
                recipients=_review_recipients(db),
                related_resource_type="website",
                related_resource_id=website.id,
                action_url=_website_action_url(website),
                dedup_fingerprint=build_dedup_fingerprint(
                    "website_browser_required", str(website.id), report_data.fingerprint
                ),
                correlation_id=correlation_id,
            )
        else:
            notify(
                db,
                notification_type="website_detection_unsupported",
                severity=SEVERITY_WARNING,
                title=f"{website.name}: detection unsupported",
                message=(
                    f"No detector could confidently match '{website.name}': "
                    f"{_reason_prose(report_data.failure_reason)}. "
                    "Open the website to review the detector evidence."
                ),
                recipients=_review_recipients(db),
                related_resource_type="website",
                related_resource_id=website.id,
                action_url=_website_action_url(website),
                dedup_fingerprint=build_dedup_fingerprint(
                    "website_detection_unsupported", str(website.id), report_data.fingerprint
                ),
                correlation_id=correlation_id,
            )
    elif onboarding_target == NEEDS_REVIEW:
        notify(
            db,
            notification_type="website_needs_review",
            severity=SEVERITY_INFO,
            title=f"{website.name}: low-confidence detection needs review",
            message=(
                f"Detection on '{website.name}' found a plausible pattern below the "
                "confidence threshold. Review the detector evidence and select a pattern."
            ),
            recipients=_review_recipients(db),
            related_resource_type="website",
            related_resource_id=website.id,
            action_url=_website_action_url(website),
            dedup_fingerprint=build_dedup_fingerprint(
                "website_needs_review", str(website.id), str(website.configuration_version)
            ),
            correlation_id=correlation_id,
        )

    return DetectionOutcome(
        result=ExtractionResult(
            status=status,
            run_id=run.id,
            pattern=detection.pattern_name,
            source_url=listing_url,
            final_url=response.final_url,
            events_found=0,
            events_valid=0,
            events_rejected=0,
            events_inserted=0,
            events_updated=0,
            duplicates_skipped=0,
            warnings=tuple(detection.warnings),
            errors=(),
            evidence=detection.evidence,
        ),
        response=response,
        detection=detection,
        listing_url=listing_url,
    )


def _detection_dict(detection: PatternDetectionResult, detected_at: datetime) -> dict:
    return {
        "pattern_name": detection.pattern_name,
        "confidence": detection.confidence,
        "evidence": detection.evidence,
        "discovered_endpoints": list(detection.discovered_endpoints),
        "browser_required": detection.browser_required,
        "warnings": list(detection.warnings),
        "detector_version": detection.detector_version,
        "detected_at": detected_at.isoformat(),
    }


def _build_proposed_configuration(
    website: Website, detection: PatternDetectionResult, listing_url: str
) -> SiteConfiguration:
    kwargs: dict = {"pattern_name": detection.pattern_name}
    if (
        detection.pattern_name
        in ("wordpress_rest", "the_events_calendar", "livewhale_json", "paged_json_events")
        and detection.discovered_endpoints
    ):
        kwargs["api_endpoint"] = detection.discovered_endpoints[0]
    else:
        kwargs["listing_url"] = listing_url
    return SiteConfiguration(**kwargs)


# --- Shared pipeline (preview + persistent runs) --------------------------


@dataclass(frozen=True)
class _PipelineOutcome:
    outcomes: list[tuple[EventCandidate, ValidationResult]]
    warnings: list[str]
    first_response: FetchResponse | None
    last_response: FetchResponse | None
    response_hash_by_page: dict[str, str]
    # Event pages read this run that named no venue an event still needed.
    pages_without_venue: frozenset[str] = frozenset()


def _total_from_response(response: FetchResponse, total_path: str | None) -> int | None:
    """The integer at `total_path` (dotted) in a JSON response, used as a
    pagination stop condition. None when absent or not an integer."""
    if not total_path:
        return None
    import json

    try:
        node = json.loads(response.text)
    except (json.JSONDecodeError, ValueError):
        return None
    for segment in total_path.split("."):
        if isinstance(node, dict) and segment in node:
            node = node[segment]
        else:
            return None
    return node if isinstance(node, int) and not isinstance(node, bool) else None


# Run warnings meaning the listing was not read to its end: a page or event
# cap stopped the walk, or a later page was blocked. A run carrying any of
# them is incomplete, and its absences say nothing about what the source
# still lists.
PAGE_CAP_WARNING = "pagination_max_pages_reached"
# A record served on two different pages of one walk means the source's page
# boundaries moved while it was being read, so as many other records were
# probably never served at all.
PAGE_OVERLAP_WARNING = "pagination_overlap"
# A later page of a numbered feed gave no records although it was not the
# listing's end: it could not be read, or the feed states more pages. The walk
# stops there, but the run says so instead of passing as complete.
UNREAD_PAGE_WARNING = "pagination_stopped_at_unread_page"
INCOMPLETE_LISTING_WARNINGS = (
    PAGE_CAP_WARNING,
    PAGE_OVERLAP_WARNING,
    "recipe_max_pages_reached",
    "max_events_reached",
    "pagination_stopped_at_block",
    UNREAD_PAGE_WARNING,
)


def listing_incomplete(warnings) -> bool:
    """Whether a run's warnings say it stopped before the end of the listing."""
    return any(
        str(w).split(":", 1)[0] in INCOMPLETE_LISTING_WARNINGS for w in (warnings or ())
    )


def _is_json(response: FetchResponse | None) -> bool:
    return response is not None and "json" in (response.content_type or "").lower()


def _body_start_kind(body: bytes) -> str:
    """What a body that does not start as JSON starts with, by its leading
    bytes only (never quoted): a compressed format's signature, an HTML page,
    a byte order mark, or other text or binary data."""
    head = body.lstrip(b" \t\r\n")[:4]
    if not head:
        return "empty"
    if head[:2] == b"\x1f\x8b":
        return "gzip"
    if head == b"\x28\xb5\x2f\xfd":
        return "zstd"
    # zlib: deflate method (CM 8), window size CINFO at most 7, and the
    # header checksum (FCHECK) valid.
    if (
        len(head) >= 2
        and head[0] & 0x0F == 8
        and head[0] >> 4 <= 7
        and (head[0] * 256 + head[1]) % 31 == 0
    ):
        return "zlib"
    if head[:3] == b"\xef\xbb\xbf":
        return "bom"
    if head[:1] == b"<":
        return "html"
    if head and all(32 <= b < 127 for b in head):
        return "text"
    return "binary"


_KNOWN_CODINGS = frozenset({"gzip", "x-gzip", "deflate", "br", "zstd", "compress", "identity"})


def _encoding_label(headers: dict[str, str]) -> str:
    """The response's Content-Encoding as a label built only from known
    coding names: "none" when absent, each coding in order joined by "-"
    (e.g. "gzip-br"), and "unknown" for any other value, so no header text
    from the source is ever recorded."""
    value = next((v for k, v in (headers or {}).items() if k.lower() == "content-encoding"), "")
    tokens = [t.strip().lower() for t in value.split(",") if t.strip()]
    if not tokens:
        return "none"
    labels = [t if t in _KNOWN_CODINGS else "unknown" for t in tokens[:4]]
    return "-".join(labels)


def _invalid_json_kind(text: str, exc: ValueError) -> str:
    """Where a body stopped being JSON, without quoting it: the body ends
    before the document does (apparent truncation; parsing alone cannot say
    why, for example whether the server stopped sending), something before the
    JSON starts, something after it ends, or a fault inside it (with its
    position as a percentage of the body). Invalid UTF-8 is not a fault here:
    the body is decoded with replacement characters before parsing."""
    stripped = text.lstrip()
    if stripped[:1] not in ("{", "["):
        return "invalid_json_prefix"
    position = getattr(exc, "pos", None)
    message = getattr(exc, "msg", "")
    if message.startswith("Extra data"):
        return "invalid_json_extra_data"
    if message.startswith("Unterminated string"):
        # No closing quote before the body ended: a string still open at the
        # end of the input. (A stray newline or tab inside a string is an
        # "Invalid control character" fault instead.)
        return "invalid_json_apparent_truncation"
    if isinstance(position, int):
        if position >= len(text.rstrip()):
            return "invalid_json_apparent_truncation"
        percent = position * 100 // max(len(text), 1)
        return f"invalid_json_at_{percent}pct"
    return "invalid_json"


def _unread_page_reason(
    response: FetchResponse,
    page_number: int,
    *,
    stated_here: int | None,
    stated_before: int | None,
    json_feed: bool,
) -> str | None:
    """Why a later page of a JSON feed that gave no records was not the
    listing's end, or None when it was. `stated_here` is the page count this
    page states; `stated_before` the largest count earlier pages stated;
    `json_feed` says the first page was JSON. Names only the kind of problem,
    never page content.

    A page within the stated count should have records, so an empty one is
    not the end. The page's own count is the newest word on the listing's
    length: when it says the listing now ends before this page, the empty page
    is the end. Without any stated count, an empty page is the end."""
    if not (json_feed or _is_json(response)):
        return None
    body = response.body or b""
    if not body.strip():
        return "empty_body"
    text = response.text
    try:
        json.loads(text)
    except ValueError as exc:
        encoding = _encoding_label(response.headers)
        if body.startswith(b"\x1f\x8b"):
            return f"still_gzip:{len(body)}_bytes:encoding_{encoding}"
        kind = _invalid_json_kind(text, exc)
        if kind == "invalid_json_prefix":
            kind = f"{kind}_{_body_start_kind(body)}"
        return f"{kind}:{len(body)}_bytes:encoding_{encoding}"
    expected = stated_here if stated_here is not None else stated_before
    if expected is not None and expected >= page_number:
        return f"no_records_of_{expected}_pages"
    return None


def _one_more_page(config: SiteConfiguration) -> SiteConfiguration:
    pagination = config.pagination.model_copy(
        update={"max_pages": config.pagination.max_pages + 1}
    )
    return config.model_copy(update={"pagination": pagination})


async def _fetch_legacy_pages(
    config: SiteConfiguration,
    pattern,
    fetch: FetchStrategy,
    all_candidates: list[EventCandidate],
    warnings: list[str],
    response_hash_by_page: dict[str, str],
) -> tuple[FetchResponse | None, FetchResponse | None, bool]:
    """The endpoint/fetch-config page loop (unchanged behaviour)."""
    pagination = build_pagination_strategy(config)
    request_url = config.api_endpoint or config.listing_url
    if not request_url:
        raise AppError("Site configuration has no listing_url or api_endpoint", status_code=409)
    # A pattern may complete its endpoint (LiveWhale only returns venues and
    # descriptions when they are asked for by name).
    prepare = getattr(pattern, "request_url", None)
    if callable(prepare):
        request_url = prepare(request_url, config)
    visited_urls: set[str] = set()
    seen_hashes: set[str] = set()
    current_request: FetchRequest | None = FetchRequest(
        url=request_url,
        method=config.fetch.method,
        headers=config.fetch.headers,
        params=config.fetch.query_params,
        json_body=config.fetch.json_body,
    )
    response: FetchResponse | None = None
    first_response: FetchResponse | None = None
    last_ok_response: FetchResponse | None = None
    page_index = 0
    max_events_reached = False
    records_on_earlier_pages: set[str] = set()
    repeated_records = 0
    expected_pages: int | None = None
    while current_request is not None:
        response = await fetch.fetch(current_request, config.fetch)
        if first_response is None:
            first_response = response
        if response.blocked_reason is not None:
            # A block on a *later* page (after earlier pages already yielded
            # events — often a rate-limit 429 on a paginated calendar) just ends
            # the walk; the events already gathered stand and the run is not a
            # failure. Only a block with no events at all is a real block, so
            # keep the blocked response as the outcome in that case.
            if all_candidates and last_ok_response is not None:
                warnings.append(f"pagination_stopped_at_block:{response.blocked_reason}")
                response = last_ok_response
            break
        if not content_type_allowed(response.content_type, config.fetch):
            warnings.append(f"unexpected_content_type:{response.content_type}")
            if page_index > 0 and config.pagination.strategy == "query_param":
                # A later page that is an error or HTML page is not the end
                # of the listing.
                warnings.append(f"{UNREAD_PAGE_WARNING}:{page_index + 1}:unexpected_content_type")
            break
        response_hash_by_page[response.final_url] = response.body_hash
        last_ok_response = response
        # The largest page count earlier pages stated: a later page that
        # drops its own page count is still held to it.
        pages_stated_before = expected_pages
        stated_here: int | None = None
        if config.pagination.strategy == "query_param":
            stated_here = stated_total_pages(response)
            if stated_here is not None:
                expected_pages = max(expected_pages or 0, stated_here)
        page_candidates = pattern.extract(response, config)
        page_records = {c.raw_record_hash for c in page_candidates if c.raw_record_hash}
        repeated_records += len(page_records & records_on_earlier_pages)
        records_on_earlier_pages |= page_records
        remaining_capacity = config.pagination.max_events - len(all_candidates)
        if len(page_candidates) > remaining_capacity:
            page_candidates = page_candidates[: max(remaining_capacity, 0)]
            max_events_reached = True
        all_candidates.extend(page_candidates)
        if max_events_reached:
            warnings.append("max_events_reached")
            visited_urls.add(response.final_url)
            seen_hashes.add(response.body_hash)
            break
        # A numbered query-parameter feed has ended when a page comes back
        # with no records; asking for page after empty page up to the cap
        # only spends requests (IU's feed answered pages 16 to 25 empty).
        if config.pagination.strategy == "query_param" and not page_candidates:
            if page_index > 0:
                reason = _unread_page_reason(
                    response, page_index + 1,
                    stated_here=stated_here,
                    stated_before=pages_stated_before,
                    json_feed=_is_json(first_response),
                )
                if reason is not None:
                    warnings.append(f"{UNREAD_PAGE_WARNING}:{page_index + 1}:{reason}")
            break
        # Ask the strategy for the next page as if the cap allowed one more,
        # so the walk can tell "the listing ended" apart from "we stopped at
        # the cap while the source still had pages". Only the second is a
        # truncation, and it is said out loud instead of passing as complete.
        at_page_cap = page_index + 1 >= config.pagination.max_pages
        next_request = pagination.next_request(
            response, page_index, _one_more_page(config) if at_page_cap else config,
            visited_urls=frozenset(visited_urls), seen_body_hashes=frozenset(seen_hashes),
        )
        visited_urls.add(response.final_url)
        seen_hashes.add(response.body_hash)
        if next_request is None:
            break
        if at_page_cap:
            warnings.append(f"{PAGE_CAP_WARNING}:{config.pagination.max_pages}")
            break
        current_request = next_request
        page_index += 1
        # Space out page requests: many calendars rate-limit (HTTP 429) a rapid
        # sequential walk. The per-source delay applies only between pages, never
        # before the first fetch.
        if config.fetch.rate_limit_delay_seconds > 0:
            await asyncio.sleep(config.fetch.rate_limit_delay_seconds)
    if repeated_records:
        warnings.append(f"{PAGE_OVERLAP_WARNING}:{repeated_records}_records_on_two_pages")
    return first_response, response, max_events_reached


def _token_step_blocked(response: FetchResponse, problem: str) -> FetchResponse:
    """A failed token step as the run's response: blocked, with the body (which
    could hold a token-like value) dropped."""
    return replace(
        response, body=b"", body_hash=hashlib.sha256(b"").hexdigest(),
        headers={}, blocked_reason=f"token_step:{problem}",
    )


async def _fetch_recipe_token(
    recipe, fetch: FetchStrategy, config: SiteConfiguration, now: datetime, timezone: str | None
) -> str | FetchResponse:
    """Run a recipe's token step: one GET to its same-site token URL through
    the same fetch strategy as every other request (SSRF checks on every hop),
    with every hop held to the endpoint's origin before it connects, the body
    capped just above TOKEN_MAX_BYTES, and the recipe's own headers (e.g.
    Referer). Returns the token, or a blocked FetchResponse that stops the run.
    The token lives only in the caller's run; it is never stored or logged."""
    step = recipe.token_step
    rendered = render_recipe(recipe, now_utc=now, timezone=timezone)
    headers = {k: v for k, v in rendered.headers.items() if k.lower() != "content-type"}
    token_fetch_config = config.fetch.model_copy(
        update={"max_response_bytes": TOKEN_MAX_BYTES}
    )
    response = await fetch.fetch(
        FetchRequest(url=step.url, headers=headers, same_origin_as=recipe.endpoint),
        token_fetch_config,
    )
    if response.blocked_reason is not None:
        return _token_step_blocked(response, response.blocked_reason)
    if not 200 <= response.status_code < 300:
        return _token_step_blocked(response, f"http_{response.status_code}")
    if not same_origin(response.final_url, recipe.endpoint):
        # Unreachable through HttpFetchStrategy (same_origin_as stops earlier);
        # kept for any other FetchStrategy.
        return _token_step_blocked(response, "cross_origin_redirect")
    if response.truncated or len(response.body) > TOKEN_MAX_BYTES:
        return _token_step_blocked(response, "response_too_large")
    token = parse_token(response.body)
    if token is None:
        return _token_step_blocked(response, "not_a_token")
    return token


def _scrub_token(response: FetchResponse, token: str) -> FetchResponse:
    """`response` with `token` removed from every URL and header it carries,
    so nothing the run records (final URL, redirects, diagnostics) holds it."""
    def scrub(text: str) -> str:
        return text.replace(token, REDACTED) if text else text

    return replace(
        response,
        request_url=scrub(response.request_url),
        final_url=scrub(response.final_url),
        redirect_history=tuple(scrub(u) for u in response.redirect_history),
        headers={k: scrub(v) for k, v in response.headers.items()},
    )


async def _fetch_recipe_pages(
    config: SiteConfiguration,
    pattern,
    fetch: FetchStrategy,
    all_candidates: list[EventCandidate],
    warnings: list[str],
    response_hash_by_page: dict[str, str],
    *,
    fallback_timezone: str | None,
) -> tuple[FetchResponse | None, FetchResponse | None, bool]:
    """Render the captured request recipe per page and walk offset/page
    pagination with bounded stop conditions. Same fetch strategy, SSRF, and
    byte caps as every other request — no Playwright at import time."""
    recipe = config.request_recipe
    timezone = resolve_zone_name(config.timezone, fallback_timezone)
    now = datetime.now(UTC)
    if recipe.token_step is None:
        return await _walk_recipe_pages(
            config, pattern, fetch, all_candidates, warnings, response_hash_by_page,
            now=now, timezone=timezone, token=None,
        )
    token_result = await _fetch_recipe_token(recipe, fetch, config, now, timezone)
    if isinstance(token_result, FetchResponse):
        return token_result, token_result, False
    with ephemeral_secret(token_result):
        return await _walk_recipe_pages(
            config, pattern, fetch, all_candidates, warnings, response_hash_by_page,
            now=now, timezone=timezone, token=token_result,
        )


async def _walk_recipe_pages(
    config: SiteConfiguration,
    pattern,
    fetch: FetchStrategy,
    all_candidates: list[EventCandidate],
    warnings: list[str],
    response_hash_by_page: dict[str, str],
    *,
    now: datetime,
    timezone: str | None,
    token: str | None,
) -> tuple[FetchResponse | None, FetchResponse | None, bool]:
    """The page walk behind _fetch_recipe_pages. With a token (from the
    recipe's token step) each request carries it, every hop must stay on the
    endpoint's origin, and each response is scrubbed of it before use."""
    recipe = config.request_recipe
    seen_hashes: set[str] = set()
    first_response: FetchResponse | None = None
    response: FetchResponse | None = None
    max_events_reached = False
    page_index = 0
    while True:
        offset = page_index * recipe.pagination.limit
        rendered = render_recipe(
            recipe, now_utc=now, timezone=timezone,
            page_offset=offset, page_number=page_index + 1,
        )
        if token is not None:
            rendered = with_token(rendered, recipe.token_step.query_param, token)
        request = FetchRequest(
            url=rendered.endpoint, method=rendered.method,
            headers=rendered.headers, params=rendered.params, json_body=rendered.json_body,
            same_origin_as=recipe.endpoint if token is not None else None,
        )
        response = await fetch.fetch(request, config.fetch)
        if token is not None:
            response = _scrub_token(response, token)
        if first_response is None:
            first_response = response
        if response.blocked_reason is not None:
            break
        if not content_type_allowed(response.content_type, config.fetch):
            warnings.append(f"unexpected_content_type:{response.content_type}")
            break
        response_hash_by_page[response.final_url] = response.body_hash

        page_candidates = pattern.extract(response, config)
        records_this_page = len(page_candidates)
        new_candidates = [c for c in page_candidates if c.raw_record_hash not in seen_hashes]
        for candidate in new_candidates:
            seen_hashes.add(candidate.raw_record_hash)

        remaining_capacity = config.pagination.max_events - len(all_candidates)
        if len(new_candidates) > remaining_capacity:
            new_candidates = new_candidates[: max(remaining_capacity, 0)]
            max_events_reached = True
        all_candidates.extend(new_candidates)
        if max_events_reached:
            warnings.append("max_events_reached")
            break

        # --- bounded pagination stop conditions ---
        if recipe.pagination.kind == "none":
            break
        if records_this_page == 0:
            break
        if not new_candidates:
            warnings.append("recipe_no_new_records")
            break
        if records_this_page < recipe.pagination.limit:
            break
        total = _total_from_response(response, recipe.pagination.total_path)
        if total is not None and (page_index + 1) * recipe.pagination.limit >= total:
            break
        if page_index + 1 >= recipe.pagination.max_pages:
            warnings.append("recipe_max_pages_reached")
            break
        page_index += 1
    return first_response, response, max_events_reached


async def _execute_pipeline(
    config: SiteConfiguration,
    pattern_name: str,
    fetch: FetchStrategy,
    *,
    fallback_timezone: str | None,
    described_urls: frozenset[str] | None = None,
    venue_urls: frozenset[str] = frozenset(),
    timed_urls: frozenset[str] = frozenset(),
    recently_checked_venue_urls: frozenset[str] = frozenset(),
    lookup_excluded: Callable[[EventCandidate], bool] | None = None,
) -> _PipelineOutcome:
    """`described_urls` turns on the detail-page lookup for events whose
    listing has no description or no venue, skipping URLs already stored with a
    description (`described_urls`) or a venue (`venue_urls`). Left None
    (preview), no extra pages are fetched. `lookup_excluded` is asked about
    each listing (normalized and geography-annotated, as the run will see it)
    before its page is fetched: a listing the run will drop costs no fetch.
    `recently_checked_venue_urls` are pages read recently without a venue,
    not fetched again for one."""
    registration = REGISTRY.get(pattern_name)
    pattern = registration.extractor
    # Patterns that turn a source's UTC instants into local times read
    # config.timezone; without this a source that leaves it blank (it "uses
    # the city timezone") had its times converted to UTC's wall clock, and a
    # bare "EST" ignored daylight saving time.
    effective_timezone = resolve_zone_name(config.timezone, fallback_timezone)
    if effective_timezone and effective_timezone != config.timezone:
        config = config.model_copy(update={"timezone": effective_timezone})

    warnings: list[str] = []
    all_candidates: list[EventCandidate] = []
    response_hash_by_page: dict[str, str] = {}
    pages_without_venue: set[str] = set()

    # A captured request recipe drives the request when present; otherwise the
    # legacy endpoint/fetch config does. Both feed the same normalize/validate
    # tail below, and both are used by preview AND import (this is the single
    # shared execution path — parameter building never forks per run type).
    if config.execution_strategy == "http" and config.request_recipe is not None:
        first_response, response, max_events_reached = await _fetch_recipe_pages(
            config, pattern, fetch, all_candidates, warnings, response_hash_by_page,
            fallback_timezone=fallback_timezone,
        )
    else:
        # Browser execution and ordinary HTTP both fetch a single response here
        # (browser captures the page's own JSON / rendered HTML); only an HTTP
        # request-recipe walks pages via _fetch_recipe_pages above.
        first_response, response, max_events_reached = await _fetch_legacy_pages(
            config, pattern, fetch, all_candidates, warnings, response_hash_by_page,
        )

    # A pattern that keys records by what the whole run returned (LiveWhale's
    # repeating sessions) gets to see every page's records together.
    finalize = getattr(pattern, "finalize_candidates", None)
    if finalize is not None:
        all_candidates = finalize(all_candidates, config)

    pagination_note = _pagination_warning(response)
    if pagination_note:
        warnings.append(pagination_note)

    if response is not None and response.blocked_reason is None:
        wants_detail_fetch = bool(config.detail_page_selector) or any(
            key.startswith("detail_") for key in config.field_selectors
        )
        if (
            config.max_detail_fetches == 0
            and all_candidates
            and has_detail_field_selectors(config)
        ):
            warnings.append(DETAIL_SELECTORS_DISABLED_WARNING)
        if wants_detail_fetch:
            all_candidates = await enrich_with_detail_pages(
                all_candidates, _detail_fetch_strategy(config, fetch), config
            )
        if described_urls is not None:
            skip = None
            if lookup_excluded is not None:
                def skip(raw: EventCandidate) -> bool:
                    normalized = normalize_candidate(
                        raw, config, fallback_timezone=config.timezone or fallback_timezone
                    )
                    return lookup_excluded(
                        annotate_candidate_geography(normalized, config.geographic_filters)
                    )
            all_candidates, lookup_warnings = await fill_from_event_pages(
                all_candidates,
                _detail_fetch_strategy(config, fetch),
                config.fetch,
                listing_html=first_response.text if first_response is not None else None,
                known_described_urls=described_urls,
                known_venue_urls=venue_urls,
                known_timed_urls=timed_urls,
                recently_checked_venue_urls=recently_checked_venue_urls,
                checked_without_venue=pages_without_venue,
                timezone=config.timezone,
                skip=skip,
            )
            warnings.extend(lookup_warnings)

    normalized = [
        normalize_candidate(c, config, fallback_timezone=config.timezone or fallback_timezone)
        for c in all_candidates
    ]
    # Recurrence expansion (Phase 8G): a parent bearing an RRULE/occurrence set
    # becomes one candidate per bounded occurrence. A parent_only config (the
    # default) leaves the list untouched. Shared by preview and persistent runs
    # so quality reflects the events that will actually be stored.
    normalized, recurrence_warnings = expand_candidates(
        normalized, config, reference_date=local_date(config.timezone)
    )
    warnings.extend(recurrence_warnings)
    # Geographic decision (Phase 8G), recorded once here as provenance so both
    # preview quality and persistence read the same decision. A no-op unless a
    # geographic filter is configured.
    normalized = [
        annotate_candidate_geography(c, config.geographic_filters) for c in normalized
    ]
    outcomes = [(c, validate_candidate(c, config)) for c in normalized]

    return _PipelineOutcome(
        outcomes=outcomes,
        warnings=warnings,
        first_response=first_response,
        last_response=response,
        response_hash_by_page=response_hash_by_page,
        pages_without_venue=frozenset(pages_without_venue),
    )


def _empty_result_warning(
    *, blocked: bool, events_found: int, valid_before_filters: int
) -> str | None:
    """Why a run that reached the source produced nothing, so a failed run says
    whether to look at the page or at the records. A page that loads but
    yields no event records is never read as healthy: an empty calendar and a
    changed layout look the same from here, and both need a person to look."""
    if blocked:
        return None
    if events_found == 0:
        return (
            "no_event_records_found: the source responded but no events were read "
            "(an empty calendar, or the page layout changed)"
        )
    if valid_before_filters == 0:
        return (
            f"all_records_rejected: {events_found} records were read but none had "
            "the required fields (the field mapping may be out of date)"
        )
    return None


def _compute_status(*, blocked: bool, events_found: int, events_valid: int) -> str:
    if blocked:
        return "blocked"
    if events_found == 0 or events_valid == 0:
        return "failed"
    if events_valid < events_found:
        return "partial"
    return "success"


def _resolve_configuration(website: Website, *, use_approved: bool) -> SiteConfiguration:
    source = website.approved_pattern if use_approved else (website.configuration or {})
    if not source:
        stage = "approved_pattern" if use_approved else "configuration"
        raise AppError(f"Website has no {stage} to extract from.", status_code=409)
    return SiteConfiguration.model_validate(source)


# --- Preview ---------------------------------------------------------------


@dataclass(frozen=True)
class PreviewOutcome:
    """A preview's ExtractionResult plus the per-candidate detail an approval
    decision needs — scored quality, and the actual sample events (valid and
    rejected) to show the administrator. Candidates are in-flight
    EventCandidates, never ORM rows."""

    result: ExtractionResult
    quality: PreviewQualityResult
    valid_samples: tuple[EventCandidate, ...]
    rejected_samples: tuple[tuple[EventCandidate, tuple[str, ...]], ...]


def _browser_plan_for(config: SiteConfiguration) -> BrowserPlan:
    """A closed render plan for a browser-rendered listing: settle the network,
    then wait for the event container so JS-injected cards are present before the
    HTML is captured. Selector is config-driven — no site-specific values."""
    actions: list = [NetworkIdleAction()]
    if config.event_container_selector:
        actions.append(
            WaitForSelectorAction(selector=config.event_container_selector, timeout_ms=15_000)
        )
    return BrowserPlan(actions=actions)


class _DisabledBrowserFetchStrategy:
    """Stands in when a config asks for browser rendering but the deployment has
    it disabled. Returns a blocked response (never silently falls back to HTTP,
    which would fetch an empty JS shell or an edge-deny page)."""

    async def fetch(self, request: FetchRequest, config: FetchConfig) -> FetchResponse:
        body = b""
        return FetchResponse(
            request_url=request.url, final_url=request.url, status_code=0,
            headers={}, content_type=None, body=body, redirect_history=(),
            body_hash=hashlib.sha256(body).hexdigest(), elapsed_seconds=0.0,
            blocked_reason="browser_rendering_disabled",
        )


def _is_structured_browser(config: SiteConfiguration) -> bool:
    """A browser config is *structured* (capture the page's own JSON response to
    a configured endpoint) rather than *rendered-HTML* when its pattern is a
    structured one and it names the endpoint to capture. Generic — decided from
    the pattern registry classification, never a hostname."""
    if not config.api_endpoint:
        return False
    try:
        return REGISTRY.get(config.pattern_name).classification == "structured"
    except Exception:  # noqa: BLE001 - an unknown pattern is not structured-browser
        return False


# A hard backstop on browser page walks. Completeness is governed by the record
# cap (pagination.max_events); this only bounds a pathological/looping source.
_BROWSER_STRUCTURED_PAGE_CAP = 60


def _browser_pagination_bounds(config: SiteConfiguration) -> dict:
    """Bounds for browser structured pagination. The record cap
    (pagination.max_events) governs completeness; the page cap is a hard
    backstop. `pagination.max_pages` is deliberately NOT used here — it is an
    HTTP query-param concept whose small default (e.g. 5) would truncate a
    browser walk long before the record cap and drop most events."""
    return {
        "max_records": config.pagination.max_events,
        "max_pages": _BROWSER_STRUCTURED_PAGE_CAP,
    }


def _detail_fetch_strategy(
    config: SiteConfiguration, listing_fetch: FetchStrategy
) -> FetchStrategy:
    """Transport for detail-page enrichment fetches. Detail pages are always
    HTML, so a browser-execution source — whose listing transport captures the
    page's JSON, not arbitrary HTML — reads them by rendering the page, while an
    ordinary HTTP source reuses the exact same HTTP transport as its listing
    (identical SSRF/redirect/byte protections)."""
    if config.execution_strategy == "browser" and get_settings().browser_extraction_enabled:
        return BrowserRenderFetchStrategy(plan=_browser_plan_for(config))
    return listing_fetch


def _build_fetch_strategy(config: SiteConfiguration) -> FetchStrategy:
    """Select the transport for this configuration, from the stored
    execution_strategy — never inferred at runtime:

    - "http"  -> the ordinary normalized HTTP client (RequestRecipe or listing).
    - "browser" + structured -> navigate the source page and capture the page's
      own JSON response to the configured endpoint (docs.docs et al.).
    - "browser" + otherwise  -> render the source page and extract its HTML.

    Browser transports are gated by the deployment flag; when disabled they
    block (never a silent HTTP fallback). All feed the identical pipeline."""
    if config.execution_strategy != "browser":
        return HttpFetchStrategy()
    if not get_settings().browser_extraction_enabled:
        return _DisabledBrowserFetchStrategy()
    plan = _browser_plan_for(config)
    if _is_structured_browser(config):
        return BrowserStructuredResponseFetchStrategy(
            source_page_url=config.listing_url or config.api_endpoint or "",
            endpoint_match=config.api_endpoint or "",
            plan=plan,
            recipe=config.request_recipe,
            record_path=(config.json_paths or {}).get("events_root"),
            timezone=config.timezone,
            **_browser_pagination_bounds(config),
        )
    return BrowserRenderFetchStrategy(plan=plan)


async def preview_extraction(
    db: Session, website: Website, *, correlation_id: str | None = None
) -> ExtractionResult:
    outcome = await preview_extraction_detailed(db, website, correlation_id=correlation_id)
    return outcome.result


async def preview_extraction_detailed(
    db: Session,
    website: Website,
    *,
    correlation_id: str | None = None,
    fetch_override: FetchStrategy | None = None,
) -> PreviewOutcome:
    """Builds from the *draft* configuration (an admin previews before
    approving). Never calls app.repositories.event — there is no code path
    here that can persist an Event row.

    `fetch_override` lets a caller supply the transport (e.g. recovery reusing
    the exact browser it just observed with, so its browser preview does not
    spin up a second browser); when omitted the strategy is chosen from the
    configuration exactly as an ordinary preview would."""
    config = _resolve_configuration(website, use_approved=False)
    started_at = datetime.now(UTC)
    fetch = fetch_override if fetch_override is not None else _build_fetch_strategy(config)
    outcome = await _execute_pipeline(
        config, config.pattern_name, fetch, fallback_timezone=_fallback_timezone(website)
    )
    completed_at = datetime.now(UTC)

    valid = [c for c, result in outcome.outcomes if result.is_valid]
    rejected = [(c, result) for c, result in outcome.outcomes if not result.is_valid]
    blocked = outcome.last_response is not None and outcome.last_response.blocked_reason is not None
    status = _compute_status(
        blocked=blocked, events_found=len(outcome.outcomes), events_valid=len(valid)
    )

    warnings = list(outcome.warnings)
    errors = [
        f"candidate[{i}]: {err}" for i, (_, result) in enumerate(rejected) for err in result.errors
    ]
    if blocked and outcome.last_response is not None:
        reason = str(outcome.last_response.blocked_reason)
        warnings.append(reason)
        explanation = describe_block_reason(reason)
        if explanation:
            warnings.append(explanation)

    quality = evaluate_preview_quality(
        outcome.outcomes,
        config,
        warnings=list(outcome.warnings),
        pages_fetched=len(outcome.response_hash_by_page),
        website_id=website.id,
        city_id=website.city_id,
    )

    run = create_extraction_run(
        db,
        website_id=website.id,
        configuration_version=website.configuration_version,
        pattern_name=config.pattern_name,
        run_type="preview",
        status=status,
        quality={
            **quality.as_dict(),
            "detail_venues": detail_page_venue_rows(
                outcome.outcomes, config, hidden_reason=_import_filter_reason(config, website)
            ),
        },
        source_url=config.api_endpoint or config.listing_url or "",
        final_url=outcome.last_response.final_url if outcome.last_response else None,
        events_found=len(outcome.outcomes),
        events_valid=len(valid),
        events_rejected=len(rejected),
        warnings=warnings,
        error_summary="; ".join(errors[:5]) or None,
        response_metadata=_run_response_metadata(website, config, outcome, run_type="preview"),
        started_at=started_at,
        completed_at=completed_at,
        correlation_id=correlation_id,
    )

    if status == "failed":
        notify(
            db,
            notification_type="extraction_preview_failed",
            severity=SEVERITY_ERROR,
            title=f"{website.name}: preview failed",
            message=(
                f"Preview of '{website.name}' at configuration version "
                f"{website.configuration_version} found no valid events. "
                + _failure_detail(
                    blocked_reason=outcome.last_response.blocked_reason
                    if outcome.last_response
                    else None,
                    error_summary=run.error_summary,
                )
            ),
            recipients=_review_recipients(db),
            related_resource_type="website",
            related_resource_id=website.id,
            action_url=_website_action_url(website),
            dedup_fingerprint=build_dedup_fingerprint(
                "extraction_preview_failed", str(website.id), str(website.configuration_version)
            ),
            correlation_id=correlation_id,
        )
    elif rejected:
        notify(
            db,
            notification_type="extraction_preview_completed_with_rejections",
            severity=SEVERITY_WARNING,
            title=f"{website.name}: preview has rejected candidates",
            message=(
                f"Preview of '{website.name}' found {len(valid)} valid and {len(rejected)} "
                "rejected candidates. Review before approving."
            ),
            recipients=_review_recipients(db),
            related_resource_type="website",
            related_resource_id=website.id,
            action_url=_website_action_url(website),
            dedup_fingerprint=build_dedup_fingerprint(
                "extraction_preview_completed_with_rejections",
                str(website.id),
                str(website.configuration_version),
            ),
            correlation_id=correlation_id,
        )
    elif status in ("success", "partial"):
        notify(
            db,
            notification_type="configuration_ready_for_approval",
            severity=SEVERITY_INFO,
            title=f"{website.name}: ready for approval",
            message=(
                f"Preview of '{website.name}' completed successfully with no rejected "
                "candidates and is ready for approval."
            ),
            recipients=_review_recipients(db),
            related_resource_type="website",
            related_resource_id=website.id,
            action_url=_website_action_url(website),
            dedup_fingerprint=build_dedup_fingerprint(
                "configuration_ready_for_approval",
                str(website.id),
                str(website.configuration_version),
            ),
            correlation_id=correlation_id,
        )

    return PreviewOutcome(
        result=ExtractionResult(
            status=status,
            run_id=run.id,
            pattern=config.pattern_name,
            source_url=config.api_endpoint or config.listing_url or "",
            final_url=outcome.last_response.final_url if outcome.last_response else None,
            events_found=len(outcome.outcomes),
            events_valid=len(valid),
            events_rejected=len(rejected),
            events_inserted=0,
            events_updated=0,
            duplicates_skipped=0,
            warnings=tuple(warnings),
            errors=tuple(errors),
            evidence={},
        ),
        quality=quality,
        valid_samples=tuple(valid),
        rejected_samples=tuple((c, result.errors) for c, result in rejected),
    )


# --- Persistent (manual) extraction ----------------------------------------


async def run_extraction(
    db: Session,
    website: Website,
    *,
    triggered_by_user_id: int | None,
    correlation_id: str | None = None,
) -> ExtractionResult:
    """Requires an approved configuration. Reads exclusively from
    `website.approved_pattern` — the frozen snapshot — never the live draft."""
    if not website.approved_pattern:
        raise AppError(
            "Website has no approved configuration. Approve a configuration before running "
            "extraction.",
            status_code=409,
        )

    config = _resolve_configuration(website, use_approved=True)
    started_at = datetime.now(UTC)
    fetch = _build_fetch_strategy(config)
    outcome = await _execute_pipeline(
        config,
        config.pattern_name,
        fetch,
        fallback_timezone=_fallback_timezone(website),
        described_urls=described_event_urls(db, website.id),
        venue_urls=event_urls_with_venue(db, website.id),
        timed_urls=event_urls_with_time(db, website.id),
        recently_checked_venue_urls=recent_no_venue_urls(db, website.id),
        lookup_excluded=_left_out_of_town(config, website),
    )
    completed_at = datetime.now(UTC)

    valid = [c for c, result in outcome.outcomes if result.is_valid]
    rejected = [(c, result) for c, result in outcome.outcomes if not result.is_valid]

    warnings = list(outcome.warnings)
    # Geographic filtering (Phase 8G) is decided in the shared pipeline and
    # recorded as provenance; here we act on it: excluded/missing-reject events
    # are not persisted, and a "needs_review" outcome is kept but flagged.
    geo_excluded = [c for c in valid if geo_should_drop(c)]
    if geo_excluded:
        warnings.append(f"geographic_filter_excluded:{len(geo_excluded)}")
        valid = [c for c in valid if not geo_should_drop(c)]

    blocked = outcome.last_response is not None and outcome.last_response.blocked_reason is not None
    status = _compute_status(
        blocked=blocked, events_found=len(outcome.outcomes), events_valid=len(valid)
    )
    events_valid = len(valid)
    health_note = _empty_result_warning(
        blocked=blocked, events_found=len(outcome.outcomes), valid_before_filters=len(
            [c for c, result in outcome.outcomes if result.is_valid]
        ),
    )
    if health_note:
        warnings.append(health_note)

    # Outside the source's own town (Eventbrite's city pages reach well past
    # it). Only where no admin-set geographic filter already says what the
    # source covers. Copies imported before this check are taken down too.
    out_of_town = []
    if _home_town_filter_applies(config):
        out_of_town = [c for c in valid if candidate_outside_home_town(c, website.city)]
    if out_of_town:
        warnings.append(f"outside_home_town_excluded:{len(out_of_town)}")
        dropped = {id(c) for c in out_of_town}
        valid = [c for c in valid if id(c) not in dropped]
        for candidate in out_of_town:
            existing = find_existing_event_for_candidate(
                db, candidate, website_id=website.id, city_id=website.city_id
            )
            if existing is not None and existing.is_active:
                existing.is_active = False

    # Not something a person can go to (online-only, a conference, a course, a
    # deadline, internal business): left out of the site. Decided after the
    # status above, so a source whose listing is all such entries still reads
    # as healthy rather than as a broken extraction. Any copy imported before
    # this filter existed is taken down as the source re-lists it.
    not_attendable = []
    if get_settings().attendability_filter_enabled:
        not_attendable = [c for c in valid if candidate_not_attendable_reason(c)]
    if not_attendable:
        warnings.append(f"not_attendable_excluded:{len(not_attendable)}")
        valid = [c for c in valid if not candidate_not_attendable_reason(c)]
        for candidate in not_attendable:
            existing = find_existing_event_for_candidate(
                db, candidate, website_id=website.id, city_id=website.city_id
            )
            if existing is not None and existing.is_active:
                existing.is_active = False

    errors = [
        f"candidate[{i}]: {err}" for i, (_, result) in enumerate(rejected) for err in result.errors
    ]
    if blocked and outcome.last_response is not None:
        reason = str(outcome.last_response.blocked_reason)
        warnings.append(reason)
        explanation = describe_block_reason(reason)
        if explanation:
            warnings.append(explanation)

    # Created now (counts filled in below) so every persisted EventProvenance
    # row can carry a real extraction_run_id from the start.
    run = create_extraction_run(
        db,
        website_id=website.id,
        configuration_version=website.active_configuration_version,
        pattern_name=config.pattern_name,
        run_type="manual",
        status=status,
        source_url=config.api_endpoint or config.listing_url or "",
        final_url=outcome.last_response.final_url if outcome.last_response else None,
        events_found=len(outcome.outcomes),
        events_valid=events_valid,
        events_rejected=len(rejected),
        warnings=warnings,
        error_summary="; ".join(errors[:5]) or None,
        response_metadata=_run_response_metadata(website, config, outcome, run_type="import"),
        started_at=started_at,
        completed_at=completed_at,
        initiating_user_id=triggered_by_user_id,
        correlation_id=correlation_id,
    )

    dedup_outcome = dedupe_within_run(valid, website_id=website.id, city_id=website.city_id)

    events_inserted = 0
    events_updated = 0
    events_changed = 0
    events_cancelled = 0
    # The active categorization rules are read once per batch, not per event.
    with active_rules_cached(db):
        claimed: set[int] = set()
        collapsed = 0
        for position, candidate in enumerate(dedup_outcome.kept, start=1):
            existing = find_existing_event_for_candidate(
                db, candidate, website_id=website.id, city_id=website.city_id
            )
            if existing is not None and existing.id in claimed:
                # Two records of this run resolved to one stored event. Keep the
                # first record's update rather than failing the whole import.
                collapsed += 1
                continue
            if existing is not None:
                was_cancelled = bool(existing.is_cancelled)
                previous_change = existing.content_updated_at
                event = update_event(db, existing, candidate, commit=False)
                events_updated += 1
                newly_cancelled = event.is_cancelled and not was_cancelled
                if newly_cancelled:
                    events_cancelled += 1
                if event.content_updated_at != previous_change:
                    events_changed += 1
                    # Saved-event alerts only for a real change: a check that
                    # found the same details has nothing to tell anyone.
                    _fire_alerts(db, event, new=False, cancelled=newly_cancelled)
            else:
                event = create_event_from_candidate(
                    db,
                    candidate,
                    website_id=website.id,
                    city_id=website.city_id,
                    source=website.source_display_name or website.name,
                    commit=False,
                    fallback_url=website.base_url,
                )
                events_inserted += 1
                _fire_alerts(db, event, new=True, cancelled=candidate.is_cancelled)

            # A missing-geography "needs_review" outcome keeps the event but routes
            # it to a human rather than silently trusting it.
            if geo_needs_review(candidate) and event.review_status != "needs_review":
                event.review_status = "needs_review"

            claimed.add(event.id)
            # Written only when the record differs from this event's previous
            # import row: an unchanged daily re-import used to add a row per
            # event per run (about 19,000 a day in Dec 2026, most of the
            # database). Event.scraped_at, set on every update, still records
            # that the source listed the event again.
            record_import_provenance(
                db,
                event_id=event.id,
                extraction_run_id=run.id,
                website_id=website.id,
                source_page=candidate.source_page,
                extraction_pattern=candidate.extraction_pattern,
                pattern_version=REGISTRY.get(config.pattern_name).version,
                raw_record_hash=candidate.raw_record_hash,
                source_response_hash=outcome.response_hash_by_page.get(candidate.source_page, ""),
                field_source_paths=candidate.field_source_paths,
                transformation_history=list(candidate.transformation_history),
            )
            if position % IMPORT_COMMIT_BATCH_SIZE == 0:
                db.commit()
                reload_cached_rules(db)

    run.events_inserted = events_inserted
    run.events_updated = events_updated
    run.events_changed = events_changed
    run.events_cancelled = events_cancelled
    run.duplicates_skipped = dedup_outcome.duplicates_skipped + collapsed
    # An incomplete run (a cap or a block stopped it early) cannot say what
    # the source no longer lists, so it counts nothing as missing. Absence
    # never hides or removes an event in any case.
    if status in ("success", "partial") and not listing_incomplete(warnings):
        run.events_missing = count_upcoming_events_not_seen(
            db, website, seen_event_ids=claimed
        )
    cap = next((w for w in warnings if str(w).startswith(f"{PAGE_CAP_WARNING}:")), None)
    if cap is not None:
        notify(
            db,
            notification_type="extraction_page_cap_reached",
            severity=SEVERITY_WARNING,
            title=f"{website.name}: stopped at the page limit",
            message=(
                f"Run #{run.id} of '{website.name}' read {cap.split(':', 1)[1]} pages, the "
                "configured limit, and the source still had more. Events past that page "
                "were not checked, and none were treated as removed. Raise the page limit "
                "if the listing has grown."
            ),
            recipients=_review_recipients(db),
            related_resource_type="website",
            related_resource_id=website.id,
            action_url=f"/admin/websites/{website.id}/runs/{run.id}",
            dedup_fingerprint=build_dedup_fingerprint(
                "extraction_page_cap_reached", str(website.id), cap
            ),
            correlation_id=correlation_id,
        )
    # Remembered for about a week so the next runs' page budget reaches
    # events not yet looked up (a failed or blocked fetch is not recorded).
    record_no_venue_pages(db, website.id, outcome.pages_without_venue)
    db.commit()

    _update_website_health(
        db,
        website,
        status,
        blocked_reason=outcome.last_response.blocked_reason if outcome.last_response else None,
        error_summary=run.error_summary,
        correlation_id=correlation_id,
    )

    return ExtractionResult(
        status=status,
        run_id=run.id,
        pattern=config.pattern_name,
        source_url=config.api_endpoint or config.listing_url or "",
        final_url=outcome.last_response.final_url if outcome.last_response else None,
        events_found=len(outcome.outcomes),
        events_valid=events_valid,
        events_rejected=len(rejected),
        events_inserted=events_inserted,
        events_updated=events_updated,
        duplicates_skipped=run.duplicates_skipped,
        warnings=tuple(warnings),
        errors=tuple(errors),
        evidence={},
        events_changed=events_changed,
        events_cancelled=events_cancelled,
        events_missing=run.events_missing or 0,
    )


def _fire_alerts(db: Session, event, *, new: bool, cancelled: bool) -> None:
    """Generate registered-user alerts for a persisted event. Best-effort and
    fully isolated: an alert failure must never affect the extraction run."""
    try:
        from app.services import alerts

        if cancelled:
            alerts.on_event_change(db, event, kind="cancelled")
        elif new:
            alerts.on_new_event(db, event)
        else:
            alerts.on_event_change(db, event, kind="updated")
    except Exception as exc:  # noqa: BLE001 - alerts never break extraction
        from app.core.logging import get_logger

        get_logger("extraction.alerts").warning(
            "alert generation failed for event %s: %s", getattr(event, "id", "?"), exc
        )


def _update_website_health(
    db: Session,
    website: Website,
    status: str,
    *,
    blocked_reason: str | None = None,
    error_summary: str | None = None,
    correlation_id: str | None = None,
) -> None:
    now = datetime.now(UTC)
    if status in ("success", "partial"):
        website.last_success_at = now
        website.consecutive_failure_count = 0
    elif status in ("failed", "blocked"):
        website.last_failure_at = now
        website.consecutive_failure_count += 1
        if (
            website.consecutive_failure_count >= CONSECUTIVE_FAILURE_THRESHOLD
            and website.onboarding_status == ACTIVE
        ):
            transition_website(db, website, FAILING)
            notify(
                db,
                notification_type="website_entered_failing_status",
                severity=SEVERITY_ERROR,
                title=f"{website.name}: extraction failing",
                message=(
                    f"'{website.name}' has failed {website.consecutive_failure_count} "
                    "consecutive persistent extraction runs and moved to FAILING. "
                    "Automatic imports are paused; its events stay public and are "
                    "marked as possibly out of date after 24 hours. "
                    + _failure_detail(
                        blocked_reason=blocked_reason, error_summary=error_summary
                    )
                ),
                recipients=_review_recipients(db),
                related_resource_type="website",
                related_resource_id=website.id,
                action_url=_website_action_url(website),
                dedup_fingerprint=build_dedup_fingerprint(
                    "website_entered_failing_status",
                    str(website.id),
                    website.last_success_at.isoformat() if website.last_success_at else "never",
                ),
                correlation_id=correlation_id,
            )
    db.commit()
    db.refresh(website)
