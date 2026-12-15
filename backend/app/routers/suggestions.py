from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.config import get_settings
from app.core.csrf import verify_csrf
from app.core.exceptions import AppError, NotFoundError
from app.core.flash import set_flash
from app.core.forms import OptionalText
from app.core.templating import render
from app.dependencies import (
    ClientIp,
    CorrelationId,
    DbSession,
    OptionalCurrentUser,
)
from app.models.city import City
from app.models.suggestion import Suggestion
from app.models.user import User
from app.services import suggestions as svc
from app.services.audit import record_audit
from app.services.client_ip import trusted_client_ip
from app.services.rbac import require_permission, user_has_permission

router = APIRouter(tags=["suggestions"])

ViewSuggestions = Annotated[User, Depends(require_permission("reports.view"))]
ManageSuggestions = Annotated[User, Depends(require_permission("reports.manage"))]

ADMIN_PER_PAGE = 25

_FEEDBACK_THANKS = {
    svc.KIND_FEATURE: "Thanks! Your idea has been sent to the team.",
    svc.KIND_BUG: "Thanks for letting us know! Your report has been sent to the team.",
}


def _render_suggest(
    request: Request,
    current_user: User | None,
    db: DbSession,
    *,
    form: svc.SuggestionInput,
    status_code: int = 200,
) -> HTMLResponse:
    return render(
        request,
        "suggest.html",
        {
            "current_user": current_user,
            "form": form,
            "errors": form.errors,
            "mine": svc.list_for_user(db, current_user.id) if current_user else [],
            "statuses": svc.SUGGESTION_STATUSES,
            "status_label": svc.status_label,
            "honeypot_field": HONEYPOT_FIELD,
            "limits": {
                "title": svc.TITLE_MAX,
                "region": svc.REGION_MAX,
                "university": svc.UNIVERSITY_MAX,
                "details": svc.DETAILS_MAX,
                "email": svc.EMAIL_MAX,
                "url": svc.URL_MAX,
            },
        },
        status_code=status_code,
    )


# The hidden "website" field on /feedback and /suggest. People never see or
# fill it; form bots that fill every field do, and their message is dropped.
# (A town's real events website is sent as "source_url".)
HONEYPOT_FIELD = "website"

_LIMIT_MESSAGE = "You've sent a lot of suggestions today. Thank you! Please try again tomorrow."


def _render_feedback(
    request: Request,
    current_user: User | None,
    db: DbSession,
    *,
    form: svc.SuggestionInput,
    status_code: int = 200,
) -> HTMLResponse:
    return render(
        request,
        "feedback.html",
        {
            "current_user": current_user,
            "form": form,
            "errors": form.errors,
            "mine": (
                svc.list_for_user(db, current_user.id, kinds=svc.FEEDBACK_KINDS)
                if current_user
                else []
            ),
            "status_label": svc.status_label,
            "kind_labels": svc.KIND_LABELS,
            "honeypot_field": HONEYPOT_FIELD,
            "limits": {
                "title": svc.TITLE_MAX,
                "details": svc.DETAILS_MAX,
                "expected": svc.EXPECTED_MAX,
                "email": svc.EMAIL_MAX,
                "url": svc.URL_MAX,
            },
        },
        status_code=status_code,
    )


@router.get("/suggest", response_class=HTMLResponse)
def suggest_page(
    request: Request,
    current_user: OptionalCurrentUser,
    db: DbSession,
    kind: OptionalText = None,
):
    # Feature ideas now live on the "New features / bug fixes" page.
    if kind == svc.KIND_FEATURE:
        return RedirectResponse(url="/feedback?kind=feature", status_code=303)
    form = svc.SuggestionInput(kind=svc.KIND_TOWN)
    return _render_suggest(request, current_user, db, form=form)


@router.post("/suggest", response_class=HTMLResponse)
def submit_suggestion(
    request: Request,
    current_user: OptionalCurrentUser,
    db: DbSession,
    correlation_id: CorrelationId,
    kind: str = Form(svc.KIND_TOWN),
    title: str = Form(""),
    region: str = Form(""),
    university: str = Form(""),
    details: str = Form(""),
    source_url: str = Form(""),
    contact_email: str = Form(""),
    website: str = Form(""),  # the honeypot, see HONEYPOT_FIELD
    csrf_token: str = Form(...),
):
    verify_csrf(request, csrf_token)
    # Feature ideas and bug reports are sent from /feedback; anything that
    # still arrives here without an account is treated as a town.
    if current_user is None:
        kind = svc.KIND_TOWN
    if website:
        # Same answer a person gets; nothing is saved or sent to the team.
        thanks = RedirectResponse(url="/suggest?kind=town", status_code=303)
        town = " ".join(title.split())[: svc.TITLE_MAX] or "that town"
        set_flash(thanks, f"Thanks! We'll look into adding {town}.")
        return thanks
    form = svc.parse_suggestion(
        kind=kind,
        title=title,
        region=region,
        university=university,
        details=details,
        source_url=source_url,
        contact_email="" if current_user else contact_email,
    )
    if not form.is_valid:
        return _render_suggest(request, current_user, db, form=form, status_code=422)
    try:
        svc.create_suggestion(
            db,
            current_user,
            form,
            correlation_id=correlation_id,
            address=None if current_user else trusted_client_ip(request),
        )
    except svc.SuggestionLimitError:
        form.errors["form"] = _LIMIT_MESSAGE
        return _render_suggest(request, current_user, db, form=form, status_code=429)
    if form.kind == svc.KIND_TOWN:
        response = RedirectResponse(url="/suggest?kind=town", status_code=303)
        set_flash(response, f"Thanks! We'll look into adding {form.title}.")
    else:
        response = RedirectResponse(url=f"/feedback?kind={form.kind}", status_code=303)
        set_flash(response, _FEEDBACK_THANKS[form.kind])
    return response


@router.get("/feedback", response_class=HTMLResponse)
def feedback_page(
    request: Request, current_user: OptionalCurrentUser, db: DbSession, kind: OptionalText = None
):
    form = svc.SuggestionInput(
        kind=kind if kind in svc.FEEDBACK_KINDS else svc.KIND_FEATURE
    )
    return _render_feedback(request, current_user, db, form=form)


@router.post("/feedback", response_class=HTMLResponse)
def submit_feedback(
    request: Request,
    current_user: OptionalCurrentUser,
    db: DbSession,
    correlation_id: CorrelationId,
    kind: str = Form(svc.KIND_FEATURE),
    title: str = Form(""),
    details: str = Form(""),
    page_url: str = Form(""),
    expected: str = Form(""),
    contact_email: str = Form(""),
    website: str = Form(""),  # the honeypot, see HONEYPOT_FIELD
    csrf_token: str = Form(...),
):
    verify_csrf(request, csrf_token)
    # Only features and bugs are sent from here; anything else is a feature.
    kind = kind if kind in svc.FEEDBACK_KINDS else svc.KIND_FEATURE
    thanks = RedirectResponse(url=f"/feedback?kind={kind}", status_code=303)
    set_flash(thanks, _FEEDBACK_THANKS[kind])

    # A bot that filled the hidden field gets the same thanks a person does,
    # so it learns nothing, and nothing is saved or sent to the team.
    if website:
        return thanks

    form = svc.parse_suggestion(
        kind=kind,
        title=title,
        region="",
        university="",
        details=details,
        page_url=page_url,
        expected=expected,
        site_url=get_settings().public_base_url,
        # A signed-in visitor already has an address on their account.
        contact_email="" if current_user else contact_email,
    )
    if not form.is_valid:
        return _render_feedback(request, current_user, db, form=form, status_code=422)

    try:
        svc.create_suggestion(
            db,
            current_user,
            form,
            correlation_id=correlation_id,
            address=None if current_user else trusted_client_ip(request),
        )
    except svc.SuggestionLimitError:
        form.errors["form"] = _LIMIT_MESSAGE
        return _render_feedback(request, current_user, db, form=form, status_code=429)
    return thanks


@router.get("/admin/suggestions", response_class=HTMLResponse)
def admin_suggestions(
    request: Request,
    current_user: ViewSuggestions,
    db: DbSession,
    kind: OptionalText = None,
    status: OptionalText = None,
    test: OptionalText = None,
    page: int = 1,
):
    # Open (New, Needs more info, Planned) unless another filter is chosen.
    if status not in svc.SUGGESTION_STATUSES and status != svc.STATUS_FILTER_ALL:
        status = svc.STATUS_FILTER_OPEN
    show_test = test == "1"
    rows, total = svc.list_suggestions(
        db, kind=kind, status=status, include_test=show_test, page=page,
        per_page=ADMIN_PER_PAGE,
    )
    return render(
        request,
        "admin/suggestions/list.html",
        {
            "current_user": current_user,
            "suggestions": rows,
            "total": total,
            "page": max(page, 1),
            "per_page": ADMIN_PER_PAGE,
            "kind": kind if kind in svc.SUGGESTION_KINDS else "",
            "status": status,
            "statuses": svc.SUGGESTION_STATUSES,
            "kind_labels": svc.KIND_LABELS,
            "status_label": svc.status_label,
            "show_test": show_test,
            "base_url": (
                f"/admin/suggestions?kind={kind or ''}&status={status}"
                + ("&test=1" if show_test else "")
            ),
            "can_manage": user_has_permission(db, current_user, "reports.manage"),
        },
    )


def _get_suggestion(db: DbSession, suggestion_id: int) -> Suggestion:
    suggestion = db.get(Suggestion, suggestion_id)
    if suggestion is None:
        raise NotFoundError("Suggestion not found")
    return suggestion


def _back_to(back: str, fallback: str) -> str:
    # Only ever a path in the suggestions admin.
    return back if back.startswith("/admin/suggestions") and "//" not in back else fallback


def _optional_id(value: str, what: str) -> int | None:
    value = (value or "").strip().lstrip("#")
    if not value:
        return None
    if not value.isdigit():
        raise AppError(f"Enter the {what} number, like 12.", status_code=422)
    return int(value)


@router.get("/admin/suggestions/{suggestion_id}", response_class=HTMLResponse)
def admin_suggestion_detail(
    suggestion_id: int, request: Request, current_user: ViewSuggestions, db: DbSession
):
    suggestion = _get_suggestion(db, suggestion_id)
    repeated_by = svc.repeated_by(db, suggestion)
    already_linked = {suggestion.duplicate_of_id, *(other.id for other in repeated_by)}
    return render(
        request,
        "admin/suggestions/detail.html",
        {
            "current_user": current_user,
            "s": suggestion,
            "notes": suggestion.notes,
            "history": svc.history(db, suggestion),
            "possible_duplicates": [
                other
                for other in svc.possible_duplicates(db, suggestion)
                if other.id not in already_linked
            ],
            "repeated_by": repeated_by,
            "matching_towns": [
                town
                for town in svc.matching_towns(db, suggestion)
                if town.id != suggestion.city_id
            ],
            "statuses": svc.SUGGESTION_STATUSES,
            "kind_labels": svc.KIND_LABELS,
            "status_label": svc.status_label,
            "notes_max": svc.NOTES_MAX,
            "public_reply_max": svc.PUBLIC_REPLY_MAX,
            "is_town": suggestion.kind == svc.KIND_TOWN,
            "can_manage": user_has_permission(db, current_user, "reports.manage"),
        },
    )


@router.post("/admin/suggestions/{suggestion_id}")
def admin_update_suggestion(
    suggestion_id: int,
    request: Request,
    db: DbSession,
    correlation_id: CorrelationId,
    ip_address: ClientIp,
    current_user: ManageSuggestions,
    status: str = Form(...),
    back: str = Form(""),
    csrf_token: str = Form(...),
):
    """Change the status, from the list or the suggestion's own page."""
    verify_csrf(request, csrf_token)
    suggestion = _get_suggestion(db, suggestion_id)
    if status not in svc.SUGGESTION_STATUSES:
        raise AppError("Choose a valid status.", status_code=422)
    before = {"status": suggestion.status}
    svc.set_status(db, suggestion, status)
    record_audit(
        db,
        actor_id=current_user.id,
        action=svc.AUDIT_STATUS,
        entity_type="suggestion",
        entity_id=suggestion.id,
        before=before,
        after={"status": suggestion.status},
        correlation_id=correlation_id,
        ip_address=ip_address,
    )
    response = RedirectResponse(url=_back_to(back, "/admin/suggestions"), status_code=303)
    set_flash(response, "Suggestion updated.")
    return response


@router.post("/admin/suggestions/{suggestion_id}/notes")
def admin_add_suggestion_note(
    suggestion_id: int,
    request: Request,
    db: DbSession,
    correlation_id: CorrelationId,
    ip_address: ClientIp,
    current_user: ManageSuggestions,
    body: str = Form(""),
    csrf_token: str = Form(...),
):
    verify_csrf(request, csrf_token)
    suggestion = _get_suggestion(db, suggestion_id)
    page = f"/admin/suggestions/{suggestion.id}"
    try:
        note = svc.add_note(db, suggestion, current_user, body)
    except svc.ReviewError as exc:
        response = RedirectResponse(url=page, status_code=303)
        set_flash(response, str(exc), category="error")
        return response
    # The note's words stay on the suggestion page; the audit log only
    # records that one was added.
    record_audit(
        db,
        actor_id=current_user.id,
        action=svc.AUDIT_NOTE,
        entity_type="suggestion",
        entity_id=suggestion.id,
        after={"note_id": note.id},
        correlation_id=correlation_id,
        ip_address=ip_address,
    )
    response = RedirectResponse(url=page, status_code=303)
    set_flash(response, "Note added.")
    return response


@router.post("/admin/suggestions/{suggestion_id}/duplicate")
def admin_set_suggestion_duplicate(
    suggestion_id: int,
    request: Request,
    db: DbSession,
    correlation_id: CorrelationId,
    ip_address: ClientIp,
    current_user: ManageSuggestions,
    duplicate_of: str = Form(""),
    csrf_token: str = Form(...),
):
    """Mark this suggestion as repeating another, or clear the mark. Never
    changes either suggestion's status or deletes anything."""
    verify_csrf(request, csrf_token)
    suggestion = _get_suggestion(db, suggestion_id)
    page = f"/admin/suggestions/{suggestion.id}"
    original_id = _optional_id(duplicate_of, "suggestion")
    original = None
    if original_id is not None:
        original = db.get(Suggestion, original_id)
        if original is None:
            raise AppError(f"There is no suggestion #{original_id}.", status_code=422)
    before = {"duplicate_of_id": suggestion.duplicate_of_id}
    try:
        svc.set_duplicate(db, suggestion, original)
    except svc.ReviewError as exc:
        response = RedirectResponse(url=page, status_code=303)
        set_flash(response, str(exc), category="error")
        return response
    record_audit(
        db,
        actor_id=current_user.id,
        action=svc.AUDIT_DUPLICATE,
        entity_type="suggestion",
        entity_id=suggestion.id,
        before=before,
        after={"duplicate_of_id": suggestion.duplicate_of_id},
        correlation_id=correlation_id,
        ip_address=ip_address,
    )
    response = RedirectResponse(url=page, status_code=303)
    set_flash(
        response,
        f"Marked as a duplicate of #{original.id}." if original else "Duplicate mark cleared.",
    )
    return response


@router.post("/admin/suggestions/{suggestion_id}/town")
def admin_link_suggestion_town(
    suggestion_id: int,
    request: Request,
    db: DbSession,
    correlation_id: CorrelationId,
    ip_address: ClientIp,
    current_user: ManageSuggestions,
    city_id: str = Form(""),
    csrf_token: str = Form(...),
):
    """Record which Bulletin town a town suggestion became, or clear it. The
    town itself is added through the usual onboarding, never from here."""
    verify_csrf(request, csrf_token)
    suggestion = _get_suggestion(db, suggestion_id)
    page = f"/admin/suggestions/{suggestion.id}"
    town_id = _optional_id(city_id, "town")
    town = None
    if town_id is not None:
        town = db.get(City, town_id)
        if town is None:
            raise AppError(f"There is no town #{town_id}.", status_code=422)
    before = {"city_id": suggestion.city_id}
    try:
        svc.link_city(db, suggestion, town)
    except svc.ReviewError as exc:
        raise AppError(str(exc), status_code=422) from exc
    record_audit(
        db,
        actor_id=current_user.id,
        action=svc.AUDIT_TOWN,
        entity_type="suggestion",
        entity_id=suggestion.id,
        before=before,
        after={"city_id": suggestion.city_id},
        correlation_id=correlation_id,
        ip_address=ip_address,
    )
    response = RedirectResponse(url=page, status_code=303)
    set_flash(response, f"Linked to {town.name}." if town else "Town link cleared.")
    return response


@router.post("/admin/suggestions/{suggestion_id}/reply")
def admin_set_suggestion_public_reply(
    suggestion_id: int,
    request: Request,
    db: DbSession,
    correlation_id: CorrelationId,
    ip_address: ClientIp,
    current_user: ManageSuggestions,
    public_reply: str = Form(""),
    csrf_token: str = Form(...),
):
    """Write, change or (empty) remove the response the sender sees beside
    the status of their suggestion. Nothing is emailed."""
    verify_csrf(request, csrf_token)
    suggestion = _get_suggestion(db, suggestion_id)
    page = f"/admin/suggestions/{suggestion.id}"
    had_reply = bool(suggestion.public_reply)
    try:
        svc.set_public_reply(db, suggestion, public_reply)
    except svc.ReviewError as exc:
        response = RedirectResponse(url=page, status_code=303)
        set_flash(response, str(exc), category="error")
        return response
    record_audit(
        db,
        actor_id=current_user.id,
        action=svc.AUDIT_PUBLIC_REPLY,
        entity_type="suggestion",
        entity_id=suggestion.id,
        before={"public_reply": had_reply},
        after={"public_reply": bool(suggestion.public_reply)},
        correlation_id=correlation_id,
        ip_address=ip_address,
    )
    response = RedirectResponse(url=page, status_code=303)
    set_flash(
        response,
        "Public response saved. No email was sent."
        if suggestion.public_reply
        else "Public response removed.",
    )
    return response
