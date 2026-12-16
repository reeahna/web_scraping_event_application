"""Anonymous town suggestions, bug report fields, the shared spam guard and the
public response a sender sees."""

import pytest

from app.config import get_settings
from app.core.permissions import ADMINISTRATOR, EDITOR, REGISTERED_USER
from app.models.audit_log import AuditLog
from app.models.city import City
from app.models.notification import Notification
from app.models.suggestion import AnonymousAddressDay, Suggestion
from app.models.website import Website
from app.services import suggestions as svc
from app.services.client_ip import client_ip_from_chain


def _town(client, headers=None, **fields):
    client.get("/suggest")
    data = {
        "csrf_token": client.cookies.get("csrf_token"),
        "kind": "town",
        "title": "Ames",
        "region": "IA",
        "university": "Iowa State University",
        **fields,
    }
    return client.post("/suggest", data=data, follow_redirects=False, headers=headers or {})


def _bug(client, headers=None, **fields):
    client.get("/feedback")
    data = {
        "csrf_token": client.cookies.get("csrf_token"),
        "kind": "bug",
        "title": "Map is blank",
        "details": "The map never loads.",
        **fields,
    }
    return client.post("/feedback", data=data, follow_redirects=False, headers=headers or {})


@pytest.fixture
def trusted_hops(monkeypatch):
    def _set(hops: int):
        monkeypatch.setattr(get_settings(), "trusted_proxy_hops", hops)

    return _set


# Anonymous town suggestions -------------------------------------------------


def test_anonymous_town_suggestion_is_saved_and_notified(client, make_user, db_session):
    make_user(email="boss-town@example.com", role_name=ADMINISTRATOR)
    response = _town(
        client,
        source_url="events.cityofames.org/calendar",
        contact_email=" Visitor@Example.com ",
        details="Lots of campus events.",
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/suggest?kind=town"
    row = db_session.query(Suggestion).one()
    assert (row.kind, row.user_id, row.title, row.contact_email) == (
        "town", None, "Ames", "visitor@example.com"
    )
    assert row.source_url == "https://events.cityofames.org/calendar"
    note = db_session.query(Notification).filter_by(notification_type="suggestion_submitted")
    assert "Ames" in note.one().title
    # Nothing is created from a suggestion: no town, no source.
    assert db_session.query(City).count() == 0
    assert db_session.query(Website).count() == 0


def test_anonymous_town_page_explains_email(client):
    html = client.get("/suggest").text
    assert "Without an email we can't follow up with you individually." in html
    assert 'name="source_url"' in html


def test_town_website_must_be_a_safe_public_address(client, db_session):
    for bad in ("http://localhost/events", "http://10.0.0.5/cal", "ftp://example.com/x"):
        response = _town(client, source_url=bad)
        assert response.status_code == 422, bad
        assert "website&#39;s address" in response.text or "website's address" in response.text
    assert db_session.query(Suggestion).count() == 0


def test_town_website_is_never_fetched(client, db_session, monkeypatch):
    import app.extraction.fetch as fetch

    def _boom(*args, **kwargs):
        raise AssertionError("a suggested website must never be fetched")

    for name in dir(fetch):
        if name.startswith("fetch") and callable(getattr(fetch, name)):
            monkeypatch.setattr(fetch, name, _boom)
    assert _town(client, source_url="https://example.com/events").status_code == 303


def test_town_honeypot_is_thanked_but_dropped(client, make_user, db_session):
    make_user(email="boss-hp2@example.com", role_name=ADMINISTRATOR)
    response = _town(client, website="http://spam.example")
    assert response.status_code == 303
    assert db_session.query(Suggestion).count() == 0
    assert db_session.query(Notification).count() == 0


def test_anonymous_suggest_is_always_a_town(client, db_session):
    response = _town(client, kind="feature", title="Ames", details="x")
    assert response.status_code == 303
    assert db_session.query(Suggestion).one().kind == "town"


def test_signed_in_town_suggestion_keeps_no_email(client, make_user, login, db_session):
    make_user(email="town-in@example.com", role_name=REGISTERED_USER)
    login("town-in@example.com")
    assert 'name="contact_email"' not in client.get("/suggest").text
    _town(client, contact_email="other@example.com")
    assert db_session.query(Suggestion).one().contact_email is None


# The shared spam guard -------------------------------------------------------


def test_towns_and_feedback_share_the_anonymous_ceiling(client, db_session, monkeypatch):
    monkeypatch.setattr(svc, "ANONYMOUS_DAILY_LIMIT", 2)
    assert _town(client).status_code == 303
    assert _bug(client).status_code == 303
    third = _town(client, title="Boone")
    assert third.status_code == 429
    assert "try again tomorrow" in third.text
    assert db_session.query(Suggestion).count() == 2


def test_per_address_limit_uses_the_trusted_address(client, db_session, monkeypatch, trusted_hops):
    trusted_hops(1)
    monkeypatch.setattr(svc, "ANONYMOUS_PER_ADDRESS_DAILY_LIMIT", 2)
    first = {"x-forwarded-for": "203.0.113.7"}
    # A forged entry on the left is ignored: the proxy's appended one counts.
    forged = {"x-forwarded-for": "198.51.100.1, 203.0.113.7"}
    assert _town(client, headers=first).status_code == 303
    assert _bug(client, headers=forged).status_code == 303
    assert _town(client, headers=first, title="Boone").status_code == 429
    # Another visitor is not held back by the first one's limit.
    assert _town(client, headers={"x-forwarded-for": "203.0.113.8"}).status_code == 303
    assert db_session.query(Suggestion).count() == 3
    # Only hashes are stored, never the address.
    keys = [row.address_hash for row in db_session.query(AnonymousAddressDay).all()]
    assert len(keys) == 2
    assert all("203.0.113" not in key and len(key) == 64 for key in keys)


def test_refused_address_gives_back_the_site_slot(client, db_session, monkeypatch, trusted_hops):
    from app.models.suggestion import AnonymousFeedbackDay

    trusted_hops(1)
    monkeypatch.setattr(svc, "ANONYMOUS_PER_ADDRESS_DAILY_LIMIT", 1)
    headers = {"x-forwarded-for": "203.0.113.9"}
    assert _town(client, headers=headers).status_code == 303
    assert _town(client, headers=headers).status_code == 429
    db_session.expire_all()
    assert db_session.query(AnonymousFeedbackDay).one().count == 1


def test_per_address_limit_is_off_until_the_proxy_is_trusted(
    client, db_session, monkeypatch, trusted_hops
):
    trusted_hops(0)
    monkeypatch.setattr(svc, "ANONYMOUS_PER_ADDRESS_DAILY_LIMIT", 1)
    headers = {"x-forwarded-for": "203.0.113.7"}
    assert _town(client, headers=headers).status_code == 303
    assert _town(client, headers=headers, title="Boone").status_code == 303
    assert db_session.query(AnonymousAddressDay).count() == 0


def test_signed_in_visitors_skip_the_anonymous_guard(
    client, make_user, login, db_session, monkeypatch
):
    monkeypatch.setattr(svc, "ANONYMOUS_DAILY_LIMIT", 0)
    make_user(email="guard-in@example.com", role_name=REGISTERED_USER)
    login("guard-in@example.com")
    assert _town(client).status_code == 303


@pytest.mark.parametrize(
    ("forwarded", "peer", "hops", "expected"),
    [
        ("203.0.113.7", "10.0.0.1", 1, "203.0.113.7"),
        ("1.2.3.4, 203.0.113.7", "10.0.0.1", 1, "203.0.113.7"),
        ("1.2.3.4, 203.0.113.7, 10.0.0.9", "10.0.0.1", 2, "203.0.113.7"),
        ("203.0.113.7", "10.0.0.1", 0, None),
        (None, "10.0.0.1", 1, None),
        ("", "10.0.0.1", 1, None),
        ("not-an-ip", "10.0.0.1", 1, None),
        ("203.0.113.7", "10.0.0.1", 3, None),
        ("2001:db8::1", "10.0.0.1", 1, "2001:db8::1"),
    ],
)
def test_client_ip_from_chain(forwarded, peer, hops, expected):
    assert client_ip_from_chain(forwarded, peer, hops) == expected


# Bug report fields -----------------------------------------------------------


def test_bug_report_keeps_page_and_expectation(client, db_session):
    base = get_settings().public_base_url.rstrip("/")
    response = _bug(
        client,
        page_url=f"{base}/city/ames?date=today",
        expected="The map shows event pins.",
    )
    assert response.status_code == 303
    row = db_session.query(Suggestion).one()
    assert row.page_url == "/city/ames?date=today"
    assert row.expected == "The map shows event pins."


def test_bug_page_may_be_a_bare_path(client, db_session):
    assert _bug(client, page_url="/events/12").status_code == 303
    assert db_session.query(Suggestion).one().page_url == "/events/12"


@pytest.mark.parametrize(
    "bad", ["https://evil.example/city/ames", "//evil.example/x", "javascript:alert(1)"]
)
def test_bug_page_must_be_on_this_site(client, db_session, bad):
    response = _bug(client, page_url=bad)
    assert response.status_code == 422
    assert "page on this site" in response.text
    assert db_session.query(Suggestion).count() == 0


def _own_host():
    from urllib.parse import urlsplit

    return urlsplit(get_settings().public_base_url).netloc


@pytest.mark.parametrize(
    "bad",
    [
        "https://{host}//evil.example/x",
        "https://{host}///evil.example/x",
        "https://{host}/\\evil.example",
        "/\\evil.example/x",
        "https://[::1",
        "https://{host}:99999/x",
        "https://user@{host}/x",
        "/city/ames\x00",
        "/city/a b",
    ],
)
def test_malformed_or_network_path_links_are_refused(client, db_session, bad):
    response = _bug(client, page_url=bad.format(host=_own_host()))
    assert response.status_code == 422, bad
    assert "page on this site" in response.text
    assert db_session.query(Suggestion).count() == 0


def test_stored_page_link_is_only_linked_when_it_is_a_local_path(
    client, make_user, login, db_session
):
    # A row from before validation tightened, or written some other way,
    # is shown as text, never as a link that could leave the site.
    row = Suggestion(kind="bug", title="Old", details="d", page_url="//evil.example/x")
    db_session.add(row)
    db_session.commit()
    make_user(email="boss-link@example.com", role_name=ADMINISTRATOR)
    login("boss-link@example.com")
    html = client.get(f"/admin/suggestions/{row.id}").text
    assert 'href="//evil.example/x"' not in html
    assert "//evil.example/x" in html


def test_old_address_counters_are_pruned(client, db_session, trusted_hops):
    from datetime import date, timedelta

    trusted_hops(1)
    db_session.add(
        AnonymousAddressDay(day=date.today() - timedelta(days=3), address_hash="x" * 64, count=4)
    )
    db_session.commit()
    assert _town(client, headers={"x-forwarded-for": "203.0.113.20"}).status_code == 303
    db_session.expire_all()
    days = [row.day for row in db_session.query(AnonymousAddressDay).all()]
    assert days and all(day >= date.today() - timedelta(days=1) for day in days)


def test_feedback_form_has_the_new_bug_fields(client):
    html = client.get("/feedback?kind=bug").text
    assert 'name="page_url"' in html
    assert 'name="expected"' in html
    assert "Without an email we can't follow up with you individually." in html


def test_footer_has_report_a_bug_beside_feedback(client):
    html = client.get("/").text
    footer = html[html.index('class="site-footer"'):]
    feedback = footer.index('href="/feedback">New features / bug fixes')
    bug = footer.index('href="/feedback?kind=bug">Report a bug')
    assert feedback < bug
    assert 'href="/suggest">Suggest a town' in footer


# Admin review shows the new fields --------------------------------------------


def test_admin_detail_shows_bug_and_town_fields(client, make_user, login, db_session):
    _bug(client, page_url="/events/12", expected="A date.")
    _town(client, source_url="https://example.com/events")
    make_user(email="boss-view@example.com", role_name=ADMINISTRATOR)
    login("boss-view@example.com")
    bug, town = db_session.query(Suggestion).order_by(Suggestion.id).all()
    html = client.get(f"/admin/suggestions/{bug.id}").text
    assert 'href="/events/12"' in html
    assert "A date." in html
    html = client.get(f"/admin/suggestions/{town.id}").text
    assert "https://example.com/events" in html
    assert "not checked or fetched" in html


# Public response -------------------------------------------------------------


def _reply(client, suggestion_id, text):
    client.get(f"/admin/suggestions/{suggestion_id}")
    return client.post(
        f"/admin/suggestions/{suggestion_id}/reply",
        data={"csrf_token": client.cookies.get("csrf_token"), "public_reply": text},
        follow_redirects=False,
    )


def test_public_response_is_shown_to_the_sender_only(client, make_user, login, db_session):
    make_user(email="sender@example.com", role_name=REGISTERED_USER)
    make_user(email="other@example.com", role_name=REGISTERED_USER)
    make_user(email="boss-reply@example.com", role_name=ADMINISTRATOR)
    login("sender@example.com")
    _bug(client)
    row = db_session.query(Suggestion).one()

    login("boss-reply@example.com")
    # An internal note stays private beside the public response.
    client.post(
        f"/admin/suggestions/{row.id}/notes",
        data={"csrf_token": client.cookies.get("csrf_token"), "body": "Private: flaky tiles"},
    )
    response = _reply(client, row.id, "Fixed in today's update. Thanks!")
    assert response.status_code == 303
    db_session.expire_all()
    row = db_session.get(Suggestion, row.id)
    assert row.public_reply == "Fixed in today's update. Thanks!"
    assert row.public_reply_at is not None
    audit = db_session.query(AuditLog).filter_by(action=svc.AUDIT_PUBLIC_REPLY).one()
    assert "Fixed" not in (audit.after_state or "")
    page = client.get(f"/admin/suggestions/{row.id}").text
    assert "Wrote the public response" in page
    assert "No email is sent." in page
    # No email notification goes to the sender for a response.
    assert (
        db_session.query(Notification)
        .filter(Notification.notification_type != "suggestion_submitted")
        .count()
        == 0
    )

    login("sender@example.com")
    mine = client.get("/feedback").text
    assert "Response from the" in mine
    assert "Fixed in today&#39;s update. Thanks!" in mine
    assert "Private: flaky tiles" not in mine

    login("other@example.com")
    assert "Fixed in today" not in client.get("/feedback").text


def test_empty_public_response_removes_it(client, make_user, login, db_session):
    make_user(email="boss-rm@example.com", role_name=ADMINISTRATOR)
    _town(client)
    row = db_session.query(Suggestion).one()
    login("boss-rm@example.com")
    _reply(client, row.id, "We're on it.")
    _reply(client, row.id, "   ")
    db_session.expire_all()
    row = db_session.get(Suggestion, row.id)
    assert (row.public_reply, row.public_reply_at) == (None, None)
    assert "Removed the public response" in client.get(f"/admin/suggestions/{row.id}").text


def test_public_response_needs_manage_permission_and_csrf(client, make_user, login, db_session):
    make_user(email="ed-reply@example.com", role_name=EDITOR)
    _town(client)
    row = db_session.query(Suggestion).one()
    login("ed-reply@example.com")
    assert _reply(client, row.id, "Hi").status_code == 403
    make_user(email="boss-csrf@example.com", role_name=ADMINISTRATOR)
    login("boss-csrf@example.com")
    response = client.post(
        f"/admin/suggestions/{row.id}/reply",
        data={"csrf_token": "wrong", "public_reply": "Hi"},
        follow_redirects=False,
    )
    assert response.status_code in (400, 403)
    db_session.expire_all()
    assert db_session.get(Suggestion, row.id).public_reply is None


def test_overlong_public_response_is_refused(client, make_user, login, db_session):
    make_user(email="boss-long@example.com", role_name=ADMINISTRATOR)
    _town(client)
    row = db_session.query(Suggestion).one()
    login("boss-long@example.com")
    _reply(client, row.id, "x" * (svc.PUBLIC_REPLY_MAX + 1))
    db_session.expire_all()
    assert db_session.get(Suggestion, row.id).public_reply is None
