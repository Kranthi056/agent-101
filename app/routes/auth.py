"""Authentication routes (login, controlled setup, logout, and Phase 3.1 MySQL auth APIs)."""

from __future__ import annotations

from flask import Blueprint, current_app, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user

from app.security.auth_user import ADMIN_ROLES
from app.utils.security import require_roles

auth_bp = Blueprint("auth", __name__)


def _is_mysql_backend() -> bool:
    return (
        current_app.config.get("DATABASE_BACKEND") == "mysql"
        and "mysql_pool" in current_app.extensions
    )


def _mysql_user_repo():
    from app.repositories.user_repository import UserRepository

    return UserRepository(
        pool=current_app.extensions["mysql_pool"],
        include_auth_extensions=bool(current_app.config.get("MYSQL_AUTH_EXTENSIONS_ENABLED", False)),
    )


def _mysql_otp_repo():
    from app.repositories.auth_otp_repository import AuthOtpRepository

    return AuthOtpRepository(pool=current_app.extensions["mysql_pool"])


def _mysql_audit(
    actor_email: str,
    action: str,
    entity_type: str,
    entity_id: str | None = None,
    status: str = "SUCCESS",
    summary: str = "",
    actor_id: int | None = None,
) -> None:
    from app.services.audit_mysql_service import record_audit_event_mysql

    record_audit_event_mysql(
        pool=current_app.extensions["mysql_pool"],
        actor_email=actor_email,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        status=status,
        summary=summary,
        actor_id=actor_id,
    )


def _json_body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _get_otp_sender():
    """Return configured OTP sender or honest UnconfiguredEmailOtpSender fallback."""
    from app.services.auth_otp_service import UnconfiguredEmailOtpSender

    # External Gmail OAuth OTP adapter is Phase 4; remain honestly unavailable when unconfigured.
    return UnconfiguredEmailOtpSender()


@auth_bp.route("/login", methods=["GET", "POST"])
def login_page():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard.overview_page"))

    if _is_mysql_backend():
        from app.services.auth_mysql_service import (
            authenticate_user_mysql,
            is_setup_mode_mysql,
        )

        repo = _mysql_user_repo()
        pool = current_app.extensions["mysql_pool"]
        env_email = current_app.config.get("ADMIN_EMAIL") or ""
        env_password = current_app.config.get("ADMIN_PASSWORD") or ""
        setup_mode = is_setup_mode_mysql(
            repo=repo,
            env_admin_email=env_email,
            env_admin_password=env_password,
        )
        require_token = setup_mode and bool(current_app.config.get("SETUP_TOKEN"))
        error = None

        if request.method == "POST":
            email = request.form.get("email", "").strip()
            password = request.form.get("password", "")
            user = authenticate_user_mysql(email, password, repo=repo, pool=pool)
            if user is None:
                _mysql_audit(
                    email or "anonymous",
                    "USER_LOGIN_FAILED",
                    "user",
                    None,
                    "DENIED",
                    "Invalid credentials or inactive/expired account",
                )
                error = "Invalid email address, password, or expired account."
            else:
                if user.session_version is not None:
                    session["auth_session_version"] = int(user.session_version)
                login_user(user, remember=False)
                _mysql_audit(
                    user.email, "USER_LOGIN", "user", str(user.id), "SUCCESS", "Signed in", actor_id=user.id
                )
                return redirect(url_for("dashboard.overview_page"))

        return render_template(
            "auth/login.html",
            setup_mode=setup_mode,
            require_setup_token=require_token,
            error=error,
        )

    from app.extensions import db
    from app.services.auth_service import authenticate_user, is_setup_mode, setup_token_required
    from app.services.retention_service import record_audit_event

    setup_mode = is_setup_mode()
    require_token = setup_mode and setup_token_required()
    error = None

    if request.method == "POST":
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        user = authenticate_user(email, password)
        if user is None:
            error = "Invalid email address, password, or expired account."
        else:
            login_user(user, remember=False)
            record_audit_event(
                user.email, "USER_LOGIN", "user", str(user.id), "SUCCESS", "Signed in", actor_id=user.id
            )
            db.session.commit()
            return redirect(url_for("dashboard.overview_page"))

    return render_template(
        "auth/login.html",
        setup_mode=setup_mode,
        require_setup_token=require_token,
        error=error,
    )


@auth_bp.route("/setup", methods=["POST"])
def first_run_setup():
    if _is_mysql_backend():
        from app.services.auth_mysql_service import (
            bootstrap_first_admin_mysql,
            is_setup_mode_mysql,
        )

        repo = _mysql_user_repo()
        pool = current_app.extensions["mysql_pool"]
        env_email = current_app.config.get("ADMIN_EMAIL") or ""
        env_password = current_app.config.get("ADMIN_PASSWORD") or ""
        configured_token = current_app.config.get("SETUP_TOKEN") or ""

        if not is_setup_mode_mysql(
            repo=repo,
            env_admin_email=env_email,
            env_admin_password=env_password,
        ):
            return redirect(url_for("auth.login_page"))

        email = request.form.get("email", "").strip()
        full_name = request.form.get("full_name", "Administrator").strip()
        password = request.form.get("password", "")
        setup_token = request.form.get("setup_token", "").strip()
        user, err = bootstrap_first_admin_mysql(
            email,
            full_name,
            password,
            repo=repo,
            setup_token=setup_token,
            configured_setup_token=configured_token,
            env_admin_email=env_email,
            env_admin_password=env_password,
            pool=pool,
        )
        if err:
            _mysql_audit(
                email or "anonymous",
                "ADMIN_BOOTSTRAP_DENIED",
                "user",
                None,
                "DENIED",
                err,
            )
            return (
                render_template(
                    "auth/login.html",
                    setup_mode=True,
                    require_setup_token=bool(configured_token),
                    error=err,
                ),
                403 if "token" in err.lower() or "locked" in err.lower() else 400,
            )

        if user.session_version is not None:
            session["auth_session_version"] = int(user.session_version)
        login_user(user, remember=False)
        _mysql_audit(
            user.email,
            "ADMIN_BOOTSTRAP",
            "user",
            str(user.id),
            "SUCCESS",
            "Controlled initial administrator created",
            actor_id=user.id,
        )
        return redirect(url_for("dashboard.overview_page"))

    from app.extensions import db
    from app.services.auth_service import bootstrap_first_admin, is_setup_mode, setup_token_required
    from app.services.retention_service import record_audit_event

    if not is_setup_mode():
        # Never allow bypassing normal authentication once a valid admin exists
        return redirect(url_for("auth.login_page"))

    email = request.form.get("email", "").strip()
    full_name = request.form.get("full_name", "Administrator").strip()
    password = request.form.get("password", "")
    setup_token = request.form.get("setup_token", "").strip()
    user, err = bootstrap_first_admin(email, full_name, password, setup_token=setup_token)
    if err:
        return (
            render_template(
                "auth/login.html",
                setup_mode=True,
                require_setup_token=setup_token_required(),
                error=err,
            ),
            403 if "token" in err.lower() or "locked" in err.lower() else 400,
        )

    login_user(user, remember=False)
    record_audit_event(
        user.email,
        "ADMIN_BOOTSTRAP",
        "user",
        str(user.id),
        "SUCCESS",
        "Controlled initial administrator created",
        actor_id=user.id,
    )
    db.session.commit()
    return redirect(url_for("dashboard.overview_page"))


@auth_bp.route("/logout", methods=["POST"])
@login_required
def logout():
    if _is_mysql_backend():
        from app.services.auth_mysql_service import logout_and_revoke_mysql

        repo = _mysql_user_repo()
        pool = current_app.extensions["mysql_pool"]
        actor_email = current_user.email
        actor_id = current_user.id
        try:
            logout_and_revoke_mysql(int(actor_id), repo=repo, pool=pool)
            _mysql_audit(actor_email, "USER_LOGOUT", "user", str(actor_id), "SUCCESS", "Signed out", actor_id=actor_id)
        finally:
            session.pop("auth_session_version", None)
            logout_user()
        return redirect(url_for("auth.login_page"))

    from app.extensions import db
    from app.services.retention_service import record_audit_event

    actor = current_user.email
    actor_id = current_user.id
    record_audit_event(actor, "USER_LOGOUT", "user", str(actor_id), "SUCCESS", "Signed out", actor_id=actor_id)
    db.session.commit()
    logout_user()
    return redirect(url_for("auth.login_page"))


# ---------------------------------------------------------------------------
# Phase 3.1 MySQL Authentication, Email OTP, Password Reset & Admin Endpoints
# ---------------------------------------------------------------------------


@auth_bp.route("/api/auth/register", methods=["POST"])
def api_register_user():
    """Public registration: strictly creates inactive VIEWER pending admin approval."""
    if not _is_mysql_backend():
        return jsonify({"error": "Self-registration endpoint requires DATABASE_BACKEND=mysql."}), 503

    from app.services.auth_mysql_service import register_ordinary_user_mysql

    payload = _json_body()
    email = str(payload.get("email") or "").strip().lower()
    full_name = str(payload.get("full_name") or "").strip()
    username = payload.get("username")
    password = str(payload.get("password") or "")

    user, err = register_ordinary_user_mysql(
        email,
        full_name,
        password,
        username=str(username).strip() if username else None,
        repo=_mysql_user_repo(),
        pool=current_app.extensions["mysql_pool"],
    )
    if err:
        _mysql_audit(email or "anonymous", "USER_REGISTER_FAILED", "user", None, "DENIED", err)
        return jsonify({"error": err}), 400

    _mysql_audit(
        user.email,
        "USER_REGISTERED",
        "user",
        str(user.id),
        "SUCCESS",
        "Ordinary VIEWER registered pending administrator approval",
        actor_id=user.id,
    )
    return jsonify(
        {
            "registered": True,
            "approval_status": "PENDING_APPROVAL",
            "user": user.to_dict(),
        }
    ), 201


@auth_bp.route("/api/auth/otp/request", methods=["POST"])
@login_required
def api_request_email_otp():
    """Issue a 6-digit INITIAL_VERIFY email OTP for the authenticated user."""
    if not _is_mysql_backend():
        return jsonify({"error": "Email OTP endpoint requires DATABASE_BACKEND=mysql."}), 503
    if not current_app.config.get("MYSQL_AUTH_EXTENSIONS_ENABLED", False):
        return jsonify(
            {
                "issued": False,
                "code": "FEATURE_DISABLED",
                "error": "Email verification requires MYSQL_AUTH_EXTENSIONS_ENABLED=true and migration 004.",
            }
        ), 503

    from app.services.auth_otp_service import PURPOSE_INITIAL_VERIFY, issue_email_otp

    result = issue_email_otp(
        user_id=int(current_user.id),
        target_email=current_user.email,
        purpose=PURPOSE_INITIAL_VERIFY,
        secret_key=str(current_app.config["SECRET_KEY"]),
        otp_repo=_mysql_otp_repo(),
        user_repo=_mysql_user_repo(),
        sender=_get_otp_sender(),
        pool=current_app.extensions["mysql_pool"],
    )
    _mysql_audit(
        current_user.email,
        "OTP_ISSUED" if result.issued else "OTP_ISSUE_FAILED",
        "auth_email_otp",
        str(result.otp_id) if result.otp_id else None,
        result.delivery_status,
        f"INITIAL_VERIFY delivery_status={result.delivery_status}",
        actor_id=current_user.id,
    )
    status_code = 200 if result.issued else (429 if result.retry_after_seconds else 503)
    return jsonify(
        {
            "issued": result.issued,
            "delivery_status": result.delivery_status,
            "error": result.error,
            "retry_after_seconds": result.retry_after_seconds,
        }
    ), status_code


@auth_bp.route("/api/auth/otp/verify", methods=["POST"])
@login_required
def api_verify_email_otp():
    """Verify a 6-digit OTP challenge for INITIAL_VERIFY or REPLACE_IDENTITY."""
    if not _is_mysql_backend():
        return jsonify({"error": "Email OTP endpoint requires DATABASE_BACKEND=mysql."}), 503

    from app.services.auth_otp_service import (
        PURPOSE_INITIAL_VERIFY,
        PURPOSE_REPLACE_IDENTITY,
        verify_email_otp,
    )

    payload = _json_body()
    purpose = str(payload.get("purpose") or PURPOSE_INITIAL_VERIFY).strip().upper()
    if purpose not in (PURPOSE_INITIAL_VERIFY, PURPOSE_REPLACE_IDENTITY):
        return jsonify({"error": "Invalid OTP purpose."}), 400
    target_email = str(payload.get("target_email") or current_user.email).strip().lower()
    otp_code = str(payload.get("otp_code") or "").strip()

    result = verify_email_otp(
        user_id=int(current_user.id),
        target_email=target_email,
        purpose=purpose,
        otp_code=otp_code,
        secret_key=str(current_app.config["SECRET_KEY"]),
        otp_repo=_mysql_otp_repo(),
        user_repo=_mysql_user_repo(),
        pool=current_app.extensions["mysql_pool"],
    )
    _mysql_audit(
        current_user.email,
        "OTP_VERIFIED" if result.verified else "OTP_VERIFY_FAILED",
        "auth_email_otp",
        None,
        "SUCCESS" if result.verified else (result.code or "DENIED"),
        f"purpose={purpose} verified={result.verified}",
        actor_id=current_user.id,
    )
    if result.verified:
        return jsonify({"verified": True})
    status_code = 503 if result.code == "FEATURE_DISABLED" else 400
    return jsonify(
        {
            "verified": False,
            "code": result.code,
            "error": result.error,
            "remaining_attempts": result.remaining_attempts,
        }
    ), status_code


@auth_bp.route("/api/auth/email/replace", methods=["POST"])
@login_required
def api_request_email_replace():
    """Stage pending_email and send a REPLACE_IDENTITY OTP without mutating primary email."""
    if not _is_mysql_backend():
        return jsonify({"error": "Email replacement endpoint requires DATABASE_BACKEND=mysql."}), 503
    if not current_app.config.get("MYSQL_AUTH_EXTENSIONS_ENABLED", False):
        return jsonify(
            {
                "issued": False,
                "code": "FEATURE_DISABLED",
                "error": "Email replacement requires MYSQL_AUTH_EXTENSIONS_ENABLED=true and migration 004.",
            }
        ), 503

    from app.services.auth_otp_service import PURPOSE_REPLACE_IDENTITY, issue_email_otp

    payload = _json_body()
    new_email = str(payload.get("new_email") or "").strip().lower()
    result = issue_email_otp(
        user_id=int(current_user.id),
        target_email=new_email,
        purpose=PURPOSE_REPLACE_IDENTITY,
        secret_key=str(current_app.config["SECRET_KEY"]),
        otp_repo=_mysql_otp_repo(),
        user_repo=_mysql_user_repo(),
        sender=_get_otp_sender(),
        pool=current_app.extensions["mysql_pool"],
    )
    _mysql_audit(
        current_user.email,
        "EMAIL_REPLACE_OTP_ISSUED" if result.issued else "EMAIL_REPLACE_OTP_FAILED",
        "user",
        str(current_user.id),
        result.delivery_status,
        f"REPLACE_IDENTITY delivery_status={result.delivery_status}",
        actor_id=current_user.id,
    )
    status_code = 200 if result.issued else (429 if result.retry_after_seconds else 400 if result.delivery_status == "FAILED" else 503)
    return jsonify(
        {
            "issued": result.issued,
            "delivery_status": result.delivery_status,
            "error": result.error,
            "retry_after_seconds": result.retry_after_seconds,
        }
    ), status_code


@auth_bp.route("/api/auth/password-reset/request", methods=["POST"])
def api_request_password_reset():
    """Issue a PASSWORD_RESET OTP with non-enumerating generic messaging when unknown."""
    if not _is_mysql_backend():
        return jsonify({"error": "Password reset endpoint requires DATABASE_BACKEND=mysql."}), 503
    if not current_app.config.get("MYSQL_AUTH_EXTENSIONS_ENABLED", False):
        return jsonify(
            {
                "accepted": False,
                "code": "FEATURE_DISABLED",
                "error": "Password reset via OTP requires MYSQL_AUTH_EXTENSIONS_ENABLED=true and migration 004.",
            }
        ), 503

    from app.services.auth_otp_service import PURPOSE_PASSWORD_RESET, issue_email_otp

    payload = _json_body()
    email = str(payload.get("email") or "").strip().lower()
    if not email or "@" not in email:
        return jsonify({"error": "A valid email address is required."}), 400

    user_repo = _mysql_user_repo()
    user_row = user_repo.find_by_email(email)
    if user_row is None:
        # Generic non-enumerating response
        return jsonify(
            {
                "accepted": True,
                "delivery_status": "DELIVERY_UNAVAILABLE",
                "message": "If an active account matches that email, a reset OTP will be sent when email delivery is configured.",
            }
        ), 202

    result = issue_email_otp(
        user_id=int(user_row["id"]),
        target_email=email,
        purpose=PURPOSE_PASSWORD_RESET,
        secret_key=str(current_app.config["SECRET_KEY"]),
        otp_repo=_mysql_otp_repo(),
        user_repo=user_repo,
        sender=_get_otp_sender(),
        pool=current_app.extensions["mysql_pool"],
    )
    _mysql_audit(
        email,
        "PASSWORD_RESET_OTP_REQUESTED",
        "user",
        str(user_row["id"]),
        result.delivery_status,
        f"PASSWORD_RESET delivery_status={result.delivery_status}",
        actor_id=int(user_row["id"]),
    )
    status_code = 200 if result.issued else (429 if result.retry_after_seconds else 503)
    return jsonify(
        {
            "accepted": result.issued,
            "delivery_status": result.delivery_status,
            "error": result.error,
            "retry_after_seconds": result.retry_after_seconds,
        }
    ), status_code


@auth_bp.route("/api/auth/password-reset/confirm", methods=["POST"])
def api_confirm_password_reset():
    """Atomically verify PASSWORD_RESET OTP, change password hash, and revoke sessions."""
    if not _is_mysql_backend():
        return jsonify({"error": "Password reset endpoint requires DATABASE_BACKEND=mysql."}), 503
    if not current_app.config.get("MYSQL_AUTH_EXTENSIONS_ENABLED", False):
        return jsonify(
            {
                "reset": False,
                "code": "FEATURE_DISABLED",
                "error": "Password reset via OTP requires MYSQL_AUTH_EXTENSIONS_ENABLED=true and migration 004.",
            }
        ), 503

    from app.services.auth_otp_service import reset_password_with_otp

    payload = _json_body()
    email = str(payload.get("email") or "").strip().lower()
    otp_code = str(payload.get("otp_code") or "").strip()
    new_password = str(payload.get("new_password") or "")
    user_repo = _mysql_user_repo()
    user_row = user_repo.find_by_email(email) if email else None
    if user_row is None:
        return jsonify({"reset": False, "error": "Invalid email or OTP code."}), 400

    result = reset_password_with_otp(
        user_id=int(user_row["id"]),
        target_email=email,
        otp_code=otp_code,
        new_password=new_password,
        secret_key=str(current_app.config["SECRET_KEY"]),
        otp_repo=_mysql_otp_repo(),
        user_repo=user_repo,
        pool=current_app.extensions["mysql_pool"],
    )
    _mysql_audit(
        email,
        "PASSWORD_RESET_COMPLETED" if result.verified else "PASSWORD_RESET_FAILED",
        "user",
        str(user_row["id"]),
        "SUCCESS" if result.verified else (result.code or "DENIED"),
        "Password reset via OTP",
        actor_id=int(user_row["id"]),
    )
    if result.verified:
        return jsonify({"reset": True})
    return jsonify(
        {
            "reset": False,
            "code": result.code,
            "error": result.error,
            "remaining_attempts": result.remaining_attempts,
        }
    ), 400


@auth_bp.route("/api/admin/users/<int:user_id>/approve", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_admin_approve_user(user_id: int):
    """Approve and activate a registered user account (RBAC-enforced)."""
    if not _is_mysql_backend():
        return jsonify({"error": "User approval API requires DATABASE_BACKEND=mysql."}), 503

    from app.services.auth_mysql_service import approve_user_account_mysql

    payload = _json_body()
    role = str(payload.get("role") or "VIEWER").strip().upper()
    updated, err = approve_user_account_mysql(
        current_user,
        user_id,
        assigned_role=role,
        repo=_mysql_user_repo(),
        pool=current_app.extensions["mysql_pool"],
    )
    if err:
        _mysql_audit(
            current_user.email,
            "USER_APPROVE_DENIED",
            "user",
            str(user_id),
            "DENIED",
            err,
            actor_id=current_user.id,
        )
        return jsonify({"error": err}), 403 if "privileges" in err.lower() or "super_admin" in err.lower() else 400

    _mysql_audit(
        current_user.email,
        "USER_APPROVED",
        "user",
        str(user_id),
        "SUCCESS",
        f"Approved account with role={updated.role}",
        actor_id=current_user.id,
    )
    return jsonify({"approved": True, "user": updated.to_dict()})


@auth_bp.route("/api/admin/users/<int:user_id>/deactivate", methods=["POST"])
@require_roles(*ADMIN_ROLES)
def api_admin_deactivate_user(user_id: int):
    """Deactivate a user account and revoke active sessions (RBAC-enforced)."""
    if not _is_mysql_backend():
        return jsonify({"error": "User deactivation API requires DATABASE_BACKEND=mysql."}), 503

    from app.services.auth_mysql_service import deactivate_user_mysql

    ok, err = deactivate_user_mysql(
        current_user,
        user_id,
        repo=_mysql_user_repo(),
        pool=current_app.extensions["mysql_pool"],
    )
    if not ok:
        _mysql_audit(
            current_user.email,
            "USER_DEACTIVATE_DENIED",
            "user",
            str(user_id),
            "DENIED",
            err or "Deactivation denied",
            actor_id=current_user.id,
        )
        return jsonify({"error": err}), 403 if "privileges" in (err or "").lower() or "super_admin" in (err or "").lower() else 400

    _mysql_audit(
        current_user.email,
        "USER_DEACTIVATED",
        "user",
        str(user_id),
        "SUCCESS",
        "Deactivated account and revoked sessions",
        actor_id=current_user.id,
    )
    return jsonify({"deactivated": True, "user_id": user_id})
