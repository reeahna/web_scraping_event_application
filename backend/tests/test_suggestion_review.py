"""Admins review one suggestion at a time: notes, status history, duplicates,
and the town a town suggestion became."""

import pytest

from app.core.permissions import ADMINISTRATOR, EDITOR, REGISTERED_USER
from app.models.audit_log import AuditLog
from app.models.suggestion import Suggestion, SuggestionNote
from app.services import suggestions as svc


@pytest.fixture
def admin(make_user, login):
    user = make_user(email="review-admin@example.com", role_name=ADMINISTRATOR)
    login("review-admin@example.com")
    return user


def _add(db_session, **values) -> Suggestion:
    values.setdefault("kind", "bug")
    values.setdefault("title", "Map is blank")
    row = Suggestion(**values)
    db_session.add(row)
    db_session.commit()
    db_session.refresh(row)
    return row


def _post(client, path, **fields):
    data = {"csrf_token": client.cookies.get("csrf_token"), **fields}
    return client.post(path, data=data, follow_redirects=False)


def test_detail_page_shows_what_was_sent(client, admin, make_user, db_session):
    sender = make_user(email="sender@example.com", role_name=REGISTERED_USER)
    row = _add(
        db_session,
        user_id=sender.id,
        kind="town",
        title="Athens",
        region="GA",
        university="University of Georgia",
        details="Calendar at calendar.uga.edu\nand the city site.",
    )
    response = client.get(f"/admin/suggestions/{row.id}")
    assert response.status_code == 200
    html = response.text
    assert "Town #" in html and "Athens" in html
    assert "University of Georgia" in html
    assert "sender@example.com" in html
    assert "and the city site." in html
    assert "Internal notes" in html
    # The list links to it.
    listing = client.get("/admin/suggestions?status=all").text
    assert f'href="/admin/suggestions/{row.id}"' in listing


def test_detail_page_needs_reports_view(client, make_user, login, db_session):
    row = _add(db_session)
    make_user(email="plain@example.com", role_name=REGISTERED_USER)
    login("plain@example.com")
    assert client.get(
        f"/admin/suggestions/{row.id}", follow_redirects=False
    ).status_code == 403
    assert _post(client, f"/admin/suggestions/{row.id}/notes", body="x").status_code == 403
    assert db_session.query(SuggestionNote).count() == 0


def test_viewers_without_manage_see_but_cannot_change(client, make_user, login, db_session):
    row = _add(db_session)
    db_session.add(SuggestionNote(suggestion_id=row.id, body="Repro on Safari"))
    db_session.commit()
    make_user(email="editor@example.com", role_name=EDITOR)
    login("editor@example.com")
    html = client.get(f"/admin/suggestions/{row.id}").text
    assert "Repro on Safari" in html
    assert f'action="/admin/suggestions/{row.id}/notes"' not in html
    assert _post(client, f"/admin/suggestions/{row.id}/notes", body="x").status_code == 403
    assert _post(
        client, f"/admin/suggestions/{row.id}/duplicate", duplicate_of="1"
    ).status_code == 403


def test_unknown_suggestion_is_404(client, admin):
    assert client.get("/admin/suggestions/999").status_code == 404


def test_notes_are_timestamped_audited_and_never_public(
    client, admin, make_user, login, db_session
):
    sender = make_user(email="bug-sender@example.com", role_name=REGISTERED_USER)
    row = _add(db_session, user_id=sender.id, details="d")
    first = _post(client, f"/admin/suggestions/{row.id}/notes", body="Can't reproduce yet")
    assert first.status_code == 303
    assert first.headers["location"] == f"/admin/suggestions/{row.id}"
    _post(client, f"/admin/suggestions/{row.id}/notes", body="  Reproduced on iPhone  ")
    notes = db_session.query(SuggestionNote).order_by(SuggestionNote.id).all()
    assert [n.body for n in notes] == ["Can't reproduce yet", "Reproduced on iPhone"]
    assert all(n.author_id == admin.id and n.created_at for n in notes)

    html = client.get(f"/admin/suggestions/{row.id}").text
    # Newest first.
    assert html.index("Reproduced on iPhone") < html.index("Can&#39;t reproduce yet")
    audit = db_session.query(AuditLog).filter_by(action=svc.AUDIT_NOTE).all()
    assert len(audit) == 2
    assert "iPhone" not in (audit[0].after_state or "")

    # The sender's own page never shows them.
    login("bug-sender@example.com")
    mine = client.get("/feedback?kind=bug").text
    assert "Map is blank" in mine
    assert "iPhone" not in mine and "reproduce" not in mine


def test_empty_note_is_refused(client, admin, db_session):
    row = _add(db_session)
    response = _post(client, f"/admin/suggestions/{row.id}/notes", body="   ")
    assert response.status_code == 303
    assert db_session.query(SuggestionNote).count() == 0
    assert "Write the note first." in client.get(response.headers["location"]).text


def test_status_change_from_detail_page_shows_in_history(client, admin, db_session):
    row = _add(db_session)
    page = f"/admin/suggestions/{row.id}"
    response = _post(client, page, status="needs_info", back=page)
    assert response.status_code == 303
    assert response.headers["location"] == page
    db_session.refresh(row)
    assert row.status == "needs_info"
    _post(client, page, status="done", back=page)
    html = client.get(page).text
    assert "Status: New to Needs more info" in html
    assert "Status: Needs more info to Fixed" in html
    assert "review-admin@example.com" in html


def test_back_link_never_leaves_the_suggestions_admin(client, admin, db_session):
    row = _add(db_session)
    for back in ("https://evil.example/", "/admin/suggestions//evil.example", "/admin/users"):
        response = _post(client, f"/admin/suggestions/{row.id}", status="planned", back=back)
        assert response.headers["location"] == "/admin/suggestions"


def test_needs_more_info_is_shown_to_the_sender(client, make_user, login, db_session):
    sender = make_user(email="needs@example.com", role_name=REGISTERED_USER)
    _add(db_session, user_id=sender.id, details="d", status="needs_info")
    login("needs@example.com")
    assert "Needs more info" in client.get("/feedback?kind=bug").text


def test_list_shows_open_suggestions_by_default(client, admin, db_session):
    for title, status in (
        ("Open new", "new"),
        ("Open info", "needs_info"),
        ("Open planned", "planned"),
        ("Closed added", "done"),
        ("Closed declined", "declined"),
    ):
        _add(db_session, title=title, status=status)
    default = client.get("/admin/suggestions").text
    assert "Open new" in default and "Open info" in default and "Open planned" in default
    assert "Closed added" not in default and "Closed declined" not in default
    assert '<option value="open" selected>' in default
    everything = client.get("/admin/suggestions?status=all").text
    assert "Closed added" in everything and "Open new" in everything
    declined = client.get("/admin/suggestions?status=declined").text
    assert "Closed declined" in declined and "Open new" not in declined


def test_possible_duplicates_are_only_suggested(client, admin, db_session):
    original = _add(db_session, kind="town", title="Athens", region="Georgia", university="UGA")
    again = _add(db_session, kind="town", title="athens", region="GA", university="UGA")
    other_state = _add(db_session, kind="town", title="Athens", region="OH", university="Ohio")
    page = client.get(f"/admin/suggestions/{again.id}").text
    assert f'href="/admin/suggestions/{original.id}"' in page
    assert f'href="/admin/suggestions/{other_state.id}"' not in page
    assert "Possible matches" in page
    # Looking never links or changes anything.
    for row in (original, again, other_state):
        db_session.refresh(row)
        assert (row.duplicate_of_id, row.status) == (None, "new")


def test_marking_and_clearing_a_duplicate(client, admin, db_session):
    original = _add(db_session, title="Dark mode", kind="feature", details="d")
    again = _add(db_session, title="Dark mode", kind="feature", details="d")
    path = f"/admin/suggestions/{again.id}/duplicate"
    assert _post(client, path, duplicate_of=str(original.id)).status_code == 303
    db_session.refresh(again)
    assert (again.duplicate_of_id, again.status) == (original.id, "new")
    original_page = client.get(f"/admin/suggestions/{original.id}").text
    assert "Also asked by 1 other" in original_page
    # Already linked, so it is not offered again as a possible match.
    assert f"Mark as a duplicate of #{again.id}" not in original_page
    assert f"Marked as a duplicate of #{original.id}" in client.get(
        f"/admin/suggestions/{again.id}"
    ).text

    _post(client, path, duplicate_of="")
    db_session.refresh(again)
    assert again.duplicate_of_id is None
    assert db_session.query(Suggestion).count() == 2  # nothing deleted
    actions = [a.action for a in db_session.query(AuditLog).order_by(AuditLog.id)]
    assert actions.count(svc.AUDIT_DUPLICATE) == 2


def test_duplicate_loops_and_bad_ids_are_refused(client, admin, db_session):
    a = _add(db_session, title="A")
    b = _add(db_session, title="B")
    assert _post(
        client, f"/admin/suggestions/{a.id}/duplicate", duplicate_of=str(a.id)
    ).status_code == 303
    db_session.refresh(a)
    assert a.duplicate_of_id is None

    _post(client, f"/admin/suggestions/{b.id}/duplicate", duplicate_of=str(a.id))
    response = _post(client, f"/admin/suggestions/{a.id}/duplicate", duplicate_of=str(b.id))
    db_session.refresh(a)
    assert a.duplicate_of_id is None
    assert "already marked as a duplicate of this one" in client.get(
        response.headers["location"]
    ).text

    assert _post(
        client, f"/admin/suggestions/{a.id}/duplicate", duplicate_of="999"
    ).status_code == 422
    assert _post(
        client, f"/admin/suggestions/{a.id}/duplicate", duplicate_of="abc"
    ).status_code == 422


def test_town_suggestion_links_to_its_bulletin_town(client, admin, make_city, db_session):
    town = make_city(name="Athens", slug="athens-ga", state_or_region="GA")
    row = _add(db_session, kind="town", title="Athens", region="Georgia", university="UGA")
    page = client.get(f"/admin/suggestions/{row.id}").text
    assert "Already on Bulletin" in page and f'href="/admin/cities/{town.id}"' in page

    assert _post(
        client, f"/admin/suggestions/{row.id}/town", city_id=str(town.id)
    ).status_code == 303
    db_session.refresh(row)
    assert row.city_id == town.id
    page = client.get(f"/admin/suggestions/{row.id}").text
    assert "Added as" in page and "Linked to the town Athens" in page

    _post(client, f"/admin/suggestions/{row.id}/town", city_id="")
    db_session.refresh(row)
    assert row.city_id is None


def test_only_town_suggestions_link_to_a_town(client, admin, make_city, db_session):
    town = make_city(name="Athens", slug="athens-ga")
    bug = _add(db_session)
    assert _post(
        client, f"/admin/suggestions/{bug.id}/town", city_id=str(town.id)
    ).status_code == 422
    db_session.refresh(bug)
    assert bug.city_id is None


def test_old_notes_box_shows_as_a_note_and_in_history(client, admin, db_session):
    # Rows from before this change carry their notes in admin_notes; the
    # migration copies them into a note with no author.
    row = _add(db_session, admin_notes="Found 9 calendars")
    db_session.add(SuggestionNote(suggestion_id=row.id, body=row.admin_notes))
    db_session.commit()
    html = client.get(f"/admin/suggestions/{row.id}").text
    assert "Found 9 calendars" in html and "Earlier notes box" in html


def test_test_account_submissions_are_labelled_and_kept_apart(client, admin, db_session):
    real = _add(db_session, kind="town", title="Athens", region="GA", university="UGA")
    test = _add(
        db_session, kind="town", title="Athens", region="GA", university="UGA", is_test=True
    )
    test_page = client.get(f"/admin/suggestions/{test.id}").text
    assert "Sent from the test account" in test_page
    # A test submission is never offered as a duplicate of a real one.
    assert f'href="/admin/suggestions/{test.id}"' not in client.get(
        f"/admin/suggestions/{real.id}"
    ).text
    assert "Sent from the test account" not in client.get(
        f"/admin/suggestions/{real.id}"
    ).text
    # The Open list hides it unless test submissions are asked for.
    assert f'href="/admin/suggestions/{test.id}"' not in client.get("/admin/suggestions").text
    assert f'href="/admin/suggestions/{test.id}"' in client.get(
        "/admin/suggestions?test=1"
    ).text
