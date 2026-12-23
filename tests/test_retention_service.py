"""Complete 10-day retention (Option B) deletion, access-block, and backup-restore tests."""

from __future__ import annotations

import datetime as dt
import os
import time
from datetime import timedelta
from pathlib import Path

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
    Workbook,
)
from app.services.retention_service import (
    is_backup_eligible_for_restore,
    prevent_expired_record_access,
    purge_expired_data,
)
from app.utils.time_utils import utc_now


def test_ten_day_purge_removes_all_retained_tables(app):
    with app.app_context():
        past = utc_now() - timedelta(days=11)
        wb = Workbook(
            original_filename="exp.xlsx",
            sha256_hash="e" * 64,
            uploaded_by="admin@example.test",
            created_at=past,
            expires_at=past + timedelta(days=10),
        )
        db.session.add(wb)
        db.session.flush()
        asset = Asset(
            asset_id="AST-001",
            workbook_id=wb.id,
            domain_or_subdomain="expired.org",
            created_at=past,
            expires_at=past + timedelta(days=10),
        )
        db.session.add(asset)
        db.session.flush()
        db.session.add(
            PendingUpdate(
                update_id="U-1",
                workbook_id=wb.id,
                asset_id=asset.id,
                target_asset_code="AST-001",
                update_type="SSL",
                created_at=past,
                expires_at=past + timedelta(days=10),
            )
        )
        db.session.add(
            RenewalEvent(
                event_id="R-1",
                workbook_id=wb.id,
                asset_id=asset.id,
                asset_code="AST-001",
                renewal_type="DOMAIN",
                effective_renewal_date=dt.date(2026, 12, 1),
                created_at=past,
                expires_at=past + timedelta(days=10),
            )
        )
        db.session.add(MonitoringLog(asset_id=asset.id, hostname="expired.org", check_status="OK", created_at=past, expires_at=past + timedelta(days=10)))
        db.session.add(
            NotificationLog(
                asset_id=asset.id,
                notification_type="SSL_EXPIRY",
                expiry_cycle="SSL:2026-12-30",
                notification_stage="15D",
                recipient="a@b.org",
                channel="EMAIL",
                created_at=past,
                expires_at=past + timedelta(days=10),
            )
        )
        contact = AuthorisedContact(contact_name="Old", email_address="old@b.org", created_at=past, expires_at=past + timedelta(days=10))
        db.session.add(contact)
        db.session.flush()
        db.session.add(ConversationLog(contact_id=contact.id, message_direction="INBOUND", message_content="old", created_at=past, expires_at=past + timedelta(days=10)))
        db.session.add(AuditLog(actor_identity="admin@example.test", action="TEST", target_type="workbook", created_at=past, expires_at=past + timedelta(days=10)))
        db.session.commit()

        # Expired records must never be returned by protected queries even before purge
        assert prevent_expired_record_access(Asset.query, Asset).count() == 0

        result = purge_expired_data()
        assert result["workbooks_purged"] == 1
        assert Asset.query.count() == 0
        assert PendingUpdate.query.count() == 0
        assert RenewalEvent.query.count() == 0
        assert MonitoringLog.query.count() == 0
        assert NotificationLog.query.count() == 0
        assert AuthorisedContact.query.count() == 0
        assert ConversationLog.query.count() == 0
        assert AuditLog.query.count() == 0


def test_expired_backup_cannot_be_restored(app):
    with app.app_context():
        backup = Path(app.config["BACKUP_DIR"]) / "expired_snapshot.db"
        backup.write_bytes(b"stale data")
        old_ts = time.time() - (11 * 86400)
        os.utime(backup, (old_ts, old_ts))

        assert is_backup_eligible_for_restore(backup) is False
        purge_expired_data()
        assert not backup.exists()
