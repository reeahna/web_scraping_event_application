"""A request recipe's token step: fetch a short public token from the same site
before the listing request, put it in one query parameter, never store it.

Generic example domain and fake tokens throughout; nothing here names a real
site or carries a real credential.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pydantic
import pytest

from app.extraction.fetch import describe_block_reason
from app.extraction.request_recipe import parse_token, summarize_recipe
from app.schemas.request_recipe import (
    RecipePagination,
    RecipeTokenStep,
    RecipeValue,
    RequestRecipe,
)

from .extraction_helpers import patched_http_fetch

ENDPOINT = "https://events.example.org/includes/rest_v2/find/"
TOKEN_URL = "https://events.example.org/plugins/core/get_simple_token/"
SOURCE_PAGE = "https://events.example.org/events/"
TOKEN = "a1b2c3d4e5f60718293a4b5c6d7e8f90"


def _recipe(**overrides) -> RequestRecipe:
    kwargs = dict(
        method="GET",
        endpoint=ENDPOINT,
        query_params={
            "json": RecipeValue(
                kind="json_template",
                value={"options": {"limit": {"kind": "page_limit"},
                                   "skip": {"kind": "page_offset"}}},
            ),
        },
        headers={"Referer": RecipeValue(kind="source_page_url")},
        source_page_url=SOURCE_PAGE,
        pagination=RecipePagination(kind="offset", limit=2, total_path="docs.count"),
        token_step=RecipeTokenStep(url=TOKEN_URL, query_param="token"),
    )
    kwargs.update(overrides)
    return RequestRecipe(**kwargs)


def _config(recipe: RequestRecipe):
    from app.schemas.extraction import SiteConfiguration

    return SiteConfiguration(
        pattern_name="simpleview_events",
        api_endpoint=recipe.endpoint,
        timezone="America/Indiana/Indianapolis",
        json_paths={"events_root": "docs.docs"},
        pagination={"strategy": "none", "max_pages": 10, "max_events": 500},
        max_detail_fetches=0,
        request_recipe=recipe,
    )


def _record(i: int) -> dict:
    return {
        "recid": f"sv-{i}", "title": f"Event {i}",
        "startDate": "2026-12-06", "url": f"https://events.example.org/e/{i}/",
    }


def _run(config, handler):
    from app.extraction.fetch import HttpFetchStrategy
    from app.services.extraction_runs import _execute_pipeline

    async def _go():
        fetch = HttpFetchStrategy(transport=httpx.MockTransport(handler))
        return await _execute_pipeline(config, config.pattern_name, fetch, fallback_timezone=None)

    with patched_http_fetch(handler):
        return asyncio.run(_go())


def _listing_handler(records, calls, *, token_response=None):
    """Answers the token URL with `token_response` (default: the token as
    text) and the listing endpoint with pages of `records`, 403 without the
    right token. Every request is appended to `calls`."""

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path.endswith("get_simple_token/"):
            if token_response is not None:
                return token_response
            return httpx.Response(200, text=TOKEN + "\n", headers={"content-type": "text/plain"})
        params = dict(request.url.params)
        if params.get("token") != TOKEN:
            return httpx.Response(403, text="Forbidden")
        options = json.loads(params["json"])["options"]
        page = records[options["skip"]: options["skip"] + options["limit"]]
        body = json.dumps({"docs": {"count": len(records), "docs": page}})
        return httpx.Response(200, text=body, headers={"content-type": "application/json"})

    return handler


# --- schema ------------------------------------------------------------------


def test_token_step_must_be_same_site_as_endpoint():
    with pytest.raises(pydantic.ValidationError, match="same site"):
        _recipe(token_step=RecipeTokenStep(
            url="https://other.example.net/token/", query_param="token"))
    with pytest.raises(pydantic.ValidationError, match="same site"):
        _recipe(token_step=RecipeTokenStep(
            url="http://events.example.org/token/", query_param="token"))


@pytest.mark.parametrize("url", ["http://127.0.0.1/token", "http://localhost/token",
                                 "file:///etc/passwd", "https://u:p@events.example.org/t"])
def test_token_step_url_must_be_public(url):
    with pytest.raises(pydantic.ValidationError):
        RecipeTokenStep(url=url, query_param="token")


@pytest.mark.parametrize("name", ["", "to ken", "a" * 70, "token&x=1", "${TOKEN}"])
def test_token_step_param_name_is_plain(name):
    with pytest.raises(pydantic.ValidationError):
        RecipeTokenStep(url=TOKEN_URL, query_param=name)


def test_token_step_rejects_extra_fields():
    with pytest.raises(pydantic.ValidationError):
        RecipeTokenStep(url=TOKEN_URL, query_param="token", value="stored-token-123")


def test_recipe_without_token_step_is_unchanged():
    recipe = RequestRecipe(endpoint=ENDPOINT)
    assert recipe.token_step is None
    assert summarize_recipe(recipe)["token_step"] is None


# --- parsing -----------------------------------------------------------------


@pytest.mark.parametrize("body", [TOKEN.encode(), f"  {TOKEN}\r\n".encode(),
                                  json.dumps(TOKEN).encode()])
def test_parse_token_accepts_short_token(body):
    assert parse_token(body) == TOKEN


@pytest.mark.parametrize("body", [
    b"", b"short", b"<html><body>Access denied</body></html>",
    json.dumps({"token": TOKEN}).encode(), b"x" * 300, b"a" * 600,
    b"abc def ghi jkl", b"\xff\xfe" + TOKEN.encode(), b'"unterminated',
])
def test_parse_token_refuses_anything_else(body):
    assert parse_token(body) is None


# --- execution ---------------------------------------------------------------


def test_token_is_fetched_once_and_sent_on_every_page():
    records = [_record(i) for i in range(5)]
    calls: list[httpx.Request] = []
    outcome = _run(_config(_recipe()), _listing_handler(records, calls))

    token_calls = [c for c in calls if c.url.path.endswith("get_simple_token/")]
    listing_calls = [c for c in calls if c not in token_calls]
    assert len(token_calls) == 1
    assert calls[0] is token_calls[0]  # before any listing request
    assert token_calls[0].method == "GET"
    assert token_calls[0].headers.get("referer") == SOURCE_PAGE
    assert len(listing_calls) == 3  # skip 0, 2, 4
    assert all(dict(c.url.params)["token"] == TOKEN for c in listing_calls)
    assert len(outcome.outcomes) == 5
    assert outcome.last_response.status_code == 200


def test_fetched_token_replaces_stale_stored_value_and_is_not_stored():
    recipe = _recipe()
    recipe.query_params["token"] = RecipeValue(kind="literal", value="stale-token-0000")
    config = _config(recipe)
    calls: list[httpx.Request] = []
    outcome = _run(config, _listing_handler([_record(0)], calls))

    assert len(outcome.outcomes) == 1
    assert config.request_recipe.query_params["token"].value == "stale-token-0000"
    assert TOKEN not in config.model_dump_json()


@pytest.mark.parametrize(("response", "reason"), [
    (httpx.Response(403, text="Forbidden"), "token_step:http_403"),
    (httpx.Response(404, text="nope"), "token_step:http_404"),
    (httpx.Response(200, text="<html><body>Hello</body></html>",
                    headers={"content-type": "text/html"}), "token_step:not_a_token"),
    (httpx.Response(200, text=json.dumps({"token": TOKEN}),
                    headers={"content-type": "application/json"}), "token_step:not_a_token"),
    (httpx.Response(200, text="z" * 4000), "token_step:response_too_large"),
    (httpx.Response(302, headers={"location": "https://other.example.net/t"}),
     "token_step:redirected_off_site"),
])
def test_failed_token_step_stops_the_run_before_the_listing(response, reason):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "other.example.net":
            calls.append(request)
            return httpx.Response(200, text=TOKEN)
        return _listing_handler([_record(0)], calls, token_response=response)(request)

    outcome = _run(_config(_recipe()), handler)

    assert outcome.last_response.blocked_reason == reason
    assert len(outcome.outcomes) == 0
    assert not [c for c in calls if c.url.path.endswith("/find/")]
    assert "token step failed" in describe_block_reason(reason)


def test_summary_shows_token_step_but_no_token():
    summary = summarize_recipe(_recipe())
    assert summary["token_step"] == {"url": TOKEN_URL, "query_param": "token"}
    assert summary["public_token_present"] is False
    assert TOKEN not in json.dumps(summary)
