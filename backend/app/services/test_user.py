"""The test account: an ordinary Registered User for trying the real site
while signed in, without touching real people's data.

TEST_USER_EMAIL names it. On the live site its holder signs in with an email
code (app.services.email_sign_in), which proves they hold that inbox; only
then does the server mark the account as the test account
(User.is_test_account). In development or staging the "Sign in as the test
user" button (TEST_LOGIN_ENABLED, refused in production by the settings) signs
in to the same kind of account for an .invalid address that has no inbox.

What the flag does:
- `admit_test_account` runs on every sign-in (app.routers.oauth.finish_sign_in)
  and keeps the account to email-code sign-in and to the Registered User role.
- Its suggestions and bug reports are stored like anyone's but marked
  `is_test`, send no admin notification, and are hidden from the admin list
  unless "Show test submissions" is ticked (app.services.suggestions).
- Its page views are left out of the visitor log (app.services.site_visits).
- It can reset itself from /account (`reset_test_account`).
Security events (sign-in history, the audit log) are always recorded.
"""

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.email import normalize_email
from app.core.exceptions import AppError
from app.core.permissions import REGISTERED_USER
from app.models.notification import Notification
from app.models.role import Role
from app.models.suggestion import Suggestion
from app.models.user import User
from app.models.user_engagement import AlertDelivery, AlertPreference, SavedEvent, UserFollow
from app.models.user_role import UserRole
from app.models.user_session import UserSession
from app.repositories.user import create_user, get_user_by_email
from app.services.audit import record_audit

TEST_USER_NAME = "Test User"

# The sign-in methods that may open the test account. An email code proves
# the person holds the inbox; "test" is the development button, which the
# settings refuse in production. Social providers never open it.
TEST_ACCOUNT_SIGN_IN_METHODS = frozenset({"email_code", "test"})

# What a reset clears, in the words shown on the confirmation page.
RESET_CLEARS = (
    "Saved events",
    "Followed towns, categories and sources",
    "Alert settings and the alerts inbox",
    "Suggestions and bug reports sent from this account",
    "Every other signed-in session (this one stays signed in)",
)
RESET_KEEPS = (
    "The account itself, its email address and display name",
    "Its test-account status and Registered User role",
    "Its sign-in history and the audit log",
)


def is_test_address(settings, email: str | None) -> bool:
    configured = getattr(settings, "test_user_email", None)
    return bool(configured and email) and normalize_email(configured) == normalize_email(email)


def _role_names(db: Session, user: User) -> set[str]:
    return set(
        db.scalars(
            select(Role.name).join(UserRole, UserRole.role_id == Role.id).where(
                UserRole.user_id == user.id
            )
        )
    )


def holds_only_registered_user(db: Session, user: User) -> bool:
    return _role_names(db, user) <= {REGISTERED_USER}


def admit_test_account(db: Session, settings, user: User, method: str) -> None:
    """Checked on every sign-in, before a session is created. Does nothing for
    ordinary accounts. For the test address or a flagged account: refuses any
    method but an email code (or the development button), refuses an account
    holding any role but Registered User, and marks the account as the test
    account once its holder has proved they hold the inbox."""
    matches = is_test_address(settings, user.email)
    if not (matches or user.is_test_account):
        return
    if method not in TEST_ACCOUNT_SIGN_IN_METHODS:
        raise AppError(
            "This is the test account. Sign in to it with a code sent by email.",
            status_code=403,
        )
    if not holds_only_registered_user(db, user):
        # Credentials for the test account are shared by design, so it must
        # never open anything beyond what an ordinary visitor can reach.
        raise AppError(
            "The test account may only hold the Registered User role.", status_code=403
        )
    if matches and not user.is_test_account:
        user.is_test_account = True
        db.commit()
        record_audit(
            db,
            actor_id=None,
            action="test_account_marked",
            entity_type="user",
            entity_id=user.id,
            detail=f"Marked as the test account after a verified {method} sign-in.",
        )


def ensure_test_user(db: Session, email: str) -> User:
    """The development button's account for `email`, created (with the
    Registered User role) if it does not exist yet, and re-enabled if an
    admin disabled it. `admit_test_account` marks it on sign-in."""
    user = get_user_by_email(db, email)
    if user is None:
        user = create_user(db, email=email, full_name=TEST_USER_NAME)
        role = db.scalar(
            select(Role).where(Role.name == REGISTERED_USER, Role.is_active.is_(True))
        )
        if role is not None:
            db.add(UserRole(user_id=user.id, role_id=role.id))
    elif not user.is_active:
        user.is_active = True
    db.commit()
    db.refresh(user)
    return user


def reset_test_account(
    db: Session,
    user: User,
    *,
    keep_session_id: str | None,
    correlation_id: str | None = None,
    ip_address: str | None = None,
) -> dict[str, int]:
    """Clear the test account's own data and other sessions, keeping the
    account, its flag and role, and its sign-in and audit history. Refuses
    (403) any account that is not the test account. Returns the counts."""
    if not user.is_test_account:
        raise AppError("Only the test account can be reset.", status_code=403)
    uid = user.id

    def _delete(model, *where) -> int:
        return db.execute(
            delete(model).where(*where).execution_options(synchronize_session=False)
        ).rowcount or 0

    sessions = [UserSession.user_id == uid]
    if keep_session_id:
        sessions.append(UserSession.id != keep_session_id)
    counts = {
        "saved_events": _delete(SavedEvent, SavedEvent.user_id == uid),
        "follows": _delete(UserFollow, UserFollow.user_id == uid),
        "alert_settings": _delete(AlertPreference, AlertPreference.user_id == uid),
        "alert_deliveries": _delete(AlertDelivery, AlertDelivery.user_id == uid),
        "inbox": _delete(Notification, Notification.recipient_user_id == uid),
        "submissions": _delete(
            Suggestion, Suggestion.user_id == uid, Suggestion.is_test.is_(True)
        ),
        "other_sessions": _delete(UserSession, *sessions),
    }
    db.commit()
    record_audit(
        db,
        actor_id=uid,
        action="test_account_reset",
        entity_type="user",
        entity_id=uid,
        after=counts,
        correlation_id=correlation_id,
        ip_address=ip_address,
    )
    return counts
