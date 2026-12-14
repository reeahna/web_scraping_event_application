"""Signing in with a 6-digit code sent by email: the codes table, the sign-in
history, the limits, and the sign-in pages."""

import re
import smtplib
from datetime import UTC, datetime, timedelta

import pytest

from app.config import Settings, get_settings
from app.core.permissions import REGISTERED_USER, SUPER_ADMINISTRATOR
from app.models.email_sign_in import EmailSignInCode, SignInHistory
from app.models.external_identity import ExternalIdentity
from app.models.user import User
from app.routers import auth as auth_router
from app.services import email as email_service
from app.services import email_sign_in
from app.services.account_deletion import delete_account
from app.services.email import (
    MemoryEmailSender,
    NoopEmailSender,
    SmtpEmailSender,
    email_sign_in_available,
    get_email_sender,
    get_sign_in_email_sender,
)

SECRET = "test-secret-" + "x" * 40


class FailingSender:
    name = "failing"

    def send(self, message):
        return False


@pytest.fixture
def outbox(monkeypatch):
    """Email sign-in switched on, with codes captured instead of sent."""
    sender = MemoryEmailSender()
    monkeypatch.setattr(get_settings(), "email_code_secret", SECRET)
    monkeypatch.setattr(auth_router, "email_sign_in_available", lambda settings: True)
    monkeypatch.setattr(auth_router, "get_sign_in_email_sender", lambda settings: sender)
    return sender


def _code_from(message) -> str:
    return re.search(r"\b(\d{6})\b", message.body).group(1)


def _request(client, email, next=None):
    client.get("/auth/login")
    data = {"csrf_token": client.cookies.get("csrf_token"), "email": email}
    if next:
        data["next"] = next
    return client.post("/auth/email/request", data=data, follow_redirects=False)


def _verify(client, code, next=None):
    data = {"csrf_token": client.cookies.get("csrf_token"), "code": code}
    if next:
        data["next"] = next
    return client.post("/auth/email/verify", data=data, follow_redirects=False)


def _roles(user):
    return {ur.role.name for ur in user.user_roles}


# --- the full flow -----------------------------------------------------------------


def test_new_address_gets_a_code_and_signs_in(client, outbox, db_session):
    resp = _request(client, "  New.Person@Example.com ")
    assert resp.status_code == 303
    assert resp.headers["location"] == "/auth/email/verify"
    assert len(outbox.sent) == 1
    message = outbox.sent[0]
    assert message.to == "new.person@example.com"
    code = _code_from(message)

    page = client.get("/auth/email/verify")
    assert page.status_code == 200
    assert "new.person@example.com" in page.text
    assert 'autocomplete="one-time-code"' in page.text

    done = _verify(client, code)
    assert done.status_code == 303
    assert done.headers["location"] == "/"
    assert client.cookies.get(get_settings().session_cookie_name)

    user = db_session.query(User).filter_by(email="new.person@example.com").one()
    assert user.email_verified_at is not None
    assert _roles(user) == {REGISTERED_USER}
    assert client.get("/account").status_code == 200


def test_the_code_is_stored_hashed_and_expires_in_ten_minutes(client, outbox, db_session):
    _request(client, "a@example.com")
    code = _code_from(outbox.sent[0])
    row = db_session.query(EmailSignInCode).one()
    assert code not in row.code_hash
    created = row.created_at.replace(tzinfo=None)
    expires = row.expires_at.replace(tzinfo=None)
    assert expires - created == timedelta(minutes=10)
    assert row.code_hash.startswith("v1$")
    assert email_sign_in.code_matches(SECRET, row.code_hash, "a@example.com", code)
    assert not email_sign_in.code_matches(SECRET, row.code_hash, "b@example.com", code)


def test_the_hash_needs_the_server_secret(client, outbox, db_session):
    """A database-only copy can't test candidate codes: every one of the
    million codes hashed without the secret (or with another) misses."""
    _request(client, "a@example.com")
    code = _code_from(outbox.sent[0])
    stored = db_session.query(EmailSignInCode).one().code_hash
    assert SECRET not in stored
    assert not email_sign_in.code_matches("another-secret-" + "y" * 40, stored,
                                          "a@example.com", code)
    import hashlib
    for unkeyed in (
        hashlib.sha256(f"a@example.com:{code}".encode()).hexdigest(),
        hashlib.sha256(code.encode()).hexdigest(),
    ):
        assert unkeyed not in stored


def test_next_is_carried_through(client, outbox):
    resp = _request(client, "a@example.com", next="/account/saved")
    assert resp.headers["location"] == "/auth/email/verify?next=/account/saved"
    done = _verify(client, _code_from(outbox.sent[0]), next="/account/saved")
    assert done.headers["location"] == "/account/saved"


def test_an_unsafe_next_is_dropped(client, outbox):
    _request(client, "a@example.com", next="https://evil.example/")
    done = _verify(client, _code_from(outbox.sent[0]), next="//evil.example")
    assert done.headers["location"] == "/"


def test_existing_google_account_signs_in_with_a_code(client, outbox, login, db_session):
    login("member@example.com")
    client.cookies.clear()
    _request(client, "member@example.com")
    _verify(client, _code_from(outbox.sent[0]))
    assert db_session.query(User).filter_by(email="member@example.com").count() == 1


def test_a_code_works_only_once(client, outbox):
    _request(client, "a@example.com")
    code = _code_from(outbox.sent[0])
    assert _verify(client, code).status_code == 303
    client.cookies.set("email_sign_in_address", "a@example.com", path="/auth")
    again = _verify(client, code)
    assert again.status_code == 400
    assert "expired or is no longer valid" in again.text


# --- only the newest code works -------------------------------------------------------


def test_requesting_again_invalidates_the_first_code(client, outbox, db_session):
    _request(client, "a@example.com")
    _request(client, "a@example.com")
    first, second = (_code_from(m) for m in outbox.sent)
    if first == second:  # one in a million; nothing to compare
        pytest.skip("same code drawn twice")
    rows = db_session.query(EmailSignInCode).order_by(EmailSignInCode.id).all()
    assert rows[0].invalidated_at is not None
    assert rows[1].invalidated_at is None

    bad = _verify(client, first)
    assert bad.status_code == 400
    assert _verify(client, second).status_code == 303


def test_the_resend_button_on_the_code_page(client, outbox):
    _request(client, "a@example.com")
    page = client.get("/auth/email/verify")
    assert 'action="/auth/email/request"' in page.text
    assert 'name="email" value="a@example.com"' in page.text


# --- expiry and wrong guesses ---------------------------------------------------------


def test_an_expired_code_is_refused(client, outbox, db_session):
    _request(client, "a@example.com")
    row = db_session.query(EmailSignInCode).one()
    row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    db_session.commit()
    resp = _verify(client, _code_from(outbox.sent[0]))
    assert resp.status_code == 400
    assert "expired" in resp.text
    assert db_session.query(User).filter_by(email="a@example.com").count() == 0


def test_wrong_codes_count_down_then_kill_the_code(client, outbox, db_session):
    _request(client, "a@example.com")
    code = _code_from(outbox.sent[0])
    wrong = f"{(int(code) + 1) % 1_000_000:06d}"
    for left in (4, 3, 2, 1):
        resp = _verify(client, wrong)
        assert resp.status_code == 400
        assert f"{left} {'try' if left == 1 else 'tries'} left" in resp.text
    resp = _verify(client, wrong)
    assert "too many times" in resp.text
    # Even the right code no longer works.
    assert _verify(client, code).status_code == 400
    row = db_session.query(EmailSignInCode).one()
    assert row.failed_attempts == 5 and row.invalidated_at is not None


def test_a_malformed_code_is_not_counted(client, outbox, db_session):
    _request(client, "a@example.com")
    resp = _verify(client, "12ab")
    assert resp.status_code == 400
    assert "6-digit code" in resp.text
    assert db_session.query(EmailSignInCode).one().failed_attempts == 0


def test_spaces_in_the_code_are_allowed(client, outbox):
    _request(client, "a@example.com")
    code = _code_from(outbox.sent[0])
    assert _verify(client, f"{code[:3]} {code[3:]}").status_code == 303


# --- send limits -------------------------------------------------------------------


def test_codes_per_address_are_limited_without_saying_so(client, outbox, monkeypatch):
    monkeypatch.setattr(get_settings(), "email_codes_per_address_per_hour", 2)
    assert _request(client, "a@example.com").status_code == 303
    assert _request(client, "a@example.com").status_code == 303
    resp = _request(client, "a@example.com")
    # Same answer as a sent code; nothing is sent.
    assert resp.status_code == 303
    assert resp.headers["location"] == "/auth/email/verify"
    assert len(outbox.sent) == 2


def _answer(client, email):
    """What a visitor sees for a code request: status, redirect, cookie and the
    page it leads to."""
    client.cookies.clear()
    resp = _request(client, email)
    page = client.get("/auth/email/verify")
    return (
        resp.status_code,
        resp.headers.get("location"),
        resp.cookies.get("email_sign_in_address"),
        page.status_code,
        # The CSRF token is new for each cleared browser; everything else must match.
        re.sub(r'name="csrf_token" value="[^"]*"', "", page.text).replace(email, "<email>"),
    )


@pytest.mark.parametrize("registration_enabled", [False, True])
def test_existing_and_unknown_addresses_look_the_same_past_the_limit(
    client, outbox, monkeypatch, make_user, registration_enabled
):
    """Regression: with an existing account over its hourly limit, the answer
    must match an address with no account (which never gets a code row when
    registration is closed)."""
    monkeypatch.setattr(get_settings(), "registration_enabled", registration_enabled)
    monkeypatch.setattr(get_settings(), "email_codes_per_address_per_hour", 2)
    monkeypatch.setattr(get_settings(), "email_codes_per_ip_per_hour", 100)
    make_user("member@example.com")
    member = [_answer(client, "member@example.com") for _ in range(4)]
    stranger = [_answer(client, "nobody@example.com") for _ in range(4)]

    def strip_email(answers, email):
        return [(s, loc, cookie == email, ps, text) for s, loc, cookie, ps, text in answers]

    assert strip_email(member, "member@example.com") == strip_email(
        stranger, "nobody@example.com"
    )
    assert all(a[0] == 303 for a in member + stranger)
    sent_to = [m.to for m in outbox.sent]
    assert sent_to.count("member@example.com") == 2


def test_a_disabled_account_looks_like_any_other(client, outbox, make_user):
    make_user("off@example.com", is_active=False)
    off = _answer(client, "off@example.com")
    other = _answer(client, "other@example.com")
    assert off[:2] == other[:2] and off[3:] == other[3:]


def test_codes_per_ip_are_limited(client, outbox, monkeypatch):
    monkeypatch.setattr(get_settings(), "email_code_ip_limits_enabled", True)
    monkeypatch.setattr(get_settings(), "email_codes_per_ip_per_hour", 2)
    assert _request(client, "a@example.com").status_code == 303
    assert _request(client, "b@example.com").status_code == 303
    assert _request(client, "c@example.com").status_code == 429
    assert len(outbox.sent) == 2


def test_wrong_codes_per_ip_are_limited(client, outbox, monkeypatch):
    monkeypatch.setattr(get_settings(), "email_code_ip_limits_enabled", True)
    monkeypatch.setattr(get_settings(), "email_code_failures_per_ip_per_15_minutes", 1)
    _request(client, "a@example.com")
    code = _code_from(outbox.sent[0])
    _verify(client, f"{(int(code) + 1) % 1_000_000:06d}")
    assert _verify(client, code).status_code == 429


def test_an_invalid_address_is_refused(client, outbox):
    for bad in ("", "not-an-email", "a@b", "a b@example.com", "x" * 250 + "@example.com"):
        resp = _request(client, bad)
        assert resp.status_code == 400, bad
        assert "valid email address" in resp.text
    assert outbox.sent == []


def test_a_failed_send_leaves_no_working_code(client, monkeypatch, db_session):
    monkeypatch.setattr(get_settings(), "email_code_secret", SECRET)
    monkeypatch.setattr(auth_router, "email_sign_in_available", lambda settings: True)
    monkeypatch.setattr(auth_router, "get_sign_in_email_sender", lambda s: FailingSender())
    resp = _request(client, "a@example.com")
    # The email goes out after the response, so the answer is the usual one.
    assert resp.status_code == 303
    db_session.expire_all()
    assert db_session.query(EmailSignInCode).one().invalidated_at is not None
    outcomes = [r.outcome for r in db_session.query(SignInHistory).order_by(SignInHistory.id)]
    assert outcomes == ["code_issued", "code_send_failed"]


# --- limits do not depend on the process-local rate limiter --------------------------


def test_limits_hold_when_each_request_lands_on_a_fresh_worker(
    client, outbox, monkeypatch
):
    """The in-memory limiter is per process and resets on restart. Wiping it
    before every request (as a different worker or a restart would) must not
    reset any email-code limit, because those are counted in the database."""
    from app.services.rate_limit import _attempts_by_ip

    monkeypatch.setattr(get_settings(), "rate_limit_backend", "memory")
    monkeypatch.setattr(get_settings(), "email_code_ip_limits_enabled", True)
    monkeypatch.setattr(get_settings(), "email_codes_per_ip_per_hour", 2)
    monkeypatch.setattr(get_settings(), "email_code_failures_per_ip_per_15_minutes", 2)
    for address in ("a@example.com", "b@example.com"):
        _attempts_by_ip.clear()
        assert _request(client, address).status_code == 303
    _attempts_by_ip.clear()
    assert _request(client, "c@example.com").status_code == 429

    code = _code_from(outbox.sent[-1])
    wrong = f"{(int(code) + 1) % 1_000_000:06d}"
    for _ in range(2):
        _attempts_by_ip.clear()
        _verify(client, wrong)
    _attempts_by_ip.clear()
    assert _verify(client, code).status_code == 429


def test_email_sign_in_does_not_use_the_process_local_limiter():
    import inspect

    source = inspect.getsource(email_sign_in)
    assert "rate_limit" not in source


# --- one code, one sign-in, even when requests race ----------------------------------


def _issue(db_session, email="a@example.com"):
    from app.config import get_settings as gs

    gs().email_code_secret = gs().email_code_secret or SECRET
    result = email_sign_in.prepare_code(db_session, gs(), email)
    return result.pending


def test_two_sessions_cannot_both_claim_one_code(db_session, monkeypatch):
    from app.database import SessionLocal

    monkeypatch.setattr(get_settings(), "email_code_secret", SECRET)
    pending = _issue(db_session)
    now = datetime.now(UTC)
    first, second = SessionLocal(), SessionLocal()
    try:
        # Both have read the code as unused, as two simultaneous requests would.
        for session in (first, second):
            row = session.get(EmailSignInCode, pending.code_id)
            assert row.used_at is None
        assert email_sign_in.claim_code(first, pending.code_id, now, 5) is True
        assert email_sign_in.claim_code(second, pending.code_id, now, 5) is False
    finally:
        first.close()
        second.close()


def test_a_racing_verify_after_the_code_was_claimed_fails(db_session, monkeypatch):
    """verify_code reads the code, then another request claims it before this
    one does: the second sign-in is refused, not doubled."""
    monkeypatch.setattr(get_settings(), "email_code_secret", SECRET)
    pending = _issue(db_session)
    real_claim = email_sign_in.claim_code
    from app.database import SessionLocal

    def claim_after_a_rival(db, code_id, now, max_attempts):
        rival = SessionLocal()
        try:
            assert real_claim(rival, code_id, now, max_attempts) is True
        finally:
            rival.close()
        return real_claim(db, code_id, now, max_attempts)

    monkeypatch.setattr(email_sign_in, "claim_code", claim_after_a_rival)
    with pytest.raises(email_sign_in.EmailSignInError) as err:
        email_sign_in.verify_code(db_session, get_settings(), pending.email, pending.code)
    assert err.value.code == "expired"
    assert db_session.query(User).filter_by(email=pending.email).count() == 0


def test_racing_wrong_guesses_are_all_counted(db_session, monkeypatch):
    from app.database import SessionLocal

    monkeypatch.setattr(get_settings(), "email_code_secret", SECRET)
    pending = _issue(db_session)
    now = datetime.now(UTC)
    sessions = [SessionLocal() for _ in range(5)]
    try:
        for session in sessions:  # all read the row with 0 guesses first
            assert session.get(EmailSignInCode, pending.code_id).failed_attempts == 0
        counts = [email_sign_in.count_wrong_guess(s, pending.code_id, now, 5) for s in sessions]
    finally:
        for session in sessions:
            session.close()
    assert counts == [1, 2, 3, 4, 5]
    db_session.expire_all()
    row = db_session.get(EmailSignInCode, pending.code_id)
    assert row.failed_attempts == 5 and row.invalidated_at is not None
    # And the right code can no longer be claimed.
    assert email_sign_in.claim_code(db_session, pending.code_id, now, 5) is False


def test_an_expired_code_cannot_be_claimed(db_session, monkeypatch):
    monkeypatch.setattr(get_settings(), "email_code_secret", SECRET)
    pending = _issue(db_session)
    later = datetime.now(UTC) + timedelta(minutes=11)
    assert email_sign_in.claim_code(db_session, pending.code_id, later, 5) is False


def test_old_history_is_deleted_after_the_retention_period(db_session, monkeypatch):
    monkeypatch.setattr(get_settings(), "email_code_secret", SECRET)
    old = datetime.now(UTC) - timedelta(days=181)
    db_session.add(SignInHistory(method="google", outcome="signed_in", created_at=old))
    db_session.add(SignInHistory(method="google", outcome="signed_in"))
    db_session.commit()
    _issue(db_session)
    db_session.expire_all()
    assert db_session.query(SignInHistory).filter(
        SignInHistory.method == "google"
    ).count() == 1


# --- accounts that may not sign in ------------------------------------------------


def test_a_disabled_account_gets_no_code(client, outbox, make_user):
    make_user("off@example.com", is_active=False)
    resp = _request(client, "off@example.com")
    # Same answer as for anyone else, but nothing is sent.
    assert resp.status_code == 303
    assert outbox.sent == []


def test_closed_registration_sends_no_code_to_a_new_address(client, outbox, monkeypatch):
    monkeypatch.setattr(get_settings(), "registration_enabled", False)
    assert _request(client, "new@example.com").status_code == 303
    assert outbox.sent == []


def test_closed_registration_still_lets_an_existing_account_in(
    client, outbox, monkeypatch, make_user
):
    monkeypatch.setattr(get_settings(), "registration_enabled", False)
    make_user("old@example.com")
    _request(client, "old@example.com")
    assert _verify(client, _code_from(outbox.sent[0])).status_code == 303


def test_superadmin_email_gets_the_role(client, outbox, monkeypatch, db_session):
    monkeypatch.setattr(get_settings(), "superadmin_email", "Owner@Example.com")
    _request(client, "owner@example.com")
    done = _verify(client, _code_from(outbox.sent[0]))
    assert done.headers["location"] == "/admin"
    user = db_session.query(User).filter_by(email="owner@example.com").one()
    assert SUPER_ADMINISTRATOR in _roles(user)


def test_a_code_unlinks_a_social_sign_in_that_never_verified_the_address(
    client, outbox, login, db_session
):
    login("victim@example.com", provider="facebook", email_verified=False)
    client.cookies.clear()
    _request(client, "victim@example.com")
    _verify(client, _code_from(outbox.sent[0]))
    assert db_session.query(ExternalIdentity).count() == 0


# --- sign-in history ------------------------------------------------------------------


def test_history_records_sends_rejections_and_sign_ins(client, outbox, login, db_session):
    _request(client, "a@example.com")
    code = _code_from(outbox.sent[0])
    _verify(client, f"{(int(code) + 1) % 1_000_000:06d}")
    _verify(client, code)
    client.cookies.clear()
    login("g@example.com")

    rows = db_session.query(SignInHistory).order_by(SignInHistory.id).all()
    assert [(r.email, r.method, r.outcome) for r in rows] == [
        ("a@example.com", "email_code", "code_issued"),
        ("a@example.com", "email_code", "code_rejected"),
        ("a@example.com", "email_code", "signed_in"),
        ("g@example.com", "google", "signed_in"),
    ]
    user = db_session.query(User).filter_by(email="a@example.com").one()
    assert rows[2].user_id == user.id


def test_deleting_the_account_deletes_its_codes_and_history(client, outbox, db_session):
    _request(client, "a@example.com")
    _verify(client, _code_from(outbox.sent[0]))
    user = db_session.query(User).filter_by(email="a@example.com").one()
    delete_account(db_session, user)
    assert db_session.query(SignInHistory).count() == 0
    assert db_session.query(EmailSignInCode).count() == 0


# --- the sign-in page and switches -----------------------------------------------------


def test_the_email_form_is_hidden_and_routes_404_when_off(client):
    page = client.get("/auth/login")
    assert "/auth/email/request" not in page.text
    csrf = client.cookies.get("csrf_token")
    resp = client.post(
        "/auth/email/request", data={"csrf_token": csrf, "email": "a@example.com"}
    )
    assert resp.status_code == 404
    assert client.get("/auth/email/verify").status_code == 404


def test_the_email_form_shows_when_on(client, outbox):
    page = client.get("/auth/login")
    assert 'action="/auth/email/request"' in page.text
    assert 'autocomplete="email"' in page.text


def test_the_code_page_without_a_recent_request_goes_back(client, outbox):
    resp = client.get("/auth/email/verify", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/auth/login"


def test_requests_need_a_csrf_token(client, outbox):
    client.get("/auth/login")
    resp = client.post(
        "/auth/email/request", data={"csrf_token": "wrong", "email": "a@example.com"}
    )
    assert resp.status_code in (400, 403)
    assert outbox.sent == []


def test_switches_choose_the_sender():
    base = Settings(_env_file=None)
    assert isinstance(get_sign_in_email_sender(base), NoopEmailSender)
    assert not email_sign_in_available(base)

    smtp = Settings(
        _env_file=None, email_sign_in_enabled=True, email_backend="smtp",
        smtp_host="smtp.example.com", email_code_secret=SECRET,
    )
    assert isinstance(get_sign_in_email_sender(smtp), SmtpEmailSender)
    assert email_sign_in_available(smtp)
    # No secret, or a short one: not offered.
    for secret in (None, "too-short"):
        assert not email_sign_in_available(smtp.model_copy(update={"email_code_secret": secret}))
    # Alert emails stay off unless EMAIL_ENABLED is on too.
    assert isinstance(get_email_sender(smtp), NoopEmailSender)

    no_host = Settings(_env_file=None, email_sign_in_enabled=True, email_backend="smtp")
    assert not email_sign_in_available(no_host)


def test_console_backend_is_refused_for_codes_in_production():
    with pytest.raises(ValueError, match="EMAIL_BACKEND=console"):
        Settings(
            _env_file=None, app_env="production", email_sign_in_enabled=True,
            email_backend="console",
        )


# --- the SMTP sender ------------------------------------------------------------------


class FakeSmtp:
    instances: list["FakeSmtp"] = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port = host, port
        self.calls: list = []
        FakeSmtp.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        self.calls.append("starttls")

    def login(self, user, password):
        self.calls.append(("login", user, password))

    def send_message(self, message):
        self.calls.append(("send", message["To"], message["Subject"], message["From"]))


@pytest.fixture
def fake_smtp(monkeypatch):
    FakeSmtp.instances = []
    monkeypatch.setattr(email_service.smtplib, "SMTP", FakeSmtp)
    monkeypatch.setattr(email_service.smtplib, "SMTP_SSL", FakeSmtp)
    return FakeSmtp


def _smtp_sender(port=587):
    return SmtpEmailSender(
        host="smtp.example.com", port=port, username="me@example.com",
        password="app-password", from_address="me@example.com", from_name="Bulletin",
    )


def test_smtp_uses_starttls_then_logs_in_and_sends(fake_smtp):
    ok = _smtp_sender().send(email_service.EmailMessage("to@example.com", "Hi", "Body"))
    assert ok
    calls = fake_smtp.instances[0].calls
    assert calls[0] == "starttls"
    assert calls[1] == ("login", "me@example.com", "app-password")
    assert calls[2] == ("send", "to@example.com", "Hi", "Bulletin <me@example.com>")


def test_smtp_port_465_uses_implicit_tls(fake_smtp):
    _smtp_sender(465).send(email_service.EmailMessage("to@example.com", "Hi", "Body"))
    assert "starttls" not in fake_smtp.instances[0].calls


def test_smtp_failure_returns_false(monkeypatch):
    def boom(*args, **kwargs):
        raise smtplib.SMTPAuthenticationError(535, b"bad")

    monkeypatch.setattr(email_service.smtplib, "SMTP", boom)
    assert _smtp_sender().send(email_service.EmailMessage("to@example.com", "Hi", "B")) is False


# --- readiness and the privacy policy ---------------------------------------------------


def test_readiness_warns_when_email_sign_in_is_on_but_not_usable():
    from app.core.production_checks import production_blockers

    half = Settings(_env_file=None, email_sign_in_enabled=True, email_backend="smtp",
                    smtp_host="smtp.example.com")
    codes = {i.code for i in production_blockers(half)}
    assert "email_sign_in_not_configured" in codes
    full = half.model_copy(update={"email_code_secret": SECRET})
    assert "email_sign_in_not_configured" not in {i.code for i in production_blockers(full)}


def test_privacy_policy_describes_sign_in_history(client):
    page = client.get("/privacy").text
    assert "Sign-in history" in page
    assert "user agent" in page
    assert "180 days" in page
    assert "sign-in history" in page  # in what account deletion removes


# --- concurrency: limits and account creation under simultaneous requests ------------
# These run on whichever database the suite uses: SQLite locally, and PostgreSQL in
# CI's postgres job (TEST_DATABASE_URL). Each thread has its own database session,
# as each web request does.


def _all_at_once(jobs):
    """Run each job in its own thread with its own session, released together."""
    import threading

    from app.database import SessionLocal

    barrier = threading.Barrier(len(jobs))
    results: list = [None] * len(jobs)

    def run(index, job):
        db = SessionLocal()
        try:
            barrier.wait()
            try:
                results[index] = job(db)
            except email_sign_in.EmailSignInError as exc:
                results[index] = exc.code
            except Exception as exc:  # any database error fails the test below
                results[index] = f"error: {type(exc).__name__}: {exc}"
        finally:
            db.close()

    threads = [threading.Thread(target=run, args=(i, job)) for i, job in enumerate(jobs)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


@pytest.fixture
def code_settings(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "email_code_secret", SECRET)
    return settings


@pytest.fixture
def ip_limits(code_settings, monkeypatch):
    monkeypatch.setattr(code_settings, "email_code_ip_limits_enabled", True)
    return code_settings


def test_simultaneous_requests_from_one_ip_stay_within_the_limit(
    code_settings, ip_limits, db_session
):
    code_settings.email_codes_per_ip_per_hour = 3
    try:
        results = _all_at_once([
            (lambda db, i=i: email_sign_in.prepare_code(
                db, code_settings, f"p{i}@example.com", ip_address="203.0.113.9"
            ).email)
            for i in range(12)
        ])
    finally:
        code_settings.email_codes_per_ip_per_hour = 10
    assert not [r for r in results if str(r).startswith("error")], results
    assert sum(1 for r in results if r != "too_many_codes") == 3
    assert results.count("too_many_codes") == 9
    assert db_session.query(EmailSignInCode).count() == 3


def test_simultaneous_requests_for_one_address_stay_within_its_limit(
    code_settings, db_session
):
    code_settings.email_codes_per_address_per_hour = 2
    try:
        results = _all_at_once([
            (lambda db, i=i: email_sign_in.prepare_code(
                db, code_settings, "busy@example.com", ip_address=f"198.51.100.{i}"
            ).pending is not None)
            for i in range(8)
        ])
    finally:
        code_settings.email_codes_per_address_per_hour = 5
    # Every request gets the ordinary answer; only two codes are issued.
    assert results.count(True) == 2 and results.count(False) == 6, results
    assert db_session.query(EmailSignInCode).filter_by(email="busy@example.com").count() == 2


def test_simultaneous_wrong_codes_from_one_ip_stay_within_the_limit(
    code_settings, ip_limits, db_session
):
    pendings = [
        email_sign_in.prepare_code(db_session, code_settings, f"g{i}@example.com").pending
        for i in range(10)
    ]
    code_settings.email_code_failures_per_ip_per_15_minutes = 3

    def guess(pending):
        wrong = f"{(int(pending.code) + 1) % 1_000_000:06d}"
        return lambda db: email_sign_in.verify_code(
            db, code_settings, pending.email, wrong, ip_address="192.0.2.7"
        )

    try:
        results = _all_at_once([guess(p) for p in pendings])
    finally:
        code_settings.email_code_failures_per_ip_per_15_minutes = 30
    assert not [r for r in results if str(r).startswith("error")], results
    assert results.count("wrong_code") == 3
    assert results.count("too_many_checks") == 7
    db_session.expire_all()
    assert sum(r.failed_attempts for r in db_session.query(EmailSignInCode)) == 3


def test_a_correct_code_does_not_use_up_a_check(code_settings, ip_limits, db_session):
    code_settings.email_code_failures_per_ip_per_15_minutes = 1
    try:
        for i in range(3):
            pending = email_sign_in.prepare_code(
                db_session, code_settings, f"ok{i}@example.com"
            ).pending
            email_sign_in.verify_code(
                db_session, code_settings, pending.email, pending.code,
                ip_address="192.0.2.8",
            )
    finally:
        code_settings.email_code_failures_per_ip_per_15_minutes = 30
    assert db_session.query(User).filter(User.email.like("ok%")).count() == 3


def test_limit_counters_hold_no_raw_addresses(code_settings, ip_limits, db_session):
    from app.models.email_sign_in import SignInRateCounter

    email_sign_in.prepare_code(
        db_session, code_settings, "private@example.com", ip_address="203.0.113.50"
    )
    keys = [c.key for c in db_session.query(SignInRateCounter)]
    assert len(keys) == 4  # the IP, the address, and the site per hour and per day
    assert not any("private" in k or "203.0.113" in k for k in keys)


@pytest.mark.parametrize("round_", range(5))
def test_two_new_accounts_signing_in_at_once(code_settings, db_session, round_):
    pendings = [
        email_sign_in.prepare_code(
            db_session, code_settings, f"new{round_}-{i}@example.com"
        ).pending
        for i in range(2)
    ]
    results = _all_at_once([
        (lambda db, p=p: email_sign_in.verify_code(db, code_settings, p.email, p.code).id)
        for p in pendings
    ])
    assert all(isinstance(r, int) for r in results), results
    db_session.expire_all()
    for pending in pendings:
        users = db_session.query(User).filter_by(email=pending.email).all()
        assert len(users) == 1
        assert _roles(users[0]) == {REGISTERED_USER}
        assert users[0].email_verified_at is not None
        code = db_session.get(EmailSignInCode, pending.code_id)
        assert code.used_at is not None


def test_an_account_created_elsewhere_mid_sign_in_is_used_not_an_error(
    code_settings, db_session, monkeypatch
):
    """A social sign-in creates the same address between the code check and
    the account insert: the unique email rejects the second insert, and the
    code sign-in uses the account that now exists."""
    from app.database import SessionLocal
    from app.repositories import user as user_repo

    pending = email_sign_in.prepare_code(db_session, code_settings, "both@example.com").pending
    real_create = user_repo.create_user

    def create_after_a_rival(db, *, email, full_name=None):
        rival = SessionLocal()
        try:
            real_create(rival, email=email)
            rival.commit()
        finally:
            rival.close()
        return real_create(db, email=email, full_name=full_name)

    monkeypatch.setattr(email_sign_in, "create_user", create_after_a_rival)
    user = email_sign_in.verify_code(db_session, code_settings, pending.email, pending.code)
    assert user.email == "both@example.com"
    assert db_session.query(User).filter_by(email="both@example.com").count() == 1


# --- visitor IP: the per-IP limits stay off until there is a trusted IP --------------

FORGED_HEADERS = [
    {"X-Forwarded-For": "198.51.100.1"},
    {"X-Forwarded-For": "198.51.100.2, 10.0.0.1"},
    {"X-Real-IP": "198.51.100.3"},
    {"Forwarded": "for=198.51.100.4"},
    {"CF-Connecting-IP": "198.51.100.5"},
    {"True-Client-IP": "198.51.100.6"},
]


def test_per_ip_limits_are_off_by_default():
    assert Settings(_env_file=None).email_code_ip_limits_enabled is False


def test_render_config_does_not_turn_on_the_per_ip_limits():
    from pathlib import Path

    blueprint = (Path(__file__).resolve().parents[2] / "render.yaml").read_text()
    assert "EMAIL_CODE_IP_LIMITS_ENABLED" not in blueprint
    assert "EMAIL_SIGN_IN_ENABLED" not in blueprint


def test_the_server_command_does_not_trust_forwarding_headers_from_anyone():
    """Uvicorn rewrites request.client from X-Forwarded-For only for peers in
    --forwarded-allow-ips (default 127.0.0.1). On Render the peer is Render's
    proxy, so the app sees that address, never a visitor-supplied header. A
    trust-everyone setting would let any visitor pick their own IP."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    start = (root / "backend" / "start.sh").read_text()
    blueprint = (root / "render.yaml").read_text()
    dockerfile = (root / "backend" / "Dockerfile").read_text()
    for text in (start, blueprint, dockerfile):
        assert "forwarded-allow-ips" not in text
        assert "FORWARDED_ALLOW_IPS" not in text


def test_readiness_warns_if_the_per_ip_limits_are_turned_on():
    from app.core.production_checks import production_blockers

    on = Settings(_env_file=None, email_code_ip_limits_enabled=True)
    assert "email_code_ip_limits_untrusted" in {i.code for i in production_blockers(on)}
    off = Settings(_env_file=None)
    assert "email_code_ip_limits_untrusted" not in {i.code for i in production_blockers(off)}


def test_with_ip_limits_off_no_ip_counter_is_kept(code_settings, db_session):
    from app.models.email_sign_in import SignInRateCounter

    for i in range(15):  # more than EMAIL_CODES_PER_IP_PER_HOUR
        pending = email_sign_in.prepare_code(
            db_session, code_settings, f"shared{i}@example.com", ip_address="10.0.0.1"
        ).pending
        assert pending is not None
    kinds = {c.key.split(":")[0] for c in db_session.query(SignInRateCounter)}
    assert kinds == {"request-address", "request-site", "request-site-day"}


def test_forged_forwarding_headers_do_not_change_the_visitor_ip(
    client, outbox, monkeypatch, db_session
):
    """Each request claims a different client in a header a visitor can set.
    None of them may move the request onto a fresh per-IP key, and history
    records the connection's address, not the claimed one."""
    monkeypatch.setattr(get_settings(), "email_code_ip_limits_enabled", True)
    monkeypatch.setattr(get_settings(), "email_codes_per_ip_per_hour", 2)
    statuses = []
    for i, headers in enumerate(FORGED_HEADERS):
        client.get("/auth/login")
        token = client.cookies.get("csrf_token")
        resp = client.post(
            "/auth/email/request",
            data={"email": f"f{i}@example.com", "csrf_token": token},
            headers=headers, follow_redirects=False,
        )
        statuses.append(resp.status_code)
    assert statuses == [303, 303, 429, 429, 429, 429]
    ips = {r.ip_address for r in db_session.query(SignInHistory)}
    assert ips == {"testclient"}


def test_different_visitors_get_their_own_ip_keys(ip_limits, db_session):
    ip_limits.email_codes_per_ip_per_hour = 1
    try:
        first = email_sign_in.prepare_code(
            db_session, ip_limits, "v1@example.com", ip_address="203.0.113.1"
        )
        second = email_sign_in.prepare_code(
            db_session, ip_limits, "v2@example.com", ip_address="203.0.113.2"
        )
        with pytest.raises(email_sign_in.EmailSignInError) as again:
            email_sign_in.prepare_code(
                db_session, ip_limits, "v3@example.com", ip_address="203.0.113.1"
            )
    finally:
        ip_limits.email_codes_per_ip_per_hour = 10
    assert first.pending and second.pending
    assert again.value.code == "too_many_codes"


def test_the_site_wide_hourly_cap_holds_under_simultaneous_requests(
    code_settings, db_session
):
    code_settings.email_codes_site_per_hour = 4
    try:
        results = _all_at_once([
            (lambda db, i=i: email_sign_in.prepare_code(
                db, code_settings, f"site{i}@example.com", ip_address=f"192.0.2.{i}"
            ).pending is not None)
            for i in range(10)
        ])
    finally:
        code_settings.email_codes_site_per_hour = 60
    # Everyone gets the ordinary answer; only four codes go out.
    assert results.count(True) == 4 and results.count(False) == 6, results
    assert db_session.query(EmailSignInCode).count() == 4
    details = {r.detail for r in db_session.query(SignInHistory).filter_by(outcome="refused")}
    assert details == {"hourly limit for the site"}


def test_the_site_wide_daily_ceiling_holds_across_hours(code_settings, db_session):
    """Each hour stays under its cap, but the day as a whole stops at the
    daily ceiling, so a long busy day cannot pass the sender's daily quota."""
    code_settings.email_codes_site_per_hour = 2
    code_settings.email_codes_site_per_day = 5
    day = datetime(2026, 12, 2, tzinfo=UTC)
    issued = []
    try:
        for hour in range(4):
            for i in range(2):
                pending = email_sign_in.prepare_code(
                    db_session, code_settings, f"day{hour}-{i}@example.com",
                    now=day + timedelta(hours=hour, minutes=i),
                ).pending
                issued.append(pending is not None)
        next_day = email_sign_in.prepare_code(
            db_session, code_settings, "tomorrow@example.com",
            now=day + timedelta(days=1, minutes=1),
        ).pending
    finally:
        code_settings.email_codes_site_per_hour = 60
        code_settings.email_codes_site_per_day = 400
    assert issued == [True, True, True, True, True, False, False, False]
    assert next_day is not None
    details = [r.detail for r in db_session.query(SignInHistory).filter_by(outcome="refused")]
    assert details == ["daily limit for the site"] * 3


def test_the_site_wide_daily_ceiling_holds_under_simultaneous_requests(
    code_settings, db_session
):
    code_settings.email_codes_site_per_day = 3
    try:
        results = _all_at_once([
            (lambda db, i=i: email_sign_in.prepare_code(
                db, code_settings, f"burst{i}@example.com"
            ).pending is not None)
            for i in range(10)
        ])
    finally:
        code_settings.email_codes_site_per_day = 400
    assert results.count(True) == 3 and results.count(False) == 7, results
    assert db_session.query(EmailSignInCode).count() == 3


def test_the_daily_ceiling_defaults_under_gmails_daily_quota():
    settings = Settings(_env_file=None)
    assert settings.email_codes_site_per_day <= 500
    assert settings.email_codes_site_per_day < settings.email_codes_site_per_hour * 24


# --- history retention runs on the scheduler ------------------------------------------


def _history(db_session, *, days_old, user_id=None, method="google"):
    row = SignInHistory(
        method=method, outcome="signed_in", user_id=user_id,
        email=f"{method}-{days_old}@example.com",
        created_at=datetime.now(UTC) - timedelta(days=days_old),
    )
    db_session.add(row)
    db_session.commit()
    return row.id


async def test_the_scheduler_removes_old_history_without_any_code_request(
    code_settings, db_session, make_user
):
    from app.models.email_sign_in import SignInRateCounter
    from app.scheduler.runtime import SchedulerRuntime

    user = make_user(email="kept@example.com")
    old_user_row = _history(db_session, days_old=181, user_id=user.id)
    old_anonymous = _history(db_session, days_old=200, method="email_code")
    recent_user_row = _history(db_session, days_old=179, user_id=user.id)
    recent_anonymous = _history(db_session, days_old=1, method="email_code")
    long_ago = datetime.now(UTC) - timedelta(days=2)
    db_session.add(EmailSignInCode(
        email="x@example.com", code_hash="v1$00", created_at=long_ago,
        expires_at=long_ago + timedelta(minutes=10), failed_attempts=0,
    ))
    db_session.add(SignInRateCounter(key="request-address:old:1", window_start=long_ago,
                                     count=1))
    db_session.commit()

    runtime = SchedulerRuntime(holder="test")
    await runtime._sign_in_retention_tick()  # not the leader: leaves everything
    db_session.expire_all()
    assert db_session.query(SignInHistory).count() == 4

    runtime._is_leader = True
    await runtime._sign_in_retention_tick()
    db_session.expire_all()
    remaining = {r.id for r in db_session.query(SignInHistory)}
    assert remaining == {recent_user_row, recent_anonymous}
    assert old_user_row not in remaining and old_anonymous not in remaining
    assert db_session.query(EmailSignInCode).count() == 0
    assert db_session.query(SignInRateCounter).count() == 0
    # Nothing asked for a code: the scheduler alone did this.
    assert db_session.query(SignInHistory).filter_by(outcome="code_issued").count() == 0


def test_retention_follows_the_setting(code_settings, db_session, monkeypatch):
    monkeypatch.setattr(code_settings, "sign_in_history_retention_days", 30)
    stale = _history(db_session, days_old=31, method="email_code")
    fresh = _history(db_session, days_old=29, method="email_code")
    deleted = email_sign_in.purge_expired(db_session, code_settings)
    assert deleted["history"] == 1
    assert {r.id for r in db_session.query(SignInHistory)} == {fresh}
    assert stale != fresh


def test_the_retention_job_is_scheduled_hourly():
    import inspect

    from app.scheduler.runtime import SchedulerRuntime

    source = inspect.getsource(SchedulerRuntime)
    assert 'id="sign_in_retention"' in source
    assert "self._tracked(self._sign_in_retention_tick), \"interval\", hours=1" in source


def test_account_deletion_still_removes_codes_and_history_after_cleanup_changes(
    code_settings, db_session
):
    pending = email_sign_in.prepare_code(db_session, code_settings, "gone@example.com").pending
    user = email_sign_in.verify_code(db_session, code_settings, pending.email, pending.code)
    _history(db_session, days_old=2, user_id=user.id)
    other = _history(db_session, days_old=2, method="email_code")
    delete_account(db_session, user)
    db_session.expire_all()
    assert db_session.query(EmailSignInCode).filter_by(email="gone@example.com").count() == 0
    assert {r.id for r in db_session.query(SignInHistory)} == {other}


def test_a_window_row_created_by_a_rival_mid_reservation_is_not_taken_as_full(
    db_session, monkeypatch
):
    """Our UPDATE finds no row, then a rival request creates it before we
    look again. The window still has room, so the slot must be taken."""
    from types import SimpleNamespace

    from app.models.email_sign_in import SignInRateCounter

    now = datetime.now(UTC)
    real_execute = db_session.execute
    calls = {"n": 0}

    def first_update_misses(statement, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            start = datetime.fromtimestamp(int(now.timestamp()) // 3600 * 3600, UTC)
            db_session.add(SignInRateCounter(
                key=email_sign_in._counter_key("request-site", "all", start),
                window_start=start, count=1,
            ))
            db_session.flush()
            return SimpleNamespace(rowcount=0)
        return real_execute(statement, *args, **kwargs)

    monkeypatch.setattr(db_session, "execute", first_update_misses)
    key = email_sign_in.reserve_slot(
        db_session, "request-site", "all", limit=5, window=timedelta(hours=1), now=now
    )
    monkeypatch.undo()
    assert key is not None
    assert db_session.query(SignInRateCounter).one().count == 2
