"""Requests a visitor (or a bot) can make by hand: absurd ids and page numbers,
search text full of wildcard characters. None of them may cause a 500."""

from datetime import timedelta

import pytest

from app.database import engine
from app.repositories.city import search_public_cities
from app.repositories.public_events import current_public_date

HTML = {"Accept": "text/html"}
HUGE = "99999999999999999999"


@pytest.fixture
def town_event(make_city, make_website, make_event):
    town = make_city(name="Bloomington", slug="bloomington")
    site = make_website(town, is_active=True, approved_pattern={"pattern_name": "static_html"})
    event = make_event(town, website=site, title="Jazz Night",
                       start_date=current_public_date() + timedelta(days=3))
    return town, event


@pytest.mark.parametrize(
    "path",
    [
        f"/events/{HUGE}",
        f"/city/bloomington?page={HUGE}",
        f"/city/bloomington?category_id={HUGE}",
        f"/city/bloomington?exclude_source={HUGE}",
        f"/events/map?city_id={HUGE}",
    ],
)
def test_huge_numbers_never_cause_a_server_error(client, town_event, path):
    assert client.get(path, headers=HTML).status_code < 500


def test_an_out_of_range_event_id_is_not_found(client, town_event):
    resp = client.get(f"/events/{HUGE}", headers=HTML)
    assert resp.status_code == 404
    assert "Page not found" in resp.text


def test_a_non_numeric_event_id_gets_the_not_found_page_not_json(client, town_event):
    resp = client.get("/events/abc", headers=HTML)
    assert resp.status_code == 404
    assert resp.headers["content-type"].startswith("text/html")
    # API callers still get the field-level detail.
    api = client.get("/events/abc", headers={"Accept": "application/json"})
    assert api.status_code == 422
    assert api.json()["detail"]


@pytest.mark.parametrize("accept", [None, "*/*"])
def test_a_client_without_a_preference_gets_the_not_found_page(client, town_event, accept):
    """curl and many link-preview bots send no Accept header, or */*."""
    headers = {"Accept": accept} if accept else {"Accept": ""}
    resp = client.get("/events/abc", headers=headers)
    assert resp.status_code == 404
    assert resp.headers["content-type"].startswith("text/html")
    assert "Page not found" in resp.text


def test_a_json_route_stays_json_for_a_bad_value(client, town_event):
    resp = client.get("/events/map?city_id=abc", headers={"Accept": "*/*"})
    assert resp.status_code < 500
    assert resp.headers["content-type"].startswith("application/json")


@pytest.mark.parametrize("term", ["%", "_", "%%", "\\"])
def test_wildcard_characters_in_search_are_taken_literally(client, town_event, term):
    html = client.get("/city/bloomington", params={"q": term}).text
    assert "Jazz Night" not in html


def test_search_still_finds_a_plain_term(client, town_event):
    html = client.get("/city/bloomington", params={"q": "jazz"}).text
    assert "Jazz Night" in html


def test_town_search_treats_percent_literally(db_session, town_event):
    assert search_public_cities(db_session, query="%") == []
    assert [c.name for c in search_public_cities(db_session, query="bloom")] == ["Bloomington"]


@pytest.mark.parametrize(
    "path",
    [f"/admin/cities/{HUGE}", f"/admin/websites/{HUGE}", f"/admin/cities?page={HUGE}"],
)
def test_huge_numbers_in_admin_urls_never_cause_a_server_error(
    client, make_super_admin, login, path
):
    make_super_admin("root@example.com")
    login("root@example.com")
    assert client.get(path, headers=HTML).status_code < 500


# --- A town name without its state ----------------------------------------------


@pytest.fixture
def towns(make_city):
    return {
        "bloomington-in": make_city(name="Bloomington", slug="bloomington-in",
                                    state_or_region="IN"),
        "ithaca-ny": make_city(name="Ithaca", slug="ithaca-ny", state_or_region="NY"),
    }


@pytest.mark.parametrize(
    "path,target",
    [
        ("/city/bloomington", "/city/bloomington-in"),
        ("/city/Bloomington", "/city/bloomington-in"),
        ("/city/bloomington/today", "/city/bloomington-in/today"),
        ("/city/bloomington/this-weekend?q=jazz", "/city/bloomington-in/this-weekend?q=jazz"),
    ],
)
def test_a_town_name_without_its_state_finds_the_town(client, towns, path, target):
    resp = client.get(path, follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == target


def test_two_towns_of_one_name_are_never_guessed_between(client, towns, make_city):
    # Town names are unique, so the second one is named apart; its slug still
    # starts the same way.
    make_city(name="Bloomington-Normal", slug="bloomington-il", state_or_region="IL")
    assert client.get("/city/bloomington", headers=HTML).status_code == 404


def test_a_hidden_town_is_not_found_by_its_short_name(client, make_city):
    make_city(name="Ames", slug="ames-ia", is_active=False)
    assert client.get("/city/ames", headers=HTML, follow_redirects=False).status_code == 404


@pytest.mark.parametrize("path", ["/city/bloom", "/city/b%25", "/city/_", "/city/-"])
def test_a_partial_or_wildcard_name_matches_nothing(client, towns, path):
    assert client.get(path, headers=HTML, follow_redirects=False).status_code == 404


# --- Text longer than a column allows ------------------------------------------


def _assert_too_long_or_saved(resp):
    if engine.dialect.name == "postgresql":
        assert resp.status_code == 400
        assert "too long" in resp.text
    else:
        assert resp.status_code < 500


@pytest.fixture
def admin_client(client, make_super_admin, login):
    make_super_admin(email="root@example.com")
    login("root@example.com")
    client.get("/admin")
    return client


@pytest.mark.parametrize(
    "path,field,extra",
    [
        ("/admin/roles", "name", {"description": ""}),
        ("/admin/event-categories", "name", {"description": "", "display_order": "0"}),
    ],
)
def test_over_long_admin_text_is_a_bad_request_not_a_crash(
    admin_client, path, field, extra
):
    """PostgreSQL refuses text longer than its column; SQLite stores it. Either
    way the admin sees a page, never a server error."""
    data = {field: "x" * 3000, **extra, "csrf_token": admin_client.cookies.get("csrf_token")}
    resp = admin_client.post(path, data=data, headers=HTML, follow_redirects=False)
    _assert_too_long_or_saved(resp)


def test_over_long_location_correction_is_a_bad_request_not_a_crash(
    admin_client, town_event
):
    _, event = town_event
    data = {"venue": "v" * 3000, "address": "a" * 3000, "latitude": "", "longitude": "",
            "csrf_token": admin_client.cookies.get("csrf_token")}
    resp = admin_client.post(f"/admin/events/{event.id}/location-correction", data=data,
                             headers=HTML, follow_redirects=False)
    _assert_too_long_or_saved(resp)
