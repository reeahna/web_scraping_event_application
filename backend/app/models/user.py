from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, DateTime, String, false
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.models.base import TimestampMixin

if TYPE_CHECKING:
    from app.models.user_role import UserRole


class User(Base, TimestampMixin):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    full_name: Mapped[str | None] = mapped_column(String(255), default=None)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # Set when a sign-in provider has vouched that the address is theirs
    # (Google does; Facebook never does). Unverified accounts work normally.
    email_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    # The live-site test account (app.services.test_user). Set only by the
    # server, when someone proves they hold the TEST_USER_EMAIL inbox; no form,
    # page or API field can set or clear it. It keeps the account to the
    # Registered User role and keeps its activity out of admin queues,
    # notifications and the visitor log.
    is_test_account: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )

    user_roles: Mapped[list["UserRole"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
