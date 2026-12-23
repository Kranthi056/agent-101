"""Tests for controlled first-run and post-expiry administrator recovery."""

from __future__ import annotations

from datetime import timedelta

from app.extensions import db
from app.models.user import User, UserRole
from app.services.auth_service import (
    authenticate_user,
    bootstrap_first_admin,
    has_valid_admin,
    is_setup_mode,
)
from app.utils.time_utils import utc_now


def test_setup_mode_opens_when_all_admins_expire_even_if_viewer_exists(app):
    with app.app_context():
        User.query.delete()
        viewer = User(
            username="viewer1",
            email="viewer@example.test",
            full_name="Viewer",
            role=UserRole.VIEWER.value,
            is_active=True,
            expires_at=utc_now() + timedelta(days=5),
        )
        viewer.set_password("ViewerPass!2026")
        db.session.add(viewer)
        db.session.commit()

        assert has_valid_admin() is False
        assert is_setup_mode() is True


def test_setup_token_protects_recovery_and_locks_after_creation(app):
    app.config["SETUP_TOKEN"] = "ServerOnlySetupToken#2026"
    with app.app_context():
        User.query.delete()
        db.session.commit()

        bad_user, bad_err = bootstrap_first_admin(
            "attacker@example.test", "Bad", "StrongPass!2026", setup_token="wrong"
        )
        assert bad_user is None and "token" in bad_err.lower()

        good_user, good_err = bootstrap_first_admin(
            "super@example.test", "Recovered Admin", "StrongPass!2026", setup_token="ServerOnlySetupToken#2026"
        )
        assert good_user is not None and good_err is None
        assert has_valid_admin() is True
        assert is_setup_mode() is False

        # Second attempt is strictly locked (cannot bypass normal auth)
        locked_user, locked_err = bootstrap_first_admin(
            "second@example.test", "Second", "StrongPass!2026", setup_token="ServerOnlySetupToken#2026"
        )
        assert locked_user is None and "locked" in locked_err.lower()


def test_expired_admin_cannot_authenticate_and_reenters_setup_mode(app):
    with app.app_context():
        admin = User.query.filter_by(email="admin@example.test").first()
        admin.expires_at = utc_now() - timedelta(minutes=5)
        db.session.commit()

        assert authenticate_user("admin@example.test", "StrongTestPass!2026") is None
        assert User.query.filter_by(email="admin@example.test").count() == 0
        assert is_setup_mode() is True
