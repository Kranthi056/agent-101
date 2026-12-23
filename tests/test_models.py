"""Model creation, uniqueness, and business-constraint tests (Prompt 3)."""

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
    SystemSetting,
    Workbook,
    WorkbookState,
)
from app.models.setting import set_setting_value


def _make_workbook(sha="a" * 64, active=False, name="test.xlsx"):
    wb = Workbook(
        original_filename=name,
        sha256_hash=sha,
        state=WorkbookState.ACTIVE.value if active else WorkbookState.UPLOADED.value,
        is_active=active,
        uploaded_by="admin@example.test",
    )
    db.session.add(wb)
    db.session.flush()
    return wb


def test_model_creation_all_entities(app):
    with app.app_context():
        wb = _make_workbook(active=True)
        asset = Asset(
            asset_id="AST-001",
            workbook_id=wb.id,
            organisation="Org A",
            domain_or_subdomain="example.org",
            asset_type="Root Domain",
            domain_purchase_date=dt.date(2020, 1, 10),
            original_domain_purchase_date=dt.date(2020, 1, 10),
        )
        db.session.add(asset)
        db.session.flush()

        contact = AuthorisedContact(
            contact_name="Owner",
            email_address="owner@example.org",
            phone_number="+919999999999",
            email_verified=True,
            phone_verified=False,
        )
        db.session.add(contact)
        db.session.flush()

        db.session.add(
            ConversationLog(
                contact_id=contact.id,
                message_direction="INBOUND",
                message_content="Status check",
            )
        )
        db.session.add(
            MonitoringLog(
                asset_id=asset.id,
                hostname="example.org",
                check_status="OK",
            )
        )
        db.session.add(
            NotificationLog(
                asset_id=asset.id,
                notification_type="DOMAIN_EXPIRY",
                expiry_cycle="DOMAIN:2027-01-01",
                notification_stage="15D",
                recipient="owner@example.org",
                channel="EMAIL",
            )
        )
        db.session.commit()
        assert SystemSetting.query.filter_by(setting_key="expiry_warning_threshold_days").first().setting_value == "15"


def test_unique_asset_ids_per_workbook(app):
    with app.app_context():
        wb = _make_workbook()
        db.session.add(Asset(asset_id="AST-DUP", workbook_id=wb.id, domain_or_subdomain="a.org"))
        db.session.flush()
        db.session.add(Asset(asset_id="AST-DUP", workbook_id=wb.id, domain_or_subdomain="b.org"))
        with pytest.raises(IntegrityError):
            db.session.flush()
        db.session.rollback()


def test_unique_renewal_event_ids_and_duplicate_prevention(app):
    with app.app_context():
        wb = _make_workbook()
        asset = Asset(asset_id="AST-001", workbook_id=wb.id, domain_or_subdomain="example.org")
        db.session.add(asset)
        db.session.flush()

        db.session.add(
            RenewalEvent(
                event_id="EV-1",
                workbook_id=wb.id,
                asset_id=asset.id,
                asset_code="AST-001",
                renewal_type=RenewalType.DOMAIN.value,
                effective_renewal_date=dt.date(2026, 6, 1),
                new_expiry_date=dt.date(2027, 6, 1),
            )
        )
        db.session.flush()

        # Different event_id but identical asset + type + effective date + new expiry must fail
        db.session.add(
            RenewalEvent(
                event_id="EV-2",
                workbook_id=wb.id,
                asset_id=asset.id,
                asset_code="AST-001",
                renewal_type=RenewalType.DOMAIN.value,
                effective_renewal_date=dt.date(2026, 6, 1),
                new_expiry_date=dt.date(2027, 6, 1),
            )
        )
        with pytest.raises(IntegrityError):
            db.session.flush()
        db.session.rollback()


def test_single_active_workbook_database_constraint(app):
    with app.app_context():
        _make_workbook(sha="1" * 64, active=True, name="wb1.xlsx")
        db.session.commit()
        with pytest.raises(IntegrityError):
            _make_workbook(sha="2" * 64, active=True, name="wb2.xlsx")
            db.session.commit()
        db.session.rollback()


def test_original_purchase_date_preservation(app):
    with app.app_context():
        wb = _make_workbook()
        asset = Asset(
            asset_id="AST-001",
            workbook_id=wb.id,
            domain_or_subdomain="example.org",
            domain_purchase_date=dt.date(2019, 4, 15),
        )
        asset.preserve_original_purchase_date(dt.date(2019, 4, 15))
        asset.preserve_original_purchase_date(dt.date(2026, 4, 15))
        assert asset.original_domain_purchase_date == dt.date(2019, 4, 15)


def test_missing_expiry_dates_remain_null(app):
    with app.app_context():
        wb = _make_workbook()
        asset = Asset(asset_id="AST-001", workbook_id=wb.id, domain_or_subdomain="example.org")
        db.session.add(asset)
        db.session.commit()
        assert asset.domain_expiry_date is None
        assert asset.ssl_expiry_date is None


def test_protected_settings_block_non_admin(app):
    with app.app_context():
        with pytest.raises(PermissionError):
            set_setting_value("expiry_warning_threshold_days", "30", user_role="VIEWER")
