# Phase 3.1 — OTP Transaction & Delivery Integrity Report

## Blockers Identified & Remediated in `app/services/auth_otp_service.py`

1. **Fail-Closed Before Consuming OTP When Auth Extensions Disabled**
   - `OtpVerifyResult` now includes `code: str | None = None`.
   - When `user_repo._include_auth_extensions` is `False` for `INITIAL_VERIFY` or `REPLACE_IDENTITY`, `verify_email_otp()` fails closed with `code="FEATURE_DISABLED"` **before** consuming the OTP challenge.
2. **Atomic OTP Consume + User Update with Rollback**
   - Both `verify_email_otp()` and `reset_password_with_otp()` execute the OTP consume and user table update inside a single `transaction()`.
   - Zero affected rows or update errors raise internal `_RollbackOtpVerify` / `_RollbackPasswordReset`, rolling back the OTP consumption cleanly and returning `code="USER_UPDATE_FAILED"` instead of leaving a consumed OTP with an unmodified user.
3. **Cleanup on Failed `REPLACE_IDENTITY` Delivery**
   - In `issue_email_otp()`, if outbound delivery fails or is unavailable for `REPLACE_IDENTITY`, `pending_email` is reset to `None` so stale unverified email addresses are not left persisted.

## Route Wiring (`app/routes/auth.py`)
MySQL API endpoints added in Phase 3.1:
- `POST /api/auth/register` (forces `VIEWER` role and `PENDING_APPROVAL` state)
- `POST /api/auth/otp/request`
- `POST /api/auth/otp/verify`
- `POST /api/auth/email/replace`
- `POST /api/auth/password-reset/request` (non-enumerating response)
- `POST /api/auth/password-reset/confirm`
- `POST /api/admin/users/<int:user_id>/approve` (RBAC-protected)
- `POST /api/admin/users/<int:user_id>/deactivate` (RBAC-protected)

## Security & External Delivery Notes
- OTP verification requires migration `004_auth_otp_schema.sql` and `MYSQL_AUTH_EXTENSIONS_ENABLED=true`.
- Live email OTP delivery depends on Gmail API OAuth 2.0 credentials (see `EXTERNAL_SERVICE_CONFIGURATION.md`).
- Unit tests cover all three integrity invariants in `tests/database/test_auth_otp_service.py` and `tests/services/test_phase31_remediation.py`; live end-to-end delivery testing is **`BLOCKED BY MISSING INPUT OR EXTERNAL SERVICE`**.
