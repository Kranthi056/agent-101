"""Authentication and controlled first-run / post-expiry administrator recovery service."""

from __future__ import annotations

import hmac

from flask import current_app

from app.extensions import db
from app.models.user import ADMIN_ROLES, User, UserRole
from app.services.retention_service import (
    is_record_accessible,
    purge_if_any_expired,
    stamp_retention_fields,
)
from app.utils.time_utils import utc_now


def has_valid_admin() -> bool:
    """Return True only if at least one active, non-expired ADMIN or SUPER_ADMIN exists."""
    purge_if_any_expired()
    now = utc_now()
    return (
        User.query.filter(
            User.role.in_(ADMIN_ROLES),
            User.is_active.is_(True),
            User.expires_at > now,
            User.retention_status == "ACTIVE",
        ).first()
        is not None
    )


def has_any_user() -> bool:
    """Return True only if at least one non-expired user account exists."""
    purge_if_any_expired()
    now = utc_now()
    return (
        User.query.filter(
            User.expires_at > now,
            User.retention_status == "ACTIVE",
        ).first()
        is not None
    )


def env_admin_configured() -> bool:
    return bool(current_app.config.get("ADMIN_EMAIL") and current_app.config.get("ADMIN_PASSWORD"))


def setup_token_required() -> bool:
    return bool(current_app.config.get("SETUP_TOKEN"))


def is_setup_mode() -> bool:
    """App enters controlled initial setup state whenever no valid admin exists."""
    return (not has_valid_admin()) and (not env_admin_configured())


def sync_env_admin_if_configured() -> None:
    """Sync admin strictly when explicitly supplied via server environment variables."""
    email = current_app.config.get("ADMIN_EMAIL")
    password = current_app.config.get("ADMIN_PASSWORD")
    if not email or not password:
        return
    meta = stamp_retention_fields()
    user = User.query.filter_by(email=email).first()
    if user is None:
        user = User(
            email=email,
            full_name="Administrator",
            role=UserRole.SUPER_ADMIN.value,
            is_active=True,
            **meta,
        )
        db.session.add(user)
    elif not is_record_accessible(user):
        user.created_at = meta["created_at"]
        user.expires_at = meta["expires_at"]
        user.retention_status = "ACTIVE"
        user.scheduled_deletion_status = "SCHEDULED"
    user.set_password(password)
    db.session.commit()


def create_super_admin_record(email: str, full_name: str, password: str) -> tuple[User | None, str | None]:
    """Create a fresh SUPER_ADMIN with scrypt hashing and strict 10-day expiry."""
    clean_email = (email or "").strip().lower()
    clean_name = (full_name or "Administrator").strip()[:160]
    if not clean_email or "@" not in clean_email:
        return None, "Please enter a valid administrator email address."
    if not password or len(password) < 10:
        return None, "Administrator password must be at least 10 characters long."

    if User.query.filter_by(email=clean_email).first() is not None:
        return None, "An account with that email address already exists."

    meta = stamp_retention_fields()
    user = User(
        email=clean_email,
        full_name=clean_name or "Administrator",
        role=UserRole.SUPER_ADMIN.value,
        is_active=True,
        **meta,
    )
    user.set_password(password)
    db.session.add(user)
    db.session.commit()
    return user, None


def bootstrap_first_admin(
    email: str,
    full_name: str,
    password: str,
    setup_token: str = "",
) -> tuple[User | None, str | None]:
    """Controlled initial / post-expiry setup. Immediately locks once a valid admin exists."""
    if env_admin_configured():
        return None, "Initial setup is disabled because admin credentials are configured via environment."
    if has_valid_admin():
        return None, "Initial setup is locked because a valid administrator account already exists."

    configured_token = current_app.config.get("SETUP_TOKEN") or ""
    if configured_token:
        if not setup_token or not hmac.compare_digest(setup_token, configured_token):
            return None, "Invalid or missing setup token."

    return create_super_admin_record(email, full_name, password)


def authenticate_user(email: str, password: str) -> User | None:
    """Authenticate only active, non-expired users (purges expired accounts first)."""
    purge_if_any_expired()
    clean_email = (email or "").strip().lower()
    if not clean_email or not password:
        return None
    user = User.query.filter_by(email=clean_email).first()
    if user is None or not user.is_active or not is_record_accessible(user):
        return None
    if not user.check_password(password):
        return None
    user.last_login_at = utc_now()
    db.session.commit()
    return user
