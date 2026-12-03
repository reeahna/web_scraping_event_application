"""OAuth login orchestration (Phase 14).

Turns a provider round-trip into a local user, enforcing the security rules the
spec requires: server-side `state` validation (one-time, expiring), OIDC nonce
carried through, disabled-user enforcement, duplicate-identity protection (via
the unique (provider, subject) constraint), safe account linking (only on a
provider-verified email), unverified-email handling (never links to an existing
account), and a local-only redirect allowlist. Session-fixation prevention is
inherent: the caller issues a brand-new session token on success.
"""

from __future__ import annotations

import logging
import re
import secrets
from datetime import UTC, datetime
from urllib.parse import unquote, urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.email import normalize_email
from app.core.permissions import REGISTERED_USER, SUPER_ADMINISTRATOR
from app.models.external_identity import ExternalIdentity, OAuthLoginState
from app.models.role import Role
from app.models.user import User
from app.models.user_role import UserRole
from app.repositories.user import create_user, get_user_by_email
from app.services.audit import record_audit
from app.services.oauth import (
    ExternalIdentityInfo,
    OAuthProvider,
    ProviderError,
    build_provider,
    enabled_provider_names,
    is_provider_enabled,
)

STATE_TTL_SECONDS = 600

logger = logging.getLogger("app.oauth")


def is_enabled(settings, provider_name: str) -> bool:
    return is_provider_enabled(settings, provider_name)


def enabled_providers(settings) -> list[str]:
    return enabled_provider_names(settings)


class OAuthError(Exception):
    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(message or code)
        self.code = code


def safe_next(next_url: str | None) -> str:
    """Where to send someone after sign-in: `next_url` when it is a path on
    this site, otherwise "/". Never an absolute URL, another scheme, or a
    protocol-relative `//host`, including the disguised forms browsers still
    treat as one (`/\\host`, `/%2f%2fhost`), so a crafted link cannot bounce a
    freshly signed-in person to another site."""
    return next_url if _is_safe_next(next_url) else "/"


# OAuthLoginState.next_url's column size; a longer address could not be stored.
_MAX_NEXT_LENGTH = 500


def _is_safe_next(next_url: str | None) -> bool:
    if not next_url or len(next_url) > _MAX_NEXT_LENGTH:
        return False
    if any(ord(char) < 32 or ord(char) == 127 for char in next_url):
        return False
    if not next_url.startswith("/") or next_url.startswith("//"):
        return False
    if "\\" in next_url or re.search(r"%(?![0-9A-Fa-f]{2})", next_url):
        return False
    try:
        parsed = urlsplit(next_url)
        decoded_path = unquote(parsed.path)
    except (UnicodeError, ValueError):
        return False
    return (
        not parsed.scheme
        and not parsed.netloc
        and not parsed.fragment
        and decoded_path.startswith("/")
        and not decoded_path.startswith("//")
        and "\\" not in decoded_path
    )


def _redirect_uri(settings, provider_name: str) -> str:
    base = (
        getattr(settings, "oauth_redirect_base_url", None) or settings.public_base_url
    ).rstrip("/")
    return f"{base}/auth/oauth/{provider_name}/callback"


def start_login(
    db: Session,
    settings,
    provider_name: str,
    *,
    next_url: str | None = None,
    provider: OAuthProvider | None = None,
    now: datetime | None = None,
) -> str:
    now = now or datetime.now(UTC)
    provider = provider or build_provider(settings, provider_name)
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(16)
    db.add(
        OAuthLoginState(
            state=state, provider=provider_name, nonce=nonce,
            next_url=safe_next(next_url), created_at=now,
        )
    )
    db.commit()
    return provider.authorization_url(
        state=state, nonce=nonce, redirect_uri=_redirect_uri(settings, provider_name)
    )


def _consume_state(db: Session, provider_name: str, state: str, now: datetime) -> OAuthLoginState:
    record = db.scalar(select(OAuthLoginState).where(OAuthLoginState.state == state))
    if record is None or record.provider != provider_name:
        raise OAuthError("invalid_state", "OAuth state is missing or does not match.")
    created = record.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    expired = (now - created).total_seconds() > STATE_TTL_SECONDS
    # One-time use: always delete, even when expired.
    next_url = record.next_url
    nonce = record.nonce
    db.delete(record)
    db.commit()
    if expired:
        raise OAuthError("expired_state", "OAuth state has expired; please try again.")
    # Return a lightweight snapshot (the row is now gone).
    snapshot = OAuthLoginState(state=state, provider=provider_name, nonce=nonce, next_url=next_url)
    return snapshot


def complete_login(
    db: Session,
    settings,
    provider_name: str,
    *,
    code: str,
    state: str,
    provider: OAuthProvider | None = None,
    now: datetime | None = None,
) -> tuple[User, str]:
    now = now or datetime.now(UTC)
    snapshot = _consume_state(db, provider_name, state, now)
    provider = provider or build_provider(settings, provider_name)
    try:
        info = provider.fetch_identity(
            code=code, state=state, nonce=snapshot.nonce,
            redirect_uri=_redirect_uri(settings, provider_name),
        )
    except ProviderError as exc:
        logger.warning("OAuth sign-in via %s failed: %s", provider_name, exc)
        raise OAuthError("provider_error", str(exc)) from exc
    user = _resolve_user(db, info, now, settings)
    _grant_superadmin_if_named(db, user, info, settings)
    return user, safe_next(snapshot.next_url)


def _is_named_superadmin(info: ExternalIdentityInfo, settings) -> bool:
    """The sign-in is for SUPERADMIN_EMAIL AND the provider vouches the person
    owns that address. Without the second half, anyone could open a Facebook
    account under the address (Facebook asserts no verification) and become
    an administrator."""
    configured = getattr(settings, "superadmin_email", None)
    return bool(
        configured
        and info.email
        and info.email_verified
        and normalize_email(info.email) == normalize_email(configured)
    )


def _grant_superadmin_if_named(
    db: Session, user: User, info: ExternalIdentityInfo, settings
) -> None:
    if not _is_named_superadmin(info, settings):
        return
    grant_superadmin(db, user, detail="Signed in with the verified SUPERADMIN_EMAIL address.")


def grant_superadmin(db: Session, user: User, *, detail: str) -> None:
    """Give `user` the Super Administrator role (once), audited. Callers decide
    that the person has proved they own SUPERADMIN_EMAIL. Never the test
    account, which must stay an ordinary Registered User."""
    if user.is_test_account:
        return
    role = db.scalar(select(Role).where(Role.name == SUPER_ADMINISTRATOR))
    if role is None:
        return
    already = db.scalar(
        select(UserRole).where(UserRole.user_id == user.id, UserRole.role_id == role.id)
    )
    if already is None:
        db.add(UserRole(user_id=user.id, role_id=role.id))
        record_audit(
            db,
            actor_id=None,
            action="superadmin_granted_by_configuration",
            entity_type="user",
            entity_id=user.id,
            detail=detail,
        )
        db.commit()


def _fit_name(name: str | None) -> str | None:
    """A provider's display name as it can be stored: no control characters
    and at most 255 characters (the column size). A provider can send any
    profile name, and an overlong one would otherwise block sign-in."""
    if not name:
        return None
    cleaned = "".join(char for char in name if char.isprintable()).strip()
    return cleaned[:255] or None


def _apply_identity_fields(identity: ExternalIdentity, info: ExternalIdentityInfo, now) -> None:
    identity.email = info.email
    identity.email_verified = info.email_verified
    identity.display_name = _fit_name(info.display_name)
    identity.avatar_url = info.avatar_url
    identity.last_login_at = now


def _note_verified_email(user: User, info: ExternalIdentityInfo, now: datetime) -> None:
    """A provider that has verified this very address vouches for it, so the
    account needs no separate confirmation email."""
    if (
        info.email_verified
        and info.email
        and normalize_email(info.email) == user.email
        and user.email_verified_at is None
    ):
        user.email_verified_at = now


def _resolve_user(
    db: Session, info: ExternalIdentityInfo, now: datetime, settings=None
) -> User:
    identity = db.scalar(
        select(ExternalIdentity).where(
            ExternalIdentity.provider == info.provider,
            ExternalIdentity.subject == info.subject,
        )
    )
    if identity is not None:
        user = db.get(User, identity.user_id)
        if user is None or not user.is_active:
            raise OAuthError("account_disabled", "This account is disabled.")
        _apply_identity_fields(identity, info, now)
        _note_verified_email(user, info, now)
        db.commit()
        return user

    email_norm = normalize_email(info.email) if info.email else None
    if not email_norm:
        # No email at all — we cannot key a local account.
        raise OAuthError("email_required", "The provider did not supply an email address.")

    existing = get_user_by_email(db, email_norm)
    if existing is not None:
        # Safe account linking: only on a provider-VERIFIED email. An
        # unverified email must never take over an existing account.
        if not info.email_verified:
            raise OAuthError(
                "email_unverified_conflict",
                "That email already has an account. Sign in and link it from your account.",
            )
        if not existing.is_active:
            raise OAuthError("account_disabled", "This account is disabled.")
        return _link_identity(db, existing, info, now)

    # New account for a brand-new external identity, unless new accounts are
    # switched off (the configured superadmin can always get in).
    if (
        settings is not None
        and not getattr(settings, "registration_enabled", True)
        and not _is_named_superadmin(info, settings)
    ):
        raise OAuthError("registration_closed", "New accounts are not being accepted.")
    user = create_user(db, email=email_norm, full_name=_fit_name(info.display_name))
    role = db.scalar(select(Role).where(Role.name == REGISTERED_USER, Role.is_active.is_(True)))
    if role is not None:
        db.add(UserRole(user_id=user.id, role_id=role.id))
    _link_identity(db, user, info, now, commit=False)
    db.commit()
    db.refresh(user)
    return user


def evict_unverified_identities(db: Session, user: User) -> None:
    """When a provider that has verified the address joins an account, unlink
    any sign-in on it that never proved the address. Otherwise someone could
    open, say, a Facebook account under another person's email, sign in here
    first, and keep a way into the account once its real owner (and, for
    SUPERADMIN_EMAIL, its admin role) arrives."""
    stale = db.scalars(
        select(ExternalIdentity).where(
            ExternalIdentity.user_id == user.id,
            ExternalIdentity.email_verified.is_(False),
        )
    ).all()
    for identity in stale:
        record_audit(
            db,
            actor_id=None,
            action="unverified_sign_in_unlinked",
            entity_type="user",
            entity_id=user.id,
            detail=f"{identity.provider} sign-in removed: its email was never verified",
        )
        db.delete(identity)


def _link_identity(
    db: Session, user: User, info: ExternalIdentityInfo, now: datetime, *, commit: bool = True
) -> User:
    identity = ExternalIdentity(
        user_id=user.id, provider=info.provider, subject=info.subject,
    )
    _apply_identity_fields(identity, info, now)
    _note_verified_email(user, info, now)
    if info.email_verified:
        evict_unverified_identities(db, user)
    db.add(identity)
    if commit:
        db.commit()
    return user
