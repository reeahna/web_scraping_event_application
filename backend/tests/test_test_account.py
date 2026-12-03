"""The live-site test account: marked only after a verified email-code sign-in
to TEST_USER_EMAIL, always an ordinary Registered User, its submissions and
visits kept out of admin queues and counts, and a confirmed self-reset."""

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings, get_settings
from app.core.permissions import ADMINISTRATOR, EDITOR, REGISTERED_USER, SUPER_ADMINISTRATOR
from app.main import app as fastapi_app
from app.models.audit_log import AuditLog
from app.models.email_sign_in import SignInHistory
from app.models.notification import Notification
from app.models.role import Role
from app.models.site_visit import SiteVisitorDay
from app.models.suggestion import Suggestion
from app.models.user import User
from app.models.user_engagement import AlertPreference, SavedEvent, UserFollow
from app.models.user_role import UserRole
from app.models.user_session import UserSession
from app.routers import auth as auth_router
from app.services import site_visits
from app.services.email import MemoryEmailSender
from app.services.oauth_login import grant_superadmin

TEST_ADDRESS = "tester+bulletintest@example.invalid"
SECRET = "test-secret-" + "y" * 40
BROWSER = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/130.0 Safari/537.36"


@pytest.fixture
def outbox(monkeypatch):
    """Email sign-in on, codes captured, and TEST_USER_EMAIL configured."""
    sender = MemoryEmailSender()
    settings = get_settings()
    monkeypatch.setattr(settings, "email_code_secret", SECRET)
    monkeypatch.setattr(settings, "test_user_email", TEST_ADDRESS)
    monkeypatch.setattr(auth_router, "email_sign_in_available", lambda settings: True)
    monkeypatch.setattr(auth_router, "get_sign_in_email_sender", lambda settings: sender)
    return sender


def _code_sign_in(client, outbox, email):
    client.get("/auth/login")
    csrf = client.cookies.get("csrf_token")
    client.post(
        "/auth/email/request", data={"csrf_token": csrf, "email": email},
        follow_redirects=False,
    )
    code = re.search(r"\b(\d{6})\b", outbox.sent[-1].body).group(1)
    return client.post(
        "/auth/email/verify",
        data={"csrf_token": client.cookies.get("csrf_token"), "code": code},
        follow_redirects=False,
    )


def _roles(db_session, user_id):
    db_session.expire_all()
    return set(
        db_session.scalars(
            select(Role.name).join(UserRole, UserRole.role_id == Role.id).where(
                UserRole.user_id == user_id
            )
        )
    )


def _user(db_session, email):
    db_session.expire_all()
    return db_session.scalar(select(User).where(User.email == email))


def _post(client, path, **fields):
    data = {"csrf_token": client.cookies.get("csrf_token"), **fields}
    return client.post(path, data=data, follow_redirects=False)


@pytest.fixture
def test_account(client, outbox, db_session):
    """Signed in on `client` as the test account, by email code."""
    resp = _code_sign_in(client, outbox, TEST_ADDRESS)
    assert resp.status_code == 303 and resp.headers["location"] == "/"
    return _user(db_session, TEST_ADDRESS)


# --- becoming the test account ----------------------------------------------------


def test_settings_refuse_the_superadmin_address_as_test_address():
    with pytest.raises(ValueError, match="SUPERADMIN_EMAIL"):
        Settings(test_user_email="Boss@Example.com", superadmin_email="boss@example.com")


def test_email_code_marks_an_ordinary_test_account(client, test_account, db_session):
    assert test_account.is_test_account
    assert _roles(db_session, test_account.id) == {REGISTERED_USER}
    assert client.get("/account").status_code == 200
    assert client.get("/admin", follow_redirects=False).status_code in (303, 403)
    marked = db_session.scalars(
        select(AuditLog).where(AuditLog.action == "test_account_marked")
    ).all()
    assert len(marked) == 1 and marked[0].entity_id == test_account.id
    history = db_session.scalars(
        select(SignInHistory).where(SignInHistory.outcome == "signed_in")
    ).one()
    assert history.method == "email_code" and history.detail == "test account"


def test_other_addresses_are_never_marked(client, outbox, db_session):
    _code_sign_in(client, outbox, "someone@example.com")
    assert _user(db_session, "someone@example.com").is_test_account is False


def test_social_sign_in_never_opens_the_test_address(client, outbox, login, db_session):
    # A provider vouching for the address is not proof of holding the inbox
    # here; only an email code is.
    resp = login(TEST_ADDRESS)
    assert resp.status_code == 403
    assert client.get("/account", follow_redirects=False).status_code in (303, 401)
    user = _user(db_session, TEST_ADDRESS)
    assert user is None or user.is_test_account is False


def test_social_sign_in_never_opens_a_marked_account(
    client, outbox, login, db_session, monkeypatch
):
    _code_sign_in(client, outbox, TEST_ADDRESS)
    client.cookies.clear()
    # Even after TEST_USER_EMAIL moves to another address.
    monkeypatch.setattr(get_settings(), "test_user_email", "next@example.invalid")
    assert login(TEST_ADDRESS).status_code == 403


def test_an_account_with_any_other_role_is_refused(client, outbox, make_user, db_session):
    make_user(email=TEST_ADDRESS, role_name=EDITOR)
    resp = _code_sign_in(client, outbox, TEST_ADDRESS)
    assert resp.status_code == 403
    assert _user(db_session, TEST_ADDRESS).is_test_account is False
    assert client.get("/account", follow_redirects=False).status_code in (303, 401)


def test_flag_cannot_be_set_through_the_account_form(client, outbox, make_user, login,
                                                     db_session):
    make_user(email="plain@example.com", role_name=REGISTERED_USER)
    login("plain@example.com")
    resp = _post(client, "/account", display_name="Plain", is_test_account="1")
    assert resp.status_code == 422
    assert _user(db_session, "plain@example.com").is_test_account is False


def test_superadmin_is_never_granted_to_the_test_account(test_account, db_session):
    grant_superadmin(db_session, _user(db_session, TEST_ADDRESS), detail="test")
    assert _roles(db_session, test_account.id) == {REGISTERED_USER}


def test_admins_cannot_give_the_test_account_other_roles(
    client, test_account, make_super_admin, login, db_session
):
    make_super_admin("root@example.com")
    client.cookies.clear()
    login("root@example.com")
    for role_name in (ADMINISTRATOR, SUPER_ADMINISTRATOR, EDITOR):
        role = db_session.scalar(select(Role).where(Role.name == role_name))
        resp = _post(
            client, f"/admin/users/{test_account.id}/roles", role_id=role.id, action="assign"
        )
        assert resp.status_code == 403
    registered = db_session.scalar(select(Role).where(Role.name == REGISTERED_USER))
    resp = _post(
        client, f"/admin/users/{test_account.id}/roles", role_id=registered.id,
        action="revoke",
    )
    assert resp.status_code == 403
    assert _roles(db_session, test_account.id) == {REGISTERED_USER}

    html = client.get("/admin/users").text
    assert "The live-site test account" in html


def test_admins_can_still_change_ordinary_accounts(client, make_super_admin, make_user,
                                                   login, db_session):
    make_super_admin("root@example.com")
    user = make_user(email="helper@example.com", role_name=REGISTERED_USER)
    login("root@example.com")
    editor = db_session.scalar(select(Role).where(Role.name == EDITOR))
    resp = _post(client, f"/admin/users/{user.id}/roles", role_id=editor.id, action="assign")
    assert resp.status_code == 303
    assert EDITOR in _roles(db_session, user.id)


# --- submissions --------------------------------------------------------------------


def test_test_submissions_are_stored_quietly_and_hidden(
    client, test_account, make_user, login, db_session
):
    make_user(email="boss@example.com", role_name=ADMINISTRATOR)
    # Same validation as anyone: an incomplete report is refused.
    assert _post(client, "/feedback", kind="bug", title="Map is blank").status_code == 422
    resp = _post(
        client, "/feedback", kind="bug", title="Map is blank", details="Safari on iPhone."
    )
    assert resp.status_code == 303
    assert _post(client, "/suggest", kind="town", title="Ames",
                 university="Iowa State").status_code == 303
    assert "Map is blank" in client.get("/feedback").text

    rows = db_session.scalars(select(Suggestion)).all()
    assert len(rows) == 2 and all(r.is_test for r in rows)
    assert db_session.scalars(
        select(Notification).where(Notification.notification_type == "suggestion_submitted")
    ).all() == []

    client.cookies.clear()
    login("boss@example.com")
    assert "Map is blank" not in client.get("/admin/suggestions").text
    shown = client.get("/admin/suggestions?test=1").text
    assert "Map is blank" in shown and "Sent from the test account" in shown
    assert 'name="test" value="1" checked' in shown


def test_real_submissions_still_notify_and_list(client, test_account, make_user, login,
                                                 db_session):
    _post(client, "/feedback", kind="bug", title="Test bug", details="from the test account")
    client.cookies.clear()
    make_user(email="person@example.com", role_name=REGISTERED_USER)
    make_user(email="boss@example.com", role_name=ADMINISTRATOR)
    login("person@example.com")
    _post(client, "/feedback", kind="bug", title="Real bug", details="from a visitor")

    real = db_session.scalar(select(Suggestion).where(Suggestion.title == "Real bug"))
    assert real.is_test is False
    notes = db_session.scalars(
        select(Notification).where(Notification.notification_type == "suggestion_submitted")
    ).all()
    assert {n.related_resource_id for n in notes} == {real.id}

    client.cookies.clear()
    login("boss@example.com")
    html = client.get("/admin/suggestions").text
    assert "Real bug" in html and "Test bug" not in html


# --- visitor log --------------------------------------------------------------------


@pytest.fixture
def tracking(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "visit_tracking_enabled", True)
    monkeypatch.setattr(settings, "visit_flush_seconds", 3600)
    site_visits.reset_for_tests()
    yield
    site_visits.reset_for_tests()


def test_test_account_visits_are_not_counted(tracking, client, test_account, make_city,
                                             make_user, login, db_session):
    make_city(name="Ithaca", slug="ithaca")
    site_visits.reset_for_tests()
    headers = {"User-Agent": BROWSER, "X-Forwarded-For": "203.0.113.7"}
    client.get("/city/ithaca", headers=headers)
    site_visits.flush()
    db_session.expire_all()
    assert db_session.scalars(select(SiteVisitorDay)).all() == []

    # A real signed-in visitor and an anonymous one are still counted.
    client.cookies.clear()
    person = make_user(email="person@example.com", role_name=REGISTERED_USER)
    login("person@example.com")
    client.get("/city/ithaca", headers=headers)
    with TestClient(fastapi_app) as anonymous:
        anonymous.get("/city/ithaca", headers={**headers, "X-Forwarded-For": "198.51.100.4"})
    site_visits.flush()
    db_session.expire_all()
    # (The sign-in page the person passed through is an anonymous view.)
    rows = [r for r in db_session.scalars(select(SiteVisitorDay)) if r.towns == "ithaca"]
    assert len(rows) == 2
    assert {r.user_id for r in rows} == {person.id, None}


# --- reset --------------------------------------------------------------------------


def _engage(db_session, user_id, event_id, city_id):
    db_session.add(SavedEvent(user_id=user_id, event_id=event_id))
    db_session.add(UserFollow(user_id=user_id, follow_type="city", target_id=city_id))
    db_session.add(AlertPreference(user_id=user_id, unsubscribe_token=f"tok-{user_id}"))
    db_session.commit()


def test_reset_needs_the_confirmation_word(client, test_account, make_city, make_event,
                                           db_session):
    event = make_event(make_city())
    _engage(db_session, test_account.id, event.id, event.city_id)
    html = client.get("/account").text
    assert "Reset the test account" in html and "Saved events" in html
    assert "Type RESET to confirm" in html

    resp = _post(client, "/account/test-reset", confirmation="reset please")
    assert resp.status_code == 422
    db_session.expire_all()
    assert db_session.query(SavedEvent).count() == 1


def test_reset_clears_only_the_test_accounts_own_data(
    client, outbox, test_account, make_city, make_event, make_user, db_session
):
    event = make_event(make_city())
    other = make_user(email="person@example.com", role_name=REGISTERED_USER)
    _engage(db_session, test_account.id, event.id, event.city_id)
    _engage(db_session, other.id, event.id, event.city_id)
    _post(client, "/feedback", kind="bug", title="Test bug", details="d")
    db_session.add(Suggestion(user_id=other.id, kind="bug", title="Real bug", details="d"))
    db_session.commit()
    # A second signed-in session for the test account (another browser).
    with TestClient(fastapi_app) as second:
        _code_sign_in(second, outbox, TEST_ADDRESS)
    assert db_session.query(UserSession).filter_by(user_id=test_account.id).count() == 2

    resp = _post(client, "/account/test-reset", confirmation="RESET")
    assert resp.status_code == 303 and resp.headers["location"] == "/account"

    db_session.expire_all()
    uid = test_account.id
    assert db_session.query(SavedEvent).filter_by(user_id=uid).count() == 0
    assert db_session.query(UserFollow).filter_by(user_id=uid).count() == 0
    assert db_session.query(AlertPreference).filter_by(user_id=uid).count() == 0
    assert db_session.query(Suggestion).filter_by(user_id=uid).count() == 0
    assert db_session.query(UserSession).filter_by(user_id=uid).count() == 1
    # Kept: the account, its flag, its role, and this session.
    kept = _user(db_session, TEST_ADDRESS)
    assert kept.is_test_account and _roles(db_session, uid) == {REGISTERED_USER}
    assert client.get("/account").status_code == 200
    assert db_session.query(SignInHistory).filter_by(user_id=uid).count() >= 1
    audit = db_session.scalar(select(AuditLog).where(AuditLog.action == "test_account_reset"))
    assert audit.user_id == uid and audit.entity_id == uid
    # Someone else's data is untouched.
    assert db_session.query(SavedEvent).filter_by(user_id=other.id).count() == 1
    assert db_session.query(UserFollow).filter_by(user_id=other.id).count() == 1
    assert db_session.query(AlertPreference).filter_by(user_id=other.id).count() == 1
    assert db_session.query(Suggestion).filter_by(user_id=other.id).count() == 1


def test_real_accounts_cannot_reset(client, make_user, login, make_city, make_event,
                                   db_session):
    user = make_user(email="person@example.com", role_name=REGISTERED_USER)
    event = make_event(make_city())
    _engage(db_session, user.id, event.id, event.city_id)
    login("person@example.com")
    assert "Reset the test account" not in client.get("/account").text
    resp = _post(client, "/account/test-reset", confirmation="RESET")
    assert resp.status_code == 403
    db_session.expire_all()
    assert db_session.query(SavedEvent).filter_by(user_id=user.id).count() == 1


def test_reset_needs_sign_in_and_csrf(client, test_account):
    resp = client.post(
        "/account/test-reset", data={"csrf_token": "wrong", "confirmation": "RESET"},
        follow_redirects=False,
    )
    assert resp.status_code in (400, 403)
    with TestClient(fastapi_app) as anonymous:
        anonymous.get("/auth/login")
        resp = anonymous.post(
            "/account/test-reset",
            data={"csrf_token": anonymous.cookies.get("csrf_token"), "confirmation": "RESET"},
            follow_redirects=False,
        )
        assert resp.status_code in (303, 401)


def test_anonymous_feedback_is_never_test(client, outbox, make_user, login, db_session):
    make_user(email="boss@example.com", role_name=ADMINISTRATOR)
    client.get("/feedback")
    resp = _post(client, "/feedback", kind="bug", title="Anon bug", details="no account")
    assert resp.status_code == 303
    row = db_session.scalar(select(Suggestion).where(Suggestion.title == "Anon bug"))
    assert row.user_id is None and row.is_test is False
    assert db_session.scalars(
        select(Notification).where(Notification.related_resource_id == row.id)
    ).all()
    login("boss@example.com")
    assert "Anon bug" in client.get("/admin/suggestions").text
