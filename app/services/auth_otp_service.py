"""Custom 6-digit email OTP verification & password-reset service (Phase 2 — zero SQLAlchemy).

Security guarantees:
- Generates 6-digit codes via `secrets.randbelow(1_000_000)`.
- Stores ONLY a per-challenge random salt (`secrets.token_hex(16)`) and HMAC-SHA256 digest
  bound to `(user_id, normalized target_email, purpose, otp_code)`.
- Verifies with `hmac.compare_digest` (constant-time).
- Enforces expiry, max 5 attempts (auto-invalidates on 5th failure), resend cooldown,
  hourly request rate limit, single-use (`FOR UPDATE` inside transaction), and prior OTP invalidation.
- Never logs OTP values, never returns OTP codes in API results, never sends OTPs to Gemini.
- Email replacement writes `pending_email` and keeps the existing verified `email` untouched
  until OTP verification succeeds.
- When Gmail delivery is unconfigured or fails, reports `DELIVERY_UNAVAILABLE`/`FAILED` honestly
  and invalidates the undelivered OTP so it cannot be redeemed.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from app.repositories.auth_otp_repository import (
    ALLOWED_OTP_PURPOSES,
    AuthOtpRepository,
)
from app.repositories.user_repository import UserRepository
from app.services.auth_mysql_service import (
    PasswordHasher,
    hash_password,
    validate_password_strength,
)
from database.transaction import transaction

PURPOSE_INITIAL_VERIFY = "INITIAL_VERIFY"
PURPOSE_REPLACE_IDENTITY = "REPLACE_IDENTITY"
PURPOSE_PASSWORD_RESET = "PASSWORD_RESET"

OTP_LENGTH = 6
OTP_TTL_SECONDS = 600  # 10 minutes
OTP_MAX_ATTEMPTS = 5
RESEND_COOLDOWN_SECONDS = 60
HOURLY_RATE_LIMIT = 5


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


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return _ensure_aware_utc(value)
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            return _ensure_aware_utc(datetime.fromisoformat(raw))
        except ValueError:
            return None
    return None


@dataclass(frozen=True)
class DeliveryResult:
    status: str  # SENT | DELIVERY_UNAVAILABLE | FAILED
    detail: str


class EmailOtpSender(Protocol):
    def send_otp(
        self,
        *,
        target_email: str,
        otp_code: str,
        purpose: str,
        expires_in_minutes: int,
    ) -> DeliveryResult: ...


class UnconfiguredEmailOtpSender:
    """Honest fallback sender when Gmail OAuth delivery is not configured or reachable."""

    def send_otp(
        self,
        *,
        target_email: str,
        otp_code: str,
        purpose: str,
        expires_in_minutes: int,
    ) -> DeliveryResult:
        del target_email, otp_code, purpose, expires_in_minutes
        return DeliveryResult(
            status="DELIVERY_UNAVAILABLE",
            detail="Email OTP delivery is unavailable because Gmail OAuth is not configured.",
        )


@dataclass(frozen=True)
class OtpIssueResult:
    issued: bool
    otp_id: int | None
    delivery_status: str
    error: str | None = None
    retry_after_seconds: int | None = None


@dataclass(frozen=True)
class OtpVerifyResult:
    verified: bool
    error: str | None = None
    remaining_attempts: int | None = None
    code: str | None = None


def generate_numeric_otp() -> str:
    """Generate a cryptographically random 6-digit numeric OTP string."""
    return f"{secrets.randbelow(1_000_000):0{OTP_LENGTH}d}"


def compute_otp_hmac(
    *,
    secret_key: str,
    salt: str,
    user_id: int,
    target_email: str,
    purpose: str,
    otp_code: str,
) -> str:
    """Bind OTP HMAC-SHA256 strictly to salt, user ID, normalized email, purpose, and code."""
    if not secret_key:
        raise ValueError("A non-empty secret_key is required for OTP HMAC computation.")
    clean_email = (target_email or "").strip().lower()
    norm_purpose = (purpose or "").strip().upper()
    message = f"{salt}:{int(user_id)}:{clean_email}:{norm_purpose}:{otp_code}".encode("utf-8")
    return hmac.new(secret_key.encode("utf-8"), message, hashlib.sha256).hexdigest()


def _validate_purpose(purpose: str) -> str:
    norm = (purpose or "").strip().upper()
    if norm not in ALLOWED_OTP_PURPOSES:
        raise ValueError(f"Unsupported OTP purpose: {purpose!r}.")
    return norm


def _is_valid_otp_format(otp_code: str) -> bool:
    return isinstance(otp_code, str) and len(otp_code) == OTP_LENGTH and otp_code.isascii() and otp_code.isdigit()


def issue_email_otp(
    *,
    user_id: int,
    target_email: str,
    purpose: str,
    secret_key: str,
    otp_repo: AuthOtpRepository,
    user_repo: UserRepository,
    sender: EmailOtpSender | None = None,
    pool: Any | None = None,
    ttl_seconds: int = OTP_TTL_SECONDS,
    max_attempts: int = OTP_MAX_ATTEMPTS,
    cooldown_seconds: int = RESEND_COOLDOWN_SECONDS,
    hourly_limit: int = HOURLY_RATE_LIMIT,
    now: datetime | None = None,
) -> OtpIssueResult:
    """Issue a new 6-digit email OTP, enforcing cooldown, rate limit, and honest delivery status."""
    if not secret_key or not secret_key.strip():
        raise ValueError("A non-empty secret_key is required to issue OTP challenges.")

    norm_purpose = _validate_purpose(purpose)
    clean_email = (target_email or "").strip().lower()
    if not clean_email or "@" not in clean_email:
        return OtpIssueResult(
            issued=False,
            otp_id=None,
            delivery_status="FAILED",
            error="A valid email address is required.",
        )

    current_aware = _ensure_aware_utc(now) or datetime.now(timezone.utc)
    current_naive = _to_naive_utc(current_aware)
    assert current_naive is not None
    expires_naive = current_naive + timedelta(seconds=max(60, int(ttl_seconds)))
    one_hour_ago = current_naive - timedelta(hours=1)
    capped_attempts = min(max(int(max_attempts), 1), OTP_MAX_ATTEMPTS)
    active_sender: EmailOtpSender = sender or UnconfiguredEmailOtpSender()
    target_pool = pool if pool is not None else getattr(otp_repo, "pool", None)

    def _prepare_challenge(conn: Any | None) -> tuple[OtpIssueResult | None, int | None, str | None]:
        user_row = user_repo.find_by_id(int(user_id), connection=conn)
        if user_row is None:
            return (
                OtpIssueResult(
                    issued=False,
                    otp_id=None,
                    delivery_status="FAILED",
                    error="Account not found.",
                ),
                None,
                None,
            )

        if norm_purpose == PURPOSE_REPLACE_IDENTITY:
            existing_primary = str(user_row.get("email") or "").strip().lower()
            if clean_email == existing_primary:
                return (
                    OtpIssueResult(
                        issued=False,
                        otp_id=None,
                        delivery_status="FAILED",
                        error="Replacement email must differ from the current primary email.",
                    ),
                    None,
                    None,
                )
            conflict = user_repo.find_by_email(clean_email, connection=conn)
            if conflict is not None and int(conflict["id"]) != int(user_id):
                return (
                    OtpIssueResult(
                        issued=False,
                        otp_id=None,
                        delivery_status="FAILED",
                        error="That email address is already associated with another account.",
                    ),
                    None,
                    None,
                )

        latest = otp_repo.get_latest_otp(
            user_id=int(user_id),
            purpose=norm_purpose,
            connection=conn,
        )
        if latest is not None and int(cooldown_seconds) > 0:
            last_created = _parse_dt(latest.get("created_at"))
            if last_created is not None:
                elapsed = (current_aware - last_created).total_seconds()
                if 0 <= elapsed < cooldown_seconds:
                    wait_s = max(1, int(cooldown_seconds - elapsed))
                    return (
                        OtpIssueResult(
                            issued=False,
                            otp_id=None,
                            delivery_status="FAILED",
                            error=f"Please wait {wait_s} seconds before requesting another OTP.",
                            retry_after_seconds=wait_s,
                        ),
                        None,
                        None,
                    )

        recent_count = otp_repo.count_recent_requests(
            user_id=int(user_id),
            purpose=norm_purpose,
            since=one_hour_ago,
            connection=conn,
        )
        if recent_count >= int(hourly_limit):
            return (
                OtpIssueResult(
                    issued=False,
                    otp_id=None,
                    delivery_status="FAILED",
                    error="Too many OTP requests in the past hour. Please try again later.",
                ),
                None,
                None,
            )

        # Invalidate any older active OTPs for this user and purpose before issuing a replacement
        otp_repo.invalidate_active_otps(
            user_id=int(user_id),
            purpose=norm_purpose,
            connection=conn,
        )

        # For email replacement, stage `pending_email` and NEVER overwrite verified `email` yet
        if norm_purpose == PURPOSE_REPLACE_IDENTITY and user_repo._include_auth_extensions:
            user_repo.set_pending_email(int(user_id), clean_email, connection=conn)

        otp_code = generate_numeric_otp()
        salt = secrets.token_hex(16)
        digest = compute_otp_hmac(
            secret_key=secret_key,
            salt=salt,
            user_id=int(user_id),
            target_email=clean_email,
            purpose=norm_purpose,
            otp_code=otp_code,
        )
        otp_id = otp_repo.create_otp(
            user_id=int(user_id),
            target_email=clean_email,
            purpose=norm_purpose,
            otp_salt=salt,
            otp_hmac=digest,
            otp_expires_at=expires_naive,
            max_attempts=capped_attempts,
            delivery_status="PENDING",
            retention_days=10,
            created_at=current_naive,
            connection=conn,
        )
        return None, otp_id, otp_code

    # Step 1: commit challenge row before external email dispatch (never hold DB locks on network I/O)
    if target_pool is not None:
        with transaction(pool=target_pool) as conn:
            early_result, otp_id, otp_code = _prepare_challenge(conn)
    else:
        early_result, otp_id, otp_code = _prepare_challenge(None)

    if early_result is not None or otp_id is None or otp_code is None:
        return early_result or OtpIssueResult(
            issued=False,
            otp_id=None,
            delivery_status="FAILED",
            error="Could not create OTP challenge.",
        )

    # Step 2: deliver OTP out-of-band via configured sender (never log otp_code)
    expires_minutes = max(1, (max(60, int(ttl_seconds)) + 59) // 60)
    try:
        delivery = active_sender.send_otp(
            target_email=clean_email,
            otp_code=otp_code,
            purpose=norm_purpose,
            expires_in_minutes=expires_minutes,
        )
    except Exception:
        delivery = DeliveryResult(
            status="FAILED",
            detail="Email delivery failed unexpectedly.",
        )

    status = delivery.status if delivery.status in ("SENT", "DELIVERY_UNAVAILABLE", "FAILED") else "FAILED"
    is_sent = status == "SENT"

    # Track whether we staged pending_email in Step 1 so we can roll it back on failed delivery
    staged_pending_email = norm_purpose == PURPOSE_REPLACE_IDENTITY and bool(
        getattr(user_repo, "_include_auth_extensions", False)
    )

    # Step 3: record honest delivery status; invalidate undelivered OTPs and clear staged pending_email
    def _finalize_delivery(conn: Any | None) -> None:
        otp_repo.update_delivery_status(
            otp_id,
            status,
            invalidate_on_failure=not is_sent,
            connection=conn,
        )
        if not is_sent and staged_pending_email:
            user_repo.set_pending_email(int(user_id), None, connection=conn)

    if target_pool is not None:
        with transaction(pool=target_pool) as conn:
            _finalize_delivery(conn)
    else:
        _finalize_delivery(None)

    if not is_sent:
        return OtpIssueResult(
            issued=False,
            otp_id=otp_id,
            delivery_status=status,
            error=delivery.detail or "OTP could not be delivered.",
        )

    return OtpIssueResult(
        issued=True,
        otp_id=otp_id,
        delivery_status="SENT",
    )


def _check_and_consume_otp_in_conn(
    *,
    conn: Any | None,
    user_id: int,
    target_email: str,
    purpose: str,
    otp_code: str,
    secret_key: str,
    otp_repo: AuthOtpRepository,
    current_aware: datetime,
    current_naive: datetime,
) -> tuple[OtpVerifyResult, dict[str, Any] | None]:
    if not _is_valid_otp_format(otp_code):
        return OtpVerifyResult(verified=False, error="OTP must be a 6-digit numeric code."), None

    clean_email = (target_email or "").strip().lower()
    row = otp_repo.get_latest_otp(
        user_id=int(user_id),
        purpose=purpose,
        target_email=clean_email,
        for_update=True,
        connection=conn,
    )
    if row is None:
        return OtpVerifyResult(verified=False, error="No active OTP challenge found."), None

    if bool(row.get("is_used", False)):
        return OtpVerifyResult(verified=False, error="This OTP has already been used."), None
    if bool(row.get("is_invalidated", False)):
        return OtpVerifyResult(verified=False, error="This OTP is no longer valid."), None
    if str(row.get("delivery_status") or "").upper() != "SENT":
        return OtpVerifyResult(verified=False, error="This OTP was not delivered and cannot be verified."), None

    if str(row.get("retention_status") or "").upper() != "ACTIVE":
        return OtpVerifyResult(verified=False, error="This OTP challenge has expired."), None

    otp_exp = _parse_dt(row.get("otp_expires_at"))
    ret_exp = _parse_dt(row.get("expires_at"))
    if otp_exp is None or otp_exp <= current_aware or ret_exp is None or ret_exp <= current_aware:
        return OtpVerifyResult(verified=False, error="This OTP has expired. Please request a new code."), None

    attempts = int(row.get("attempt_count") or 0)
    max_attempts = min(max(int(row.get("max_attempts") or OTP_MAX_ATTEMPTS), 1), OTP_MAX_ATTEMPTS)
    otp_id = int(row["id"])
    if attempts >= max_attempts:
        return (
            OtpVerifyResult(
                verified=False,
                error="Maximum verification attempts exceeded. Please request a new OTP.",
                remaining_attempts=0,
            ),
            None,
        )

    expected_hmac = compute_otp_hmac(
        secret_key=secret_key,
        salt=str(row.get("otp_salt") or ""),
        user_id=int(user_id),
        target_email=clean_email,
        purpose=purpose,
        otp_code=otp_code,
    )
    stored_hmac = str(row.get("otp_hmac") or "")
    if not stored_hmac or not hmac.compare_digest(expected_hmac, stored_hmac):
        new_attempts = attempts + 1
        lockout = new_attempts >= max_attempts
        otp_repo.record_failed_attempt(otp_id, invalidate=lockout, connection=conn)
        remaining = max(0, max_attempts - new_attempts)
        err_msg = (
            "Maximum verification attempts exceeded. This OTP has been invalidated."
            if lockout
            else "Invalid OTP code."
        )
        return OtpVerifyResult(verified=False, error=err_msg, remaining_attempts=remaining), None

    updated = otp_repo.mark_used(otp_id, used_at=current_naive, connection=conn)
    if updated != 1:
        return OtpVerifyResult(verified=False, error="This OTP has already been consumed."), None

    return OtpVerifyResult(verified=True), row


def verify_email_otp(
    *,
    user_id: int,
    target_email: str,
    purpose: str,
    otp_code: str,
    secret_key: str,
    otp_repo: AuthOtpRepository,
    user_repo: UserRepository,
    pool: Any | None = None,
    now: datetime | None = None,
) -> OtpVerifyResult:
    """Verify a 6-digit OTP atomically (single-use, attempt-counted, HMAC-bound).

    - INITIAL_VERIFY: marks user's email verified (`email_verified=1`, `email_verified_at=now`).
    - REPLACE_IDENTITY: promotes `target_email` to `email` ONLY after OTP succeeds and clears `pending_email`.
    - PASSWORD_RESET: validates and consumes the OTP without mutating `email_verified`
      (use `reset_password_with_otp` for atomic password change + session revocation).
    """
    if not secret_key or not secret_key.strip():
        raise ValueError("A non-empty secret_key is required to verify OTP challenges.")
    norm_purpose = _validate_purpose(purpose)
    clean_email = (target_email or "").strip().lower()
    current_aware = _ensure_aware_utc(now) or datetime.now(timezone.utc)
    current_naive = _to_naive_utc(current_aware)
    assert current_naive is not None
    target_pool = pool if pool is not None else getattr(otp_repo, "pool", None)

    if norm_purpose in (PURPOSE_INITIAL_VERIFY, PURPOSE_REPLACE_IDENTITY) and not bool(
        getattr(user_repo, "_include_auth_extensions", False)
    ):
        # Fail closed BEFORE validating or consuming the OTP challenge.
        return OtpVerifyResult(
            verified=False,
            error=(
                "Email verification and email replacement are disabled until "
                "MYSQL_AUTH_EXTENSIONS_ENABLED=true and migration 004 is applied."
            ),
            code="FEATURE_DISABLED",
        )

    class _RollbackOtpVerify(Exception):
        def __init__(self, result: OtpVerifyResult) -> None:
            super().__init__(result.error or "OTP verification rolled back.")
            self.result = result

    def _run(conn: Any | None) -> OtpVerifyResult:
        res, _row = _check_and_consume_otp_in_conn(
            conn=conn,
            user_id=int(user_id),
            target_email=clean_email,
            purpose=norm_purpose,
            otp_code=otp_code,
            secret_key=secret_key,
            otp_repo=otp_repo,
            current_aware=current_aware,
            current_naive=current_naive,
        )
        if not res.verified:
            return res

        if norm_purpose in (PURPOSE_INITIAL_VERIFY, PURPOSE_REPLACE_IDENTITY):
            updated_rows = user_repo.apply_verified_email(
                int(user_id),
                clean_email,
                verified_at=current_naive,
                replace_primary_email=(norm_purpose == PURPOSE_REPLACE_IDENTITY),
                connection=conn,
            )
            if updated_rows is not None and int(updated_rows) < 1:
                raise _RollbackOtpVerify(
                    OtpVerifyResult(
                        verified=False,
                        error="Account update failed; OTP was not consumed.",
                        code="USER_UPDATE_FAILED",
                    )
                )
        return res

    if target_pool is not None:
        try:
            with transaction(pool=target_pool) as conn:
                return _run(conn)
        except _RollbackOtpVerify as exc:
            return exc.result
    try:
        return _run(None)
    except _RollbackOtpVerify as exc:
        return exc.result


def reset_password_with_otp(
    *,
    user_id: int,
    target_email: str,
    otp_code: str,
    new_password: str,
    secret_key: str,
    otp_repo: AuthOtpRepository,
    user_repo: UserRepository,
    pool: Any | None = None,
    password_hasher: PasswordHasher | None = None,
    now: datetime | None = None,
) -> OtpVerifyResult:
    """Atomically verify PASSWORD_RESET OTP, update password hash, and revoke all sessions."""
    if not secret_key or not secret_key.strip():
        raise ValueError("A non-empty secret_key is required to verify OTP challenges.")
    pw_err = validate_password_strength(new_password)
    if pw_err:
        return OtpVerifyResult(verified=False, error=pw_err)

    clean_email = (target_email or "").strip().lower()
    current_aware = _ensure_aware_utc(now) or datetime.now(timezone.utc)
    current_naive = _to_naive_utc(current_aware)
    assert current_naive is not None
    pw_hash = hash_password(new_password, hasher=password_hasher)
    target_pool = pool if pool is not None else getattr(otp_repo, "pool", None)

    class _RollbackPasswordReset(Exception):
        def __init__(self, result: OtpVerifyResult) -> None:
            super().__init__(result.error or "Password reset rolled back.")
            self.result = result

    def _run(conn: Any | None) -> OtpVerifyResult:
        res, _row = _check_and_consume_otp_in_conn(
            conn=conn,
            user_id=int(user_id),
            target_email=clean_email,
            purpose=PURPOSE_PASSWORD_RESET,
            otp_code=otp_code,
            secret_key=secret_key,
            otp_repo=otp_repo,
            current_aware=current_aware,
            current_naive=current_naive,
        )
        if not res.verified:
            return res

        updated_rows = user_repo.update_password_hash(
            int(user_id),
            pw_hash,
            increment_session_version=True,
            connection=conn,
        )
        if updated_rows is not None and int(updated_rows) < 1:
            raise _RollbackPasswordReset(
                OtpVerifyResult(
                    verified=False,
                    error="Password update failed; OTP was not consumed.",
                    code="USER_UPDATE_FAILED",
                )
            )
        return res

    if target_pool is not None:
        try:
            with transaction(pool=target_pool) as conn:
                return _run(conn)
        except _RollbackPasswordReset as exc:
            return exc.result
    try:
        return _run(None)
    except _RollbackPasswordReset as exc:
        return exc.result
