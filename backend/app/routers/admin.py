from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func

from app.core.csrf import verify_csrf
from app.core.exceptions import AppError, NotFoundError
from app.core.permissions import DEFAULT_ROLES, REGISTERED_USER, SUPER_ADMINISTRATOR
from app.core.report_status import DISMISSED, RESOLVED
from app.core.templating import render
from app.dependencies import ClientIp, CorrelationId, CurrentUser, DbSession
from app.models.audit_log import AuditLog
from app.models.city import City
from app.models.city_university import CityUniversity
from app.models.event import Event
from app.models.permission import Permission
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.models.unsupported_site_report import UnsupportedSiteReport
from app.models.user import User
from app.models.user_role import UserRole
from app.models.website import Website
from app.repositories.notification import count_unread_for_user
from app.services.ai_categorization import queue_counts, scheduled_categorization_enabled
from app.services.audit import record_audit
from app.services.rbac import (
    assert_not_last_super_admin,
    can_access_admin,
    can_assign_role,
    can_manage_user,
    count_active_super_admins,
    get_effective_permissions,
    require_permission,
    user_has_permission,
)

router = APIRouter(prefix="/admin", tags=["admin"])

ViewUsers = Annotated[User, Depends(require_permission("users.view"))]
UpdateUsers = Annotated[User, Depends(require_permission("users.update"))]
ManageRoles = Annotated[User, Depends(require_permission("roles.manage"))]


# --- Dashboard (any logged-in user) ---------------------------------------------

# The dashboard splits onboarding statuses by what the reader has to DO, not by
# where they sit in the state machine. Only DETECTING is genuinely in-flight —
# every other pre-active status waits on a human (see app.core.onboarding:
# DETECTED -> APPROVED needs sites.approve, APPROVED -> ACTIVE needs
# sites.activate, DRAFT -> DETECTING needs someone to start detection). Calling
# those "in progress" told the reader the machine was working when in fact it
# was parked waiting on them.
#
# Labels name the action, not the status, and are stored in both singular and
# plural because several don't pluralize on the last word. Only non-zero rows
# render, so a healthy install shows two short lines instead of eight zeros.
BROKEN_STATES = (
    ("unsupported", "unsupported website", "unsupported websites"),
    ("failing", "website failing extraction", "websites failing extraction"),
)

WAITING_STATES = (
    ("draft", "website awaiting detection", "websites awaiting detection"),
    ("needs_review", "website awaiting pattern review", "websites awaiting pattern review"),
    ("detected", "website awaiting preview & approval", "websites awaiting preview & approval"),
    ("approved", "website awaiting activation", "websites awaiting activation"),
    ("detecting", "website currently detecting", "websites currently detecting"),
)


def _onboarding_groups(db) -> tuple[list[dict], list[dict]]:
    """Return (broken, waiting) display rows, each non-zero only.

    One GROUP BY replaces the seven separate COUNT queries this used to run.
    """
    counts = dict(
        db.query(Website.onboarding_status, func.count(Website.id))
        .group_by(Website.onboarding_status)
        .all()
    )

    def rows(states: tuple[tuple[str, str, str], ...]) -> list[dict]:
        out = []
        for status, singular, plural in states:
            count = counts.get(status, 0)
            if count:
                out.append(
                    {
                        "count": count,
                        "label": singular if count == 1 else plural,
                        "url": f"/admin/websites?onboarding_status={status}",
                    }
                )
        return out

    broken = rows(BROKEN_STATES)

    browser_required = (
        db.query(Website.id)
        .filter(Website.onboarding_status.in_(("unsupported", "needs_review")))
        .join(UnsupportedSiteReport, UnsupportedSiteReport.website_id == Website.id)
        .filter(UnsupportedSiteReport.browser_required.is_(True))
        .distinct()
        .count()
    )
    if browser_required:
        broken.append(
            {
                "count": browser_required,
                "label": "of those blocked on browser rendering",
                "url": "/admin/unsupported-reports?browser_required=true",
            }
        )

    return broken, rows(WAITING_STATES)


@router.get("", response_class=HTMLResponse)
def dashboard(request: Request, current_user: CurrentUser, db: DbSession):
    if not can_access_admin(db, current_user):
        raise AppError("Forbidden: no admin access", status_code=403)

    metrics = {
        "active_cities": db.query(City).filter(City.is_active.is_(True)).count(),
        "inactive_cities": db.query(City).filter(City.is_active.is_(False)).count(),
        # Every row, not distinct names: a school with campuses in two towns is
        # two things to cover, which is what this number is for. Matches the
        # websites and events tiles, which also count everything.
        "universities": db.query(CityUniversity).count(),
        "websites": db.query(Website).count(),
        "events": db.query(Event).count(),
    }

    broken = None
    waiting = None
    if user_has_permission(db, current_user, "sites.view"):
        broken, waiting = _onboarding_groups(db)

    unresolved_reports = None
    if user_has_permission(db, current_user, "reports.view"):
        unresolved_reports = (
            db.query(UnsupportedSiteReport)
            .filter(UnsupportedSiteReport.status.notin_((RESOLVED, DISMISSED)))
            .count()
        )

    # Only when AI labeling is switched on: otherwise every event would read
    # as "waiting" for something that will never come.
    ai_queue = None
    if scheduled_categorization_enabled():
        waiting_for_ai, ai_labeled = queue_counts(db)
        ai_queue = {"waiting": waiting_for_ai, "labeled": ai_labeled}

    unread_notifications = count_unread_for_user(db, current_user.id)

    # A tile links to its admin page only for someone allowed to open it, so
    # nobody is handed a link that ends in "Forbidden".
    tile_links = {
        key: url
        for key, permission, url in (
            ("active_cities", "cities.view", "/admin/cities?status=active"),
            ("websites", "sites.view", "/admin/websites"),
            ("events", "events.view", "/admin/events"),
        )
        if user_has_permission(db, current_user, permission)
    }

    recent_audit = None
    if user_has_permission(db, current_user, "roles.manage"):
        recent_audit = db.query(AuditLog).order_by(AuditLog.created_at.desc()).limit(10).all()

    return render(
        request,
        "admin/dashboard.html",
        {
            "current_user": current_user,
            "metrics": metrics,
            "tile_links": tile_links,
            "broken": broken,
            "waiting": waiting,
            "unresolved_reports": unresolved_reports,
            "ai_queue": ai_queue,
            "unread_notifications": unread_notifications,
            "recent_audit": recent_audit,
        },
    )


# --- Users -----------------------------------------------------------------------


@router.get("/users", response_class=HTMLResponse)
def list_users(request: Request, current_user: ViewUsers, db: DbSession):
    users = db.query(User).order_by(User.email).all()
    return render(request, "admin/users.html", {"current_user": current_user, "users": users})


@router.post("/users/{user_id}/activate")
def activate_user(
    user_id: int,
    request: Request,
    db: DbSession,
    correlation_id: CorrelationId,
    ip_address: ClientIp,
    current_user: UpdateUsers,
    csrf_token: str = Form(...),
):
    verify_csrf(request, csrf_token)
    target = db.get(User, user_id)
    if target is None:
        raise NotFoundError("User not found")
    if not can_manage_user(db, current_user, target):
        raise AppError(
            "Only a Super Administrator may activate or deactivate an Administrator "
            "or Super Administrator.",
            status_code=403,
        )

    before = {"is_active": target.is_active}
    target.is_active = True
    db.commit()
    record_audit(
        db,
        actor_id=current_user.id,
        action="user_activated",
        entity_type="user",
        entity_id=target.id,
        before=before,
        after={"is_active": True},
        correlation_id=correlation_id,
        ip_address=ip_address,
    )
    return RedirectResponse(url="/admin/users", status_code=303)


@router.post("/users/{user_id}/deactivate")
def deactivate_user(
    user_id: int,
    request: Request,
    db: DbSession,
    correlation_id: CorrelationId,
    ip_address: ClientIp,
    current_user: UpdateUsers,
    csrf_token: str = Form(...),
):
    verify_csrf(request, csrf_token)
    target = db.get(User, user_id)
    if target is None:
        raise NotFoundError("User not found")
    if not can_manage_user(db, current_user, target):
        raise AppError(
            "Only a Super Administrator may activate or deactivate an Administrator "
            "or Super Administrator.",
            status_code=403,
        )

    assert_not_last_super_admin(db, target)

    before = {"is_active": target.is_active}
    target.is_active = False
    db.commit()
    record_audit(
        db,
        actor_id=current_user.id,
        action="user_deactivated",
        entity_type="user",
        entity_id=target.id,
        before=before,
        after={"is_active": False},
        correlation_id=correlation_id,
        ip_address=ip_address,
    )
    return RedirectResponse(url="/admin/users", status_code=303)


@router.get("/users/{user_id}/effective-permissions", response_class=HTMLResponse)
def user_effective_permissions(
    user_id: int, request: Request, current_user: ManageRoles, db: DbSession
):
    target = db.get(User, user_id)
    if target is None:
        raise NotFoundError("User not found")

    permissions = sorted(get_effective_permissions(db, target))
    roles = [ur.role for ur in target.user_roles]
    all_roles = db.query(Role).filter(Role.is_active.is_(True)).order_by(Role.name).all()
    return render(
        request,
        "admin/user_permissions.html",
        {
            "current_user": current_user,
            "target": target,
            "permissions": permissions,
            "roles": roles,
            "all_roles": all_roles,
        },
    )


@router.post("/users/{user_id}/roles")
def update_user_roles(
    user_id: int,
    request: Request,
    db: DbSession,
    correlation_id: CorrelationId,
    ip_address: ClientIp,
    current_user: ManageRoles,
    role_id: int = Form(...),
    action: str = Form(...),
    csrf_token: str = Form(...),
):
    verify_csrf(request, csrf_token)
    target = db.get(User, user_id)
    if target is None:
        raise NotFoundError("User not found")
    role = db.get(Role, role_id)
    if role is None:
        raise NotFoundError("Role not found")

    existing = (
        db.query(UserRole)
        .filter(UserRole.user_id == target.id, UserRole.role_id == role.id)
        .first()
    )

    if target.is_test_account and role.name == REGISTERED_USER and action == "revoke":
        raise AppError(
            "The test account always keeps the Registered User role.", status_code=403
        )
    if action == "assign":
        if target.is_test_account and role.name != REGISTERED_USER:
            raise AppError(
                "The test account can only hold the Registered User role.",
                status_code=403,
            )
        if not role.is_active:
            raise AppError("Cannot assign a deactivated role.", status_code=409)
        if not can_assign_role(db, current_user, role):
            raise AppError(
                "Only a Super Administrator may assign Administrator or Super Administrator.",
                status_code=403,
            )
        if existing is None:
            db.add(UserRole(user_id=target.id, role_id=role.id))
            db.commit()
            record_audit(
                db,
                actor_id=current_user.id,
                action="role_assigned",
                entity_type="user",
                entity_id=target.id,
                after={"role": role.name},
                correlation_id=correlation_id,
                ip_address=ip_address,
            )
    elif action == "revoke":
        if existing is not None:
            # Revoking Administrator/Super Administrator is exactly as sensitive
            # as granting it — an ordinary roles.manage holder must not be able
            # to strip another admin's elevated access either.
            if not can_assign_role(db, current_user, role):
                raise AppError(
                    "Only a Super Administrator may revoke Administrator or Super Administrator.",
                    status_code=403,
                )
            # Only the removal of the Super Administrator assignment itself needs
            # the last-active-admin guard — revoking an unrelated role from a
            # super admin is fine.
            if role.name == SUPER_ADMINISTRATOR:
                assert_not_last_super_admin(db, target)
            db.delete(existing)
            db.commit()
            record_audit(
                db,
                actor_id=current_user.id,
                action="role_unassigned",
                entity_type="user",
                entity_id=target.id,
                before={"role": role.name},
                correlation_id=correlation_id,
                ip_address=ip_address,
            )
    else:
        raise AppError("Invalid action", status_code=400)

    return RedirectResponse(url=f"/admin/users/{target.id}/effective-permissions", status_code=303)


# --- Roles & permissions ---------------------------------------------------------


@router.get("/roles", response_class=HTMLResponse)
def list_roles(request: Request, current_user: ManageRoles, db: DbSession):
    roles = db.query(Role).order_by(Role.name).all()
    return render(request, "admin/roles.html", {"current_user": current_user, "roles": roles})


@router.post("/roles")
def create_role(
    request: Request,
    db: DbSession,
    correlation_id: CorrelationId,
    ip_address: ClientIp,
    current_user: ManageRoles,
    name: str = Form(...),
    description: str = Form(""),
    csrf_token: str = Form(...),
):
    verify_csrf(request, csrf_token)
    name = name.strip()
    if not name:
        raise AppError("Role name is required", status_code=422)
    if db.query(Role).filter(Role.name == name).first() is not None:
        raise AppError("A role with this name already exists", status_code=400)

    role = Role(name=name, description=description or None)
    db.add(role)
    db.commit()
    db.refresh(role)

    record_audit(
        db,
        actor_id=current_user.id,
        action="role_created",
        entity_type="role",
        entity_id=role.id,
        after={"name": role.name, "description": role.description},
        correlation_id=correlation_id,
        ip_address=ip_address,
    )
    return RedirectResponse(url=f"/admin/roles/{role.id}", status_code=303)


@router.get("/roles/{role_id}", response_class=HTMLResponse)
def edit_role_form(role_id: int, request: Request, current_user: ManageRoles, db: DbSession):
    role = db.get(Role, role_id)
    if role is None:
        raise NotFoundError("Role not found")

    all_permissions = db.query(Permission).order_by(Permission.code).all()
    assigned_codes = {rp.permission.code for rp in role.role_permissions}
    return render(
        request,
        "admin/role_edit.html",
        {
            "current_user": current_user,
            "role": role,
            "all_permissions": all_permissions,
            "assigned_codes": assigned_codes,
        },
    )


@router.post("/roles/{role_id}")
def update_role(
    role_id: int,
    request: Request,
    db: DbSession,
    correlation_id: CorrelationId,
    ip_address: ClientIp,
    current_user: ManageRoles,
    name: str = Form(...),
    description: str = Form(""),
    is_active: str | None = Form(None),
    permission_codes: list[str] | None = Form(None),  # noqa: B008
    csrf_token: str = Form(...),
):
    verify_csrf(request, csrf_token)
    role = db.get(Role, role_id)
    if role is None:
        raise NotFoundError("Role not found")

    before = {
        "name": role.name,
        "description": role.description,
        "is_active": role.is_active,
        "permissions": sorted(rp.permission.code for rp in role.role_permissions),
    }

    name = name.strip()
    if not name:
        raise AppError("Role name is required", status_code=422)
    # Built-in roles are matched by name throughout (ELEVATED_ROLES, the
    # last-super-admin guards), so renaming one would silently drop those
    # protections.
    if role.name in DEFAULT_ROLES and name != role.name:
        raise AppError("Built-in roles cannot be renamed", status_code=403)
    if (
        name != role.name
        and db.query(Role).filter(Role.name == name, Role.id != role.id).first() is not None
    ):
        raise AppError("A role with this name already exists", status_code=409)

    new_active = is_active is not None
    if (
        role.name == SUPER_ADMINISTRATOR
        and role.is_active
        and not new_active
        and count_active_super_admins(db) > 0
    ):
        raise AppError(
            "Cannot deactivate the Super Administrator role while any active "
            "user depends on it for admin access",
            status_code=403,
        )

    requested_codes = set(permission_codes or [])
    current_codes = {rp.permission.code for rp in role.role_permissions}
    to_add = requested_codes - current_codes
    to_remove = current_codes - requested_codes

    # Super Administrator always holds every permission; trimming it would let
    # one super admin lock all of them out of the admin area.
    if role.name == SUPER_ADMINISTRATOR and (to_add or to_remove):
        raise AppError(
            "The Super Administrator role's permissions cannot be changed", status_code=403
        )

    if to_add:
        code_to_permission = {
            p.code: p for p in db.query(Permission).filter(Permission.code.in_(to_add)).all()
        }
        unknown = sorted(to_add - code_to_permission.keys())
        if unknown:
            raise AppError(f"Unknown permission: {', '.join(unknown)}", status_code=422)

    role.name = name
    role.description = description or None
    role.is_active = new_active

    if to_add:
        for code in to_add:
            db.add(RolePermission(role_id=role.id, permission_id=code_to_permission[code].id))
    if to_remove:
        for rp in list(role.role_permissions):
            if rp.permission.code in to_remove:
                db.delete(rp)

    db.commit()
    db.refresh(role)

    after = {
        "name": role.name,
        "description": role.description,
        "is_active": role.is_active,
        "permissions": sorted(rp.permission.code for rp in role.role_permissions),
    }

    record_audit(
        db,
        actor_id=current_user.id,
        action="role_updated",
        entity_type="role",
        entity_id=role.id,
        before=before,
        after=after,
        correlation_id=correlation_id,
        ip_address=ip_address,
    )
    for code in sorted(to_add):
        record_audit(
            db,
            actor_id=current_user.id,
            action="permission_assigned",
            entity_type="role",
            entity_id=role.id,
            after={"permission": code},
            correlation_id=correlation_id,
            ip_address=ip_address,
        )
    for code in sorted(to_remove):
        record_audit(
            db,
            actor_id=current_user.id,
            action="permission_removed",
            entity_type="role",
            entity_id=role.id,
            before={"permission": code},
            correlation_id=correlation_id,
            ip_address=ip_address,
        )

    return RedirectResponse(url=f"/admin/roles/{role.id}", status_code=303)


# --- Audit log ---------------------------------------------------------------------


@router.get("/audit", response_class=HTMLResponse)
def list_audit_log(request: Request, current_user: ManageRoles, db: DbSession):
    entries = db.query(AuditLog).order_by(AuditLog.created_at.desc()).limit(200).all()
    return render(request, "admin/audit.html", {"current_user": current_user, "entries": entries})
