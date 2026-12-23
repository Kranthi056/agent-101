"""Pytest fixtures and test-only Excel builders aligned with Prompt 3 schema."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from openpyxl import Workbook as OpenPyXLWorkbook

from app import create_app
from app.extensions import db
from app.models.setting import ensure_default_settings
from app.models.user import User, UserRole
from app.services.workbook_mapping_service import (
    CURRENT_EXPORT_COLUMNS,
    PENDING_EXPORT_COLUMNS,
    RENEWALS_EXPORT_COLUMNS,
    SHEET_CURRENT,
    SHEET_PENDING,
    SHEET_RENEWALS,
)


def build_xlsx_bytes(
    current_rows=None,
    pending_rows=None,
    renewal_rows=None,
    sheet_names=None,
    extra_sheet=None,
    current_headers=None,
) -> io.BytesIO:
    wb = OpenPyXLWorkbook()
    names = sheet_names or [SHEET_CURRENT, SHEET_PENDING, SHEET_RENEWALS]

    ws1 = wb.active
    ws1.title = names[0]
    ws1.append(current_headers or [
        "Asset ID", "Organisation", "Domain / Subdomain", "Type",
        "Domain Purchase Date", "Domain Expiry Date", "Domain Renewal Cost",
        "SSL Provider", "SSL Expiry Date", "SSL Cost", "Website URL",
    ])
    for row in current_rows or []:
        ws1.append(row)

    if len(names) > 1:
        ws2 = wb.create_sheet(title=names[1])
        ws2.append([
            "Update ID", "Asset ID", "Update Type", "Field Name",
            "Previous Value", "Proposed Value", "Processing Status",
        ])
        for row in pending_rows or []:
            ws2.append(row)

    if len(names) > 2:
        ws3 = wb.create_sheet(title=names[2])
        ws3.append([
            "Event ID", "Asset ID", "Renewal Type", "Effective Renewal Date",
            "Previous Expiry Date", "New Expiry Date", "Renewal Cost", "Notes",
        ])
        for row in renewal_rows or []:
            ws3.append(row)

    if extra_sheet:
        ws_extra = wb.create_sheet(title=extra_sheet[0])
        for row in extra_sheet[1]:
            ws_extra.append(row)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


@pytest.fixture()
def app(tmp_path: Path):
    application = create_app("testing")
    application.config.update(
        WTF_CSRF_ENABLED=False,
        STORAGE_DIR=tmp_path / "storage",
        ACTIVE_WORKBOOK_DIR=tmp_path / "storage" / "active",
        UPLOAD_STAGING_DIR=tmp_path / "storage" / "uploads",
        BACKUP_DIR=tmp_path / "storage" / "backups",
        DATABASE_DIR=tmp_path / "storage" / "database",
        SQLALCHEMY_DATABASE_URI=f"sqlite:///{(tmp_path / 'test.db').as_posix()}",
    )
    for key in (
        "STORAGE_DIR",
        "ACTIVE_WORKBOOK_DIR",
        "UPLOAD_STAGING_DIR",
        "BACKUP_DIR",
        "DATABASE_DIR",
    ):
        Path(application.config[key]).mkdir(parents=True, exist_ok=True)

    with application.app_context():
        db.drop_all()
        db.create_all()
        ensure_default_settings()
        admin = User(
            username="admin",
            email="admin@example.test",
            full_name="Test Admin",
            role=UserRole.SUPER_ADMIN.value,
            is_active=True,
        )
        admin.set_password("StrongTestPass!2026")
        db.session.add(admin)
        db.session.commit()
        yield application
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def auth_client(app):
    client = app.test_client()
    resp = client.post(
        "/login",
        data={"email": "admin@example.test", "password": "StrongTestPass!2026"},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    return client
