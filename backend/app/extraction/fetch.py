"""Async HTTP fetch strategy with connect-time SSRF protection.

No Playwright, no browser network interception. httpx only. Every request —
including every redirect hop — goes through `validate_request_url()` +
`resolve_and_validate_host()` before a socket is opened. Redirects are always
followed manually (`follow_redirects=False`), never by httpx itself, so
there is no code path that can skip per-hop validation.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import zlib
from typing import Protocol
from urllib.parse import urljoin

import httpx

from app.core.url_safety import same_origin
from app.extraction.challenge import find_marker
from app.extraction.network_safety import (
    BlockedHostError,
    hostname_and_port,
    resolve_and_validate_host,
    validate_request_url,
)
from app.extraction.types import FetchRequest, FetchResponse
from app.schemas.extraction import FetchConfig

# Deterministic, fixed — never overridable via site configuration (headers
# merge *under* this value; see _merge_headers).
USER_AGENT = "CityEventsBot/1.0 (+https://example.invalid/bot-info)"

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
# 429 (Too Many Requests) is a rate limit, not a hard denial like 403 — a short
# backoff often clears it, so it retries here before being reported as blocked.
_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})

# Short, frozen — deliberately not a growing heuristic pile.
_BLOCK_MARKERS: tuple[str, ...] = ("cloudflare", "access denied", "are you a robot", "captcha")

# Signatures of an edge/CDN/WAF "denied" response (Akamai, Cloudflare, generic
# reverse proxies). Generic infrastructure strings — no site-specific values.
# When a 401/403/429 carries one of these, the request was rejected at the edge
# (bot-management / TLS or sensor-cookie fingerprinting) before ever reaching
# the origin app; a plain HTTP client cannot pass it, so it is reported
# distinctly from an ordinary status block.
_EDGE_DENY_BODY_MARKERS: tuple[str, ...] = (
    "edgesuite.net",  # Akamai deny page reference URL
    "you don't have permission to access",  # Akamai/Apache-style deny
    "attention required",  # Cloudflare
    "request unsuccessful",  # Incapsula/Imperva
    "the requested url was rejected",  # F5/BIG-IP ASM
)
# Response-header name fragments naming an edge/CDN vendor.
_EDGE_HEADER_FRAGMENTS: tuple[str, ...] = ("akamai", "-edge", "cf-ray", "x-iinfo", "x-cdn")


class FetchStrategy(Protocol):
    async def fetch(self, request: FetchRequest, config: FetchConfig) -> FetchResponse: ...


def _merge_headers(configured: dict[str, str]) -> dict[str, str]:
    merged = {k: v for k, v in configured.items() if k.lower() != "user-agent"}
    merged["User-Agent"] = USER_AGENT
    return merged


def _resolve_secret_headers(config: FetchConfig) -> dict[str, str]:
    """Resolves `secret_header_refs` (header -> env reference) into real
    header values at request time. A reference whose variable is unset is
    skipped rather than sent empty. The resolved values are used only here and
    are never returned, logged, or stored."""
    from app.services.secrets import resolve_secret_ref

    resolved: dict[str, str] = {}
    for header_name, ref in (config.secret_header_refs or {}).items():
        value = resolve_secret_ref(ref)
        if value:
            resolved[header_name] = value
    return resolved


def _is_edge_denied(body_sample: bytes, headers: dict[str, str]) -> bool:
    """True when a response looks like an edge/CDN/WAF denial (bot management),
    identified generically by vendor deny-page text or vendor response headers.
    No site-specific values."""
    lowered = body_sample.lower()
    if any(marker.encode("utf-8") in lowered for marker in _EDGE_DENY_BODY_MARKERS):
        return True
    header_blob = " ".join(f"{k} {v}" for k, v in headers.items()).lower()
    return any(fragment in header_blob for fragment in _EDGE_HEADER_FRAGMENTS)


def _header(headers: dict[str, str], name: str) -> str:
    """A response header's value regardless of the key's case, or ""."""
    for key, value in headers.items():
        if key.lower() == name:
            return value or ""
    return ""


def _blocked_marker(status_code: int, body_sample: bytes, headers: dict[str, str]) -> str | None:
    if status_code in (403, 429):
        # An edge/WAF denial is reported distinctly: a normalized HTTP client
        # cannot pass it (it needs a browser TLS fingerprint / sensor cookies),
        # so the caller can explain that instead of implying a transient block.
        if _is_edge_denied(body_sample, headers):
            return f"edge_protection:http_{status_code}"
        return f"http_{status_code}"
    # A bot check or access-denied notice is an HTML page. A successful JSON
    # response is the site's own data, and its event text can mention these
    # words (a talk about Cloudflare, a "captcha" club), so it is not scanned.
    if 200 <= status_code < 300 and "json" in _header(headers, "content-type").lower():
        return None
    marker = find_marker(body_sample.decode("utf-8", errors="replace"), _BLOCK_MARKERS)
    return f"challenge_marker:{marker}" if marker else None


def describe_block_reason(reason: str | None) -> str | None:
    """A one-line operator explanation for a machine block reason, or None when
    the reason is self-explanatory. Kept generic — no site-specific text."""
    if not reason:
        return None
    if reason.startswith("edge_protection:"):
        return (
            "The endpoint is protected by edge/bot management (CDN WAF) and rejected the "
            "request before it reached the site. This response is only obtainable inside a "
            "real browser session, so it cannot be imported via scheduled HTTP requests."
        )
    if reason.startswith("token_step:"):
        return (
            "The site's token step failed, so the event listing was not requested. The "
            "token URL must answer on the same site with one short token "
            f"({reason.removeprefix('token_step:')})."
        )
    if reason == "browser_rendering_disabled":
        return (
            "This configuration requires browser rendering, but restricted browser "
            "extraction is disabled for this deployment. Enable it to import this source."
        )
    return None


def content_type_allowed(content_type: str | None, config: FetchConfig) -> bool:
    """Used by callers (app.services.extraction_runs) to decide whether a
    successful-status response should still be treated as `failed` because
    its Content-Type isn't one this site's configuration expects."""
    if content_type is None:
        return True
    base_type = content_type.split(";", 1)[0].strip().lower()
    return any(base_type == allowed.lower() for allowed in config.allowed_content_types)


def _blocked_response(
    request_url: str, final_url: str, reason: str, elapsed: float
) -> FetchResponse:
    return FetchResponse(
        request_url=request_url,
        final_url=final_url,
        status_code=0,
        headers={},
        content_type=None,
        body=b"",
        redirect_history=(),
        body_hash=hashlib.sha256(b"").hexdigest(),
        elapsed_seconds=elapsed,
        blocked_reason=reason,
    )


_GZIP_MAGIC = b"\x1f\x8b"
# Content types that are text: a body of one of these that starts with the
# gzip magic bytes was compressed once more than its headers say.
_TEXT_TYPE_FRAGMENTS = ("json", "text", "xml", "calendar", "javascript", "html")
# Real double-compressed bodies hold one member, occasionally a few. Each
# member's remainder is a copy of the rest of the body, so many tiny members
# would cost time quadratic in the body size: past this count the body is
# left unchanged.
_MAX_GZIP_MEMBERS = 16


def _undo_extra_gzip(
    body: bytes, content_type: str | None, max_bytes: int
) -> tuple[bytes, bool]:
    """A text body that is still gzip data after the declared content-encoding
    was removed, decompressed once more.

    Some servers and CDN caches compress a response twice while declaring
    one `Content-Encoding: gzip`, so httpx undoes one layer and hands back
    binary gzip (Clemson's LiveWhale feed, Dec 2026: a 55 KB body that was
    "not valid JSON" where the feed is 350 KB of JSON). Decompression is
    capped at `max_bytes`, like the original read, so a small body can never
    expand without limit; past the cap the body is reported truncated.

    Every gzip member is read (a gzip file may be several members back to
    back), all under the one `max_bytes` budget, up to _MAX_GZIP_MEMBERS. A
    body that is not valid gzip, ends mid-member, has more members than that,
    or has anything other than another gzip member after a member is returned
    unchanged: reading only the first member would silently drop the rest of
    the feed and call the result complete."""
    if not body.startswith(_GZIP_MAGIC):
        return body, False
    kind = (content_type or "").lower()
    if kind and not any(fragment in kind for fragment in _TEXT_TYPE_FRAGMENTS):
        return body, False
    parts: list[bytes] = []
    total = 0
    remaining = body
    members = 0
    while remaining:
        members += 1
        if members > _MAX_GZIP_MEMBERS or not remaining.startswith(_GZIP_MAGIC):
            # Too many members, or trailing data that is not another member.
            return body, False
        decompressor = zlib.decompressobj(wbits=31)
        try:
            inflated = decompressor.decompress(remaining, max_bytes - total + 1)
        except zlib.error:
            return body, False
        total += len(inflated)
        parts.append(inflated)
        if total > max_bytes:
            return b"".join(parts)[:max_bytes], True
        if not decompressor.eof:
            # Incomplete gzip data: keep what the server sent.
            return body, False
        remaining = decompressor.unused_data
    return b"".join(parts), False


class HttpFetchStrategy:
    """The one real FetchStrategy implementation.

    `transport` is a testability hook only — production code always uses the
    default (`None`), which makes httpx open real connections. Tests pass an
    `httpx.MockTransport` so fetch/redirect/retry/blocked-response behavior
    can be exercised deterministically with zero live network calls, while
    connect-time SSRF validation (which runs *before* the transport is ever
    invoked) stays fully exercised.
    """

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    async def fetch(self, request: FetchRequest, config: FetchConfig) -> FetchResponse:
        start = time.monotonic()
        redirect_history: list[str] = []
        current_url = request.url
        headers = _merge_headers(request.headers)
        headers.update(_resolve_secret_headers(config))
        timeout = httpx.Timeout(
            connect=config.connect_timeout_seconds,
            read=config.read_timeout_seconds,
            write=config.read_timeout_seconds,
            pool=config.connect_timeout_seconds,
        )

        for hop in range(config.max_redirects + 1):
            try:
                safe_url = validate_request_url(current_url)
                hostname, port = hostname_and_port(safe_url)
                await resolve_and_validate_host(hostname, port)
            except BlockedHostError as exc:
                return _blocked_response(
                    request.url, current_url, f"ssrf_blocked:{exc}", time.monotonic() - start
                )
            if request.same_origin_as and not same_origin(safe_url, request.same_origin_as):
                return _blocked_response(
                    request.url, request.url, "cross_origin_redirect", time.monotonic() - start
                )

            outcome = await self._attempt_with_retries(
                safe_url,
                method=request.method,
                headers=headers,
                params=request.params if hop == 0 else {},
                json_body=request.json_body if hop == 0 else None,
                config=config,
                timeout=timeout,
            )

            if isinstance(outcome, str):
                # A transient/terminal fetch failure, already reason-coded.
                return _blocked_response(request.url, safe_url, outcome, time.monotonic() - start)

            status_code, response_headers, body, truncated = outcome

            if status_code in _REDIRECT_STATUSES and "location" in response_headers:
                redirect_history.append(safe_url)
                current_url = urljoin(safe_url, response_headers["location"])
                continue

            content_type = response_headers.get("content-type")
            if not truncated:
                body, truncated = _undo_extra_gzip(
                    body, content_type, config.max_response_bytes
                )
            blocked_reason = _blocked_marker(status_code, body[:8000], response_headers)
            # Content-type mismatch is surfaced via `content_type` for the
            # caller to reject as `failed` — it is not itself a `blocked`
            # signal, so it never overrides an already-detected block marker.
            return FetchResponse(
                request_url=request.url,
                final_url=safe_url,
                status_code=status_code,
                headers=response_headers,
                content_type=content_type,
                body=body,
                redirect_history=tuple(redirect_history),
                body_hash=hashlib.sha256(body).hexdigest(),
                elapsed_seconds=time.monotonic() - start,
                blocked_reason=blocked_reason,
                truncated=truncated,
            )

        return _blocked_response(
            request.url, current_url, "too_many_redirects", time.monotonic() - start
        )

    async def _attempt_with_retries(
        self,
        url: str,
        *,
        method: str,
        headers: dict[str, str],
        params: dict[str, str],
        json_body: dict | None,
        config: FetchConfig,
        timeout: httpx.Timeout,
    ) -> tuple[int, dict[str, str], bytes, bool] | str:
        """Returns (status_code, headers, body, truncated) on any response
        received, or a short reason-code string on a terminal fetch failure
        (never raises — fetch failures must not crash the application)."""
        last_reason = "failed:unknown"
        for attempt in range(config.max_retries + 1):
            try:
                async with (
                    httpx.AsyncClient(
                        timeout=timeout, follow_redirects=False, transport=self._transport
                    ) as client,
                    client.stream(
                        method,
                        url,
                        headers=headers,
                        params=params or None,
                        json=json_body,
                    ) as response,
                ):
                    body, truncated = await self._read_capped(response, config.max_response_bytes)
                    status_code = response.status_code
                    response_headers = dict(response.headers)
            except httpx.TimeoutException:
                last_reason = "failed:timeout"
            except httpx.HTTPError as exc:
                last_reason = f"failed:connection_error:{type(exc).__name__}"
            else:
                if status_code in _RETRYABLE_STATUSES and attempt < config.max_retries:
                    last_reason = f"failed:retryable_status_{status_code}"
                    await asyncio.sleep(config.retry_backoff_seconds * (attempt + 1))
                    continue
                return status_code, response_headers, body, truncated

            if attempt < config.max_retries:
                await asyncio.sleep(config.retry_backoff_seconds * (attempt + 1))
        return last_reason

    @staticmethod
    async def _read_capped(response: httpx.Response, max_bytes: int) -> tuple[bytes, bool]:
        chunks: list[bytes] = []
        total = 0
        truncated = False
        async for chunk in response.aiter_bytes():
            total += len(chunk)
            if total > max_bytes:
                truncated = True
                break
            chunks.append(chunk)
        return b"".join(chunks), truncated


# Chromium network errors (`net::ERR_<code>`), by code prefix, grouped by what
# they mean for an admin.
_NET_ERROR_PROSE: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        ("HTTP2_PROTOCOL_ERROR", "CONNECTION_RESET", "CONNECTION_CLOSED", "EMPTY_RESPONSE"),
        "The site dropped the browser's connection. Some sites turn away automated "
        "browsers this way.",
    ),
    (("NAME_NOT_RESOLVED", "NAME_RESOLUTION_FAILED"), "The site's address could not be found."),
    (("CERT_", "SSL_"), "The site's security certificate was rejected."),
    (("TIMED_OUT", "CONNECTION_TIMED_OUT"), "The site did not respond in time."),
    (
        ("CONNECTION_REFUSED", "CONNECTION_FAILED", "ADDRESS_UNREACHABLE"),
        "The site refused the connection.",
    ),
    (("TOO_MANY_REDIRECTS",), "The page redirects in a loop."),
    (
        ("BLOCKED_BY_CLIENT", "ACCESS_DENIED", "ABORTED", "FAILED"),
        "Bulletin's browser stopped the request, usually because the page or a redirect "
        "pointed at an address Bulletin does not fetch.",
    ),
)


def _explain_browser_error(detail: str) -> str:
    if detail.startswith("net::ERR_"):
        code = detail.removeprefix("net::ERR_")
        for needles, prose in _NET_ERROR_PROSE:
            if any(code.startswith(needle) for needle in needles):
                return f"{prose} ({detail})"
        return f"The browser could not load the page ({detail})."
    return (
        f"The restricted browser failed to load the page ({detail}). This is a problem "
        "running the browser on Bulletin's server, not a block by the site."
    )


def explain_block_reason(reason: str | None) -> str | None:
    """A plain-language sentence for any machine block reason, for the admin
    UI. Falls back to the raw code rather than showing nothing."""
    if not reason:
        return None
    described = describe_block_reason(reason)
    if described:
        return described
    kind, _, detail = reason.partition(":")
    if kind.startswith("http_"):
        code = kind.removeprefix("http_")
        if code == "429":
            return "The site rate-limited the request (HTTP 429). Try again later."
        return f"The site refused the request (HTTP {code})."
    if kind == "challenge_marker":
        return (
            f"The page showed a bot check or access-denied notice (\"{detail}\"). "
            "Bulletin never tries to solve or bypass these."
        )
    if kind == "login_wall":
        return f"The page asks visitors to sign in (\"{detail}\"), so it cannot be imported."
    if kind == "browser_error":
        return _explain_browser_error(detail)
    if kind == "ssrf_blocked":
        return (
            f"{detail or 'The address'} resolves to a private or disallowed network address, "
            "so Bulletin will not fetch it."
        )
    return f"Blocked: {reason}."
