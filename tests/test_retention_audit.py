"""Prompt 3.1 retention boundary, user retention, offline expiry, and idempotency tests."""

from __future__ import annotations

import datetime as dt
import os
import time
from datetime import timedelta
from pathlib import Path

import pytest

from app.extensions import db
from app.models import (
    Asset,
    AuditLog,
    AuthorisedContact,
    ConversationLog,
    MonitoringLog,
    NotificationLog,
    PendingUpdate,
    RenewalEvent,
    SystemSetting,
    User,
    UserRole,
    Workbook,
    WorkbookGuidance,
    WorkbookState,
    WorkbookStatusHistory,
)
from app.models.setting import get_setting_value, set_setting_value
from app.services.auth_service import authenticate_user
from app.services.retention_service import (
    is_backup_eligible_for_restore,
    purge_expired_data,
    register_workbook_expiry_hook,
)
from app.services.workbook_service import (
    NO_ACTIVE_WORKBOOK_MESSAGE,
    WorkbookError,
    get_ai_context_assets,
)
from app.utils.time_utils import to_ist_display, utc_now


def _seed_bundle(created_at: dt.datetime, suffix: str = "1", active_wb: bool = False):
    exp = created_at + timedelta(days=10)
    wb = Workbook(
        original_filename=f"wb_{suffix}.xlsx",
        sha256_hash=(suffix * 64)[:64],
        uploaded_by=f"u{suffix}@example.test",
        state=WorkbookState.ACTIVE.value if active_wb else WorkbookState.UPLOADED.value,
        is_active=active_wb,
        created_at=created_at,
        expires_at=exp,
    )
    db.session.add(wb)
    db.session.flush()
    asset = Asset(
        asset_id=f"AST-{suffix}",
        workbook_id=wb.id,
        domain_or_subdomain=f"site{suffix}.example.org",
        created_at=created_at,
        expires_at=exp,
    )
    db.session.add(asset)
    db.session.flush()
    db.session.add(
        PendingUpdate(
            update_id=f"UPD-{suffix}",
            workbook_id=wb.id,
            asset_id=asset.id,
            target_asset_code=asset.asset_id,
            update_type="DOMAIN",
            created_at=created_at,
            expires_at=exp,
        )
    )
    db.session.add(
        RenewalEvent(
            event_id=f"REN-{suffix}",
            workbook_id=wb.id,
            asset_id=asset.id,
            asset_code=asset.asset_id,
            renewal_type="DOMAIN",
            effective_renewal_date=created_at.date(),
            created_at=created_at,
            expires_at=exp,
        )
    )
    db.session.add(
        WorkbookGuidance(workbook_id=wb.id, source_sheet="Notes", row_number=1, content="note", created_at=created_at, expires_at=exp)
    )
    db.session.add(
        WorkbookStatusHistory(
            workbook_id=wb.id,
            from_state=None,
            to_state=wb.state,
            action="TEST",
            actor_email=wb.uploaded_by,
            created_at=created_at,
            expires_at=exp,
        )
    )
    db.session.add(
        MonitoringLog(asset_id=asset.id, hostname=asset.domain_or_subdomain, check_status="OK", created_at=created_at, expires_at=exp)
    )
    db.session.add(
        NotificationLog(
            asset_id=asset.id,
            notification_type="SSL_EXPIRY",
            expiry_cycle=f"SSL:{suffix}",
            notification_stage="15D",
            recipient="ops@example.org",
            channel="EMAIL",
            created_at=created_at,
            expires_at=exp,
        )
    )
    contact = AuthorisedContact(contact_name=f"C{suffix}", email_address=f"c{suffix}@example.org", created_at=created_at, expires_at=exp)
    db.session.add(contact)
    db.session.flush()
    db.session.add(
        ConversationLog(contact_id=contact.id, message_direction="INBOUND", message_content="msg", created_at=created_at, expires_at=exp)
    )
    db.session.add(AuditLog(actor_identity=wb.uploaded_by, action="TEST", target_type="workbook", created_at=created_at, expires_at=exp))
    db.session.commit()
    return wb


def test_record_9_days_ago_retained(app):
    with app.app_context():
        ref = utc_now()
        _seed_bundle(ref - timedelta(days=9), suffix="9d")
        res = purge_expired_data(reference=ref)
        assert res["workbooks_purged"] == 0
        assert Asset.query.filter_by(asset_id="AST-9d").count() == 1


def test_record_9_days_23_hours_ago_retained(app):
    with app.app_context():
        ref = utc_now()
        _seed_bundle(ref - timedelta(days=9, hours=23), suffix="9d23")
        res = purge_expired_data(reference=ref)
        assert res["workbooks_purged"] == 0
        assert Asset.query.filter_by(asset_id="AST-9d23").count() == 1


def test_record_exact_10_days_expired_and_deleted(app):
    with app.app_context():
        ref = utc_now()
        _seed_bundle(ref - timedelta(days=10), suffix="10d")
        res = purge_expired_data(reference=ref)
        assert res["workbooks_purged"] == 1
        assert Asset.query.filter_by(asset_id="AST-10d").count() == 0
        assert PendingUpdate.query.filter_by(update_id="UPD-10d").count() == 0
        assert RenewalEvent.query.filter_by(event_id="REN-10d").count() == 0
        assert WorkbookGuidance.query.count() == 0
        assert WorkbookStatusHistory.query.count() == 0
        assert MonitoringLog.query.count() == 0
        assert NotificationLog.query.count() == 0
        assert ConversationLog.query.count() == 0
        assert AuthorisedContact.query.count() == 0


def test_unexpired_records_preserved_alongside_expired(app):
    with app.app_context():
        ref = utc_now()
        _seed_bundle(ref - timedelta(days=12), suffix="old")
        _seed_bundle(ref - timedelta(days=2), suffix="new")
        purge_expired_data(reference=ref)
        assert Asset.query.filter_by(asset_id="AST-old").count() == 0
        assert Asset.query.filter_by(asset_id="AST-new").count() == 1


def test_user_record_deleted_and_blocked_after_expiry(app):
    with app.app_context():
        ref = utc_now()
        expired_user = User(
            username="temp_old",
            email="old@example.test",
            full_name="Old User",
            role=UserRole.ADMIN.value,
            is_active=True,
            created_at=ref - timedelta(days=11),
            expires_at=ref - timedelta(days=1),
        )
        expired_user.set_password("StrongPass!2026")
        db.session.add(expired_user)
        db.session.commit()

        assert authenticate_user("old@example.test", "StrongPass!2026") is None
        assert User.query.filter_by(email="old@example.test").count() == 0
        # Fresh admin from fixture remains intact
        assert User.query.filter_by(email="admin@example.test").count() == 1


def test_expired_active_workbook_sets_no_active_cancels_jobs_and_blocks_ai(app):
    cancelled_ids = []
    register_workbook_expiry_hook(lambda wb_id: cancelled_ids.append(wb_id))

    with app.app_context():
        ref = utc_now()
        wb = _seed_bundle(ref - timedelta(days=11), suffix="act", active_wb=True)
        set_setting_value("workbook_active_state", WorkbookState.ACTIVE.value, user_role="SUPER_ADMIN")
        db.session.commit()

        # Simulates app waking up after being offline past expiry
        res = purge_expired_data(reference=ref)
        assert res["active_workbook_expired"] is True
        assert wb.id in cancelled_ids
        assert get_setting_value("workbook_active_state") == WorkbookState.NO_ACTIVE_WORKBOOK.value

        with pytest.raises(WorkbookError) as exc_info:
            get_ai_context_assets()
        assert exc_info.value.status_code == 423
        assert str(exc_info.value) == NO_ACTIVE_WORKBOOK_MESSAGE


def test_expired_backup_cannot_be_restored(app):
    with app.app_context():
        backup = Path(app.config["BACKUP_DIR"]) / "stale.db"
        backup.write_bytes(b"stale backup")
        ts = time.time() - (11 * 86400)
        os.utime(backup, (ts, ts))
        assert is_backup_eligible_for_restore(backup) is False
        purge_expired_data()
        assert not backup.exists()


def test_repeated_retention_purge_is_idempotent(app):
    with app.app_context():
        ref = utc_now()
        _seed_bundle(ref - timedelta(days=11), suffix="idmp")
        first = purge_expired_data(reference=ref)
        second = purge_expired_data(reference=ref)
        assert first["workbooks_purged"] == 1
        assert second["workbooks_purged"] == 0
        assert second["assets_purged"] == 0
        assert second["users_purged"] == 0


def test_technical_defaults_survive_and_pii_settings_blocked(app):
    with app.app_context():
        with pytest.raises(ValueError):
            set_setting_value("admin_personal_email", "me@example.org", user_role="SUPER_ADMIN")
        SystemSetting.query.filter_by(setting_key="retention_period_days").delete()
        db.session.commit()
        assert get_setting_value("retention_period_days") == "10"
        assert get_setting_value("default_timezone") == "Asia/Kolkata"
        assert "IST" in to_ist_display(utc_now())
