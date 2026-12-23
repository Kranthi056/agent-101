"""PyMySQL authentication & account lifecycle service (Phase 2 — zero SQLAlchemy imports).

Mirrors `app/services/auth_service.py` while adding dual-track PyMySQL support for:
- Ordinary user registration (forced VIEWER role, PENDING_APPROVAL, inactive, unverified email)
- Administrator account approval and deactivation (strict RBAC check; designation never grants access)
- Controlled first-run / post-expiry SUPER_ADMIN bootstrap (locked once a valid admin exists)
- Active, non-expired, approved user authentication with scrypt password verification
- Session revocation via `session_version` increment on logout, deactivation, and password reset
- Strict 10-day retention enforcement with no blanket administrator exemption
"""

from __future__ import annotations

import hmac
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from app.repositories.user_repository import ALLOWED_USER_ROLES, UserRepository
from app.security.auth_user import AuthUser
from database.transaction import transaction

PasswordHasher = Callable[[str], str]
PasswordVerifier = Callable[[str, str], bool]

MIN_PASSWORD_LENGTH = 10


def _to_naive_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _ensure_aware_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_row_retention_accessible(row: Mapping[str, Any] | None, *, now: datetime | None = None) -> bool:
    if not row:
        return False
    if str(row.get("retention_status") or "").upper() != "ACTIVE":
        return False
    if str(row.get("scheduled_deletion_status") or "").upper() == "DELETED":
        return False
    exp = row.get("expires_at")
    if exp is None:
        return False
    if isinstance(exp, str):
        raw = exp.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            exp = datetime.fromisoformat(raw)
        except ValueError:
            return False
    exp_aware = _ensure_aware_utc(exp)
    current = _ensure_aware_utc(now) or datetime.now(timezone.utc)
    return exp_aware is not None and exp_aware > current


def _is_row_approved(row: Mapping[str, Any], *, require_approval_field: bool) -> bool:
    if not require_approval_field and "approval_status" not in row:
        return True
    status = str(row.get("approval_status") or "APPROVED").upper()
    return status == "APPROVED"


def hash_password(password: str, *, hasher: PasswordHasher | None = None) -> str:
    """Hash a password with Werkzeug scrypt (lazy import) or an injected hasher."""
    if not password:
        raise ValueError("Password cannot be empty.")
    if hasher is not None:
        return hasher(password)
    from werkzeug.security import generate_password_hash

    return generate_password_hash(password, method="scrypt")


def verify_password(
    password_hash: str,
    password: str,
    *,
    verifier: PasswordVerifier | None = None,
) -> bool:
    """Verify a password against its stored hash (lazy Werkzeug import or injected verifier)."""
    if not password_hash or not password:
        return False
    if verifier is not None:
        return bool(verifier(password_hash, password))
    from werkzeug.security import check_password_hash

    return bool(check_password_hash(password_hash, password))


def validate_password_strength(password: str) -> str | None:
    if not password or len(password) < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters long."
    return None


def env_admin_configured(*, env_admin_email: str = "", env_admin_password: str = "") -> bool:
    return bool(env_admin_email and env_admin_password)


def has_valid_admin_mysql(
    *,
    repo: UserRepository,
    now: datetime | None = None,
    connection: Any | None = None,
) -> bool:
    return repo.has_valid_admin(now=now, connection=connection)


def has_any_user_mysql(
    *,
    repo: UserRepository,
    now: datetime | None = None,
    connection: Any | None = None,
) -> bool:
    return repo.has_any_user(now=now, connection=connection)


def is_setup_mode_mysql(
    *,
    repo: UserRepository,
    env_admin_email: str = "",
    env_admin_password: str = "",
    now: datetime | None = None,
    connection: Any | None = None,
) -> bool:
    return (not has_valid_admin_mysql(repo=repo, now=now, connection=connection)) and (
        not env_admin_configured(env_admin_email=env_admin_email, env_admin_password=env_admin_password)
    )


def register_ordinary_user_mysql(
    email: str,
    full_name: str,
    password: str,
    *,
    repo: UserRepository,
    username: str | None = None,
    requested_role: str | None = None,
    pool: Any | None = None,
    password_hasher: PasswordHasher | None = None,
    now: datetime | None = None,
) -> tuple[AuthUser | None, str | None]:
    """Register a standard user account with least privilege and pending admin approval.

    Self-assigned privileged roles (ADMIN, SUPER_ADMIN, VERIFIER) are explicitly rejected.
    """
    clean_email = (email or "").strip().lower()
    if not clean_email or "@" not in clean_email:
        return None, "Please enter a valid email address."

    clean_name = (full_name or "").strip()[:160]
    if not clean_name:
        return None, "Full name is required."

    if requested_role is not None and requested_role.strip().upper() != "VIEWER":
        return None, "Self-registration cannot assign privileged roles."

    pw_err = validate_password_strength(password)
    if pw_err:
        return None, pw_err

    target_pool = pool if pool is not None else getattr(repo, "pool", None)
    pw_hash = hash_password(password, hasher=password_hasher)
    created_at = _to_naive_utc(now) or datetime.now(timezone.utc).replace(tzinfo=None)

    def _create_in_conn(conn: Any | None) -> tuple[AuthUser | None, str | None]:
        if repo.find_by_email(clean_email, connection=conn) is not None:
            return None, "An account with that email address already exists."
        user_id = repo.create_user(
            email=clean_email,
            username=username,
            full_name=clean_name,
            password_hash=pw_hash,
            role="VIEWER",
            is_active=False,
            email_verified=False,
            approval_status="PENDING_APPROVAL",
            created_at=created_at,
            retention_days=10,
            connection=conn,
        )
        row = repo.find_by_id(user_id, connection=conn)
        if row is None:
            return None, "Failed to load registered user account."
        return AuthUser.from_row(row), None

    if target_pool is not None:
        with transaction(pool=target_pool) as conn:
            return _create_in_conn(conn)
    return _create_in_conn(None)


def approve_user_account_mysql(
    actor: AuthUser | None,
    target_user_id: int,
    *,
    assigned_role: str = "VIEWER",
    repo: UserRepository,
    pool: Any | None = None,
) -> tuple[AuthUser | None, str | None]:
    """Approve and activate a user account. Strictly requires an active RBAC administrator."""
    if actor is None or not actor.is_admin or not actor.has_permission("MANAGE_USERS"):
        return None, "Administrator privileges are required to approve accounts."

    norm_role = (assigned_role or "VIEWER").strip().upper()
    if norm_role not in ALLOWED_USER_ROLES:
        return None, f"Invalid role: {assigned_role!r}."
    if norm_role == "SUPER_ADMIN" and actor.role != "SUPER_ADMIN":
        return None, "Only a SUPER_ADMIN may assign the SUPER_ADMIN role."

    target_pool = pool if pool is not None else getattr(repo, "pool", None)

    def _approve_in_conn(conn: Any | None) -> tuple[AuthUser | None, str | None]:
        target = repo.find_by_id(int(target_user_id), connection=conn)
        if target is None:
            return None, "User account not found."
        if not _is_row_retention_accessible(target):
            return None, "User account has expired under the 10-day retention policy."
        if repo._include_auth_extensions:
            repo.set_approval_status(
                int(target_user_id),
                "APPROVED",
                is_active=True,
                connection=conn,
            )
            repo.update_auth_fields(int(target_user_id), {"role": norm_role}, connection=conn)
        else:
            repo.update_auth_fields(
                int(target_user_id),
                {"is_active": True, "role": norm_role},
                connection=conn,
            )
        updated = repo.find_by_id(int(target_user_id), connection=conn)
        return AuthUser.from_row(updated), None

    if target_pool is not None:
        with transaction(pool=target_pool) as conn:
            return _approve_in_conn(conn)
    return _approve_in_conn(None)


def deactivate_user_mysql(
    actor: AuthUser | None,
    target_user_id: int,
    *,
    repo: UserRepository,
    pool: Any | None = None,
) -> tuple[bool, str | None]:
    """Deactivate a user account and revoke all existing sessions via `session_version`."""
    if actor is None or not actor.is_admin or not actor.has_permission("MANAGE_USERS"):
        return False, "Administrator privileges are required to deactivate accounts."
    if int(actor.id) == int(target_user_id):
        return False, "Administrators cannot deactivate their own active account."

    target_pool = pool if pool is not None else getattr(repo, "pool", None)

    def _deactivate_in_conn(conn: Any | None) -> tuple[bool, str | None]:
        target = repo.find_by_id(int(target_user_id), connection=conn)
        if target is None:
            return False, "User account not found."
        if str(target.get("role") or "").upper() == "SUPER_ADMIN" and actor.role != "SUPER_ADMIN":
            return False, "Only a SUPER_ADMIN may deactivate a SUPER_ADMIN account."
        repo.deactivate_user(int(target_user_id), connection=conn)
        return True, None

    if target_pool is not None:
        with transaction(pool=target_pool) as conn:
            return _deactivate_in_conn(conn)
    return _deactivate_in_conn(None)


def create_super_admin_mysql(
    email: str,
    full_name: str,
    password: str,
    *,
    repo: UserRepository,
    pool: Any | None = None,
    password_hasher: PasswordHasher | None = None,
    now: datetime | None = None,
) -> tuple[AuthUser | None, str | None]:
    """Create a fresh SUPER_ADMIN with scrypt hashing and strict 10-day expiry."""
    clean_email = (email or "").strip().lower()
    clean_name = (full_name or "Administrator").strip()[:160]
    if not clean_email or "@" not in clean_email:
        return None, "Please enter a valid administrator email address."
    if not password or len(password) < MIN_PASSWORD_LENGTH:
        return None, f"Administrator password must be at least {MIN_PASSWORD_LENGTH} characters long."

    target_pool = pool if pool is not None else getattr(repo, "pool", None)
    pw_hash = hash_password(password, hasher=password_hasher)
    created_at = _to_naive_utc(now) or datetime.now(timezone.utc).replace(tzinfo=None)

    def _create_admin(conn: Any | None) -> tuple[AuthUser | None, str | None]:
        if repo.find_by_email(clean_email, connection=conn) is not None:
            return None, "An account with that email address already exists."
        user_id = repo.create_user(
            email=clean_email,
            full_name=clean_name or "Administrator",
            password_hash=pw_hash,
            role="SUPER_ADMIN",
            is_active=True,
            email_verified=False,
            approval_status="APPROVED",
            created_at=created_at,
            retention_days=10,
            connection=conn,
        )
        row = repo.find_by_id(user_id, connection=conn)
        if row is None:
            return None, "Failed to load created administrator account."
        sv = row.get("session_version")
        return AuthUser.from_row(row, expected_session_version=int(sv) if sv is not None else None), None

    if target_pool is not None:
        with transaction(pool=target_pool) as conn:
            return _create_admin(conn)
    return _create_admin(None)


def bootstrap_first_admin_mysql(
    email: str,
    full_name: str,
    password: str,
    *,
    repo: UserRepository,
    setup_token: str = "",
    configured_setup_token: str = "",
    env_admin_email: str = "",
    env_admin_password: str = "",
    pool: Any | None = None,
    password_hasher: PasswordHasher | None = None,
    now: datetime | None = None,
) -> tuple[AuthUser | None, str | None]:
    """Controlled initial / post-expiry setup. Locks immediately once a valid admin exists."""
    if env_admin_configured(env_admin_email=env_admin_email, env_admin_password=env_admin_password):
        return None, "Initial setup is disabled because admin credentials are configured via environment."
    if has_valid_admin_mysql(repo=repo, now=now):
        return None, "Initial setup is locked because a valid administrator account already exists."

    if configured_setup_token:
        if not setup_token or not hmac.compare_digest(setup_token, configured_setup_token):
            return None, "Invalid or missing setup token."

    return create_super_admin_mysql(
        email,
        full_name,
        password,
        repo=repo,
        pool=pool,
        password_hasher=password_hasher,
        now=now,
    )


def authenticate_user_mysql(
    email: str,
    password: str,
    *,
    repo: UserRepository,
    pool: Any | None = None,
    password_verifier: PasswordVerifier | None = None,
    now: datetime | None = None,
) -> AuthUser | None:
    """Authenticate only active, approved, non-expired accounts; never returns password_hash."""
    clean_email = (email or "").strip().lower()
    if not clean_email or not password:
        return None

    ts = _to_naive_utc(now) or datetime.now(timezone.utc).replace(tzinfo=None)
    row = repo.find_by_email(clean_email)
    if row is None:
        return None
    if not bool(row.get("is_active", False)):
        return None
    if not _is_row_retention_accessible(row, now=ts):
        return None
    if not _is_row_approved(row, require_approval_field=repo._include_auth_extensions):
        return None
    if not verify_password(str(row.get("password_hash") or ""), password, verifier=password_verifier):
        return None

    target_pool = pool if pool is not None else getattr(repo, "pool", None)
    user_id = int(row["id"])
    if target_pool is not None:
        with transaction(pool=target_pool) as conn:
            repo.update_auth_fields(user_id, {"last_login_at": ts}, connection=conn)
    else:
        repo.update_auth_fields(user_id, {"last_login_at": ts})

    updated_row = dict(row)
    updated_row["last_login_at"] = ts
    sv = updated_row.get("session_version")
    return AuthUser.from_row(
        updated_row,
        expected_session_version=int(sv) if sv is not None else None,
    )


def load_auth_user_from_mysql(
    user_id: int | str,
    *,
    repo: UserRepository,
    expected_session_version: int | None = None,
    require_session_version_claim: bool = True,
    now: datetime | None = None,
) -> AuthUser | None:
    """Load and validate an AuthUser for Flask-Login; fails closed on expiry or revocation."""
    try:
        numeric_id = int(user_id)
    except (TypeError, ValueError):
        return None

    row = repo.find_by_id(numeric_id)
    if row is None:
        return None
    if not bool(row.get("is_active", False)):
        return None
    if not _is_row_retention_accessible(row, now=now):
        return None
    if not _is_row_approved(row, require_approval_field=repo._include_auth_extensions):
        return None

    has_sv_column = repo._include_session_version and row.get("session_version") is not None
    if has_sv_column and require_session_version_claim and expected_session_version is None:
        return None

    user = AuthUser.from_row(row, expected_session_version=expected_session_version)
    if user is None or not user.is_active:
        return None
    return user


def logout_and_revoke_mysql(
    user_id: int,
    *,
    repo: UserRepository,
    pool: Any | None = None,
) -> bool:
    """Revoke all active sessions for the user by incrementing `session_version`."""
    if not repo._include_session_version:
        return False
    target_pool = pool if pool is not None else getattr(repo, "pool", None)
    if target_pool is not None:
        with transaction(pool=target_pool) as conn:
            return repo.increment_session_version(int(user_id), connection=conn) > 0
    return repo.increment_session_version(int(user_id)) > 0
