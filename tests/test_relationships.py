"""Relationship, cascade, parent-domain, and pending-update lifecycle tests."""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import (
    Asset,
    AuthorisedContact,
    ConversationLog,
    MonitoringLog,
    NotificationLog,
    PendingStatus,
    PendingUpdate,
    RenewalEvent,
    RenewalType,
    User,
    Workbook,
)


def test_parent_domain_subdomain_and_separate_domain_ssl_events(app):
    with app.app_context():
        wb = Workbook(original_filename="rel.xlsx", sha256_hash="a" * 64, uploaded_by="admin@example.test")
        db.session.add(wb)
        db.session.flush()

        root = Asset(
            asset_id="AST-001",
            workbook_id=wb.id,
            domain_or_subdomain="example.org",
            asset_type="Root Domain",
            domain_expiry_date=dt.date(2027, 6, 30),
            ssl_expiry_date=dt.date(2027, 3, 15),
        )
        db.session.add(root)
        db.session.flush()

        sub = Asset(
            asset_id="AST-002",
            workbook_id=wb.id,
            domain_or_subdomain="portal.example.org",
            asset_type="Subdomain",
            parent_domain_id=root.id,
        )
        db.session.add(sub)
        db.session.flush()

        assert sub.parent_domain.asset_id == "AST-001"
        assert [s.asset_id for s in root.subdomains] == ["AST-002"]

        # Domain renewal & SSL renewal are strictly separate events
        db.session.add(
            RenewalEvent(
                event_id="EV-DOM-1",
                workbook_id=wb.id,
                asset_id=root.id,
                asset_code="AST-001",
                renewal_type=RenewalType.DOMAIN.value,
                effective_renewal_date=dt.date(2026, 6, 30),
                new_expiry_date=dt.date(2027, 6, 30),
            )
        )
        db.session.add(
            RenewalEvent(
                event_id="EV-SSL-1",
                workbook_id=wb.id,
                asset_id=root.id,
                asset_code="AST-001",
                renewal_type=RenewalType.SSL.value,
                effective_renewal_date=dt.date(2026, 6, 30),
                new_expiry_date=dt.date(2027, 3, 15),
            )
        )
        db.session.commit()
        assert len(root.renewal_events) == 2


def test_pending_update_lifecycle_and_reviewer_relationship(app):
    with app.app_context():
        admin = User.query.filter_by(email="admin@example.test").first()
        wb = Workbook(original_filename="pend.xlsx", sha256_hash="b" * 64, uploaded_by=admin.email)
        db.session.add(wb)
        db.session.flush()
        asset = Asset(asset_id="AST-001", workbook_id=wb.id, domain_or_subdomain="example.org")
        db.session.add(asset)
        db.session.flush()

        upd = PendingUpdate(
            update_id="UPD-1",
            workbook_id=wb.id,
            asset_id=asset.id,
            target_asset_code="AST-001",
            update_type="DOMAIN",
            field_name="domain_expiry_date",
            previous_value="2026-12-30",
            proposed_value="2027-12-30",
            processing_status=PendingStatus.RECEIVED.value,
        )
        db.session.add(upd)
        db.session.flush()

        upd.processing_status = PendingStatus.PARSED.value
        upd.processing_status = PendingStatus.PENDING_CONFIRMATION.value
        upd.processing_status = PendingStatus.VERIFIED.value
        upd.reviewer_id = admin.id
        upd.processing_status = PendingStatus.APPLIED.value
        db.session.commit()

        assert upd.reviewer.email == admin.email
        assert len(admin.reviewed_updates) == 1


def test_duplicate_notification_prevented_and_contact_cascade(app):
    with app.app_context():
        wb = Workbook(original_filename="notif.xlsx", sha256_hash="c" * 64, uploaded_by="admin@example.test")
        db.session.add(wb)
        db.session.flush()
        asset = Asset(asset_id="AST-001", workbook_id=wb.id, domain_or_subdomain="example.org")
        db.session.add(asset)
        db.session.flush()

        db.session.add(
            NotificationLog(
                asset_id=asset.id,
                notification_type="SSL_EXPIRY",
                expiry_cycle="SSL:2027-01-01",
                notification_stage="15D",
                recipient="ops@example.org",
                channel="EMAIL",
            )
        )
        db.session.flush()
        db.session.add(
            NotificationLog(
                asset_id=asset.id,
                notification_type="SSL_EXPIRY",
                expiry_cycle="SSL:2027-01-01",
                notification_stage="15D",
                recipient="ops@example.org",
                channel="EMAIL",
            )
        )
        with pytest.raises(IntegrityError):
            db.session.flush()
        db.session.rollback()

        contact = AuthorisedContact(contact_name="Ops", email_address="ops@example.org")
        db.session.add(contact)
        db.session.flush()
        db.session.add(ConversationLog(contact_id=contact.id, message_direction="INBOUND", message_content="Hi"))
        db.session.commit()

        db.session.delete(contact)
        db.session.commit()
        assert ConversationLog.query.count() == 0


def test_workbook_delete_cascades_all_dependent_records(app):
    with app.app_context():
        wb = Workbook(original_filename="cas.xlsx", sha256_hash="d" * 64, uploaded_by="admin@example.test")
        db.session.add(wb)
        db.session.flush()
        asset = Asset(asset_id="AST-001", workbook_id=wb.id, domain_or_subdomain="example.org")
        db.session.add(asset)
        db.session.flush()
        db.session.add(MonitoringLog(asset_id=asset.id, hostname="example.org", check_status="OK"))
        db.session.add(
            NotificationLog(
                asset_id=asset.id,
                notification_type="SSL_EXPIRY",
                expiry_cycle="SSL:2027-01-01",
                notification_stage="15D",
                recipient="ops@example.org",
                channel="EMAIL",
            )
        )
        db.session.commit()

        db.session.delete(wb)
        db.session.commit()
        assert Asset.query.count() == 0
        assert MonitoringLog.query.count() == 0
        assert NotificationLog.query.count() == 0
