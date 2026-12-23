"""Original two-sheet workbook migration and canonical three-sheet mapping tests."""

from __future__ import annotations

import io
from openpyxl import Workbook as OpenPyXLWorkbook, load_workbook

from app.models import Asset, PendingUpdate, RenewalEvent, WorkbookGuidance
from app.services.workbook_mapping_service import (
    CURRENT_EXPORT_COLUMNS,
    LEGACY_SHEET_MAIN,
    PENDING_EXPORT_COLUMNS,
    RENEWALS_EXPORT_COLUMNS,
    SHEET_CURRENT,
    SHEET_PENDING,
    SHEET_RENEWALS,
)


def _build_legacy_two_sheet_xlsx() -> io.BytesIO:
    wb = OpenPyXLWorkbook()
    ws = wb.active
    ws.title = LEGACY_SHEET_MAIN
    ws.append([
        "S. No.", "Organisation", "Domain / Subdomain", "Type",
        "Domain Registrar", "Domain Purchase Date", "Domain Expiry Date",
        "SSL Provider", "SSL Expiry Date", "Website / System", "Website URL",
    ])
    ws.append([
        1, "Inst Org", "example.edu", "Root Domain",
        "RegX", "2018-05-01", "2027-05-01",
        "Let's Encrypt", "2027-02-01", "Main Site", "https://example.edu",
    ])
    ws.append([
        2, "Inst Org", "portal.example.edu", "Subdomain",
        "", "", "",
        "Let's Encrypt", "2027-02-01", "Portal", "https://portal.example.edu",
    ])
    ws_notes = wb.create_sheet(title="Notes")
    ws_notes.append(["Important guidance: do not guess domain expiry dates."])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def test_legacy_two_sheet_migration_preserves_data_and_links_parent(auth_client, app):
    buf = _build_legacy_two_sheet_xlsx()
    up = auth_client.post(
        "/api/workbooks/upload",
        data={"file": (buf, "legacy_source.xlsx")},
        content_type="multipart/form-data",
    )
    assert up.status_code == 201
    data = up.get_json()
    assert data["workbook"]["source_format"] == "legacy_two_sheet"
    wb_id = data["workbook"]["id"]

    imp = auth_client.post(f"/api/workbooks/{wb_id}/import", json={"confirmed": True})
    assert imp.status_code == 200

    with app.app_context():
        root = Asset.query.filter_by(domain_or_subdomain="example.edu").first()
        sub = Asset.query.filter_by(domain_or_subdomain="portal.example.edu").first()
        assert root is not None and sub is not None
        assert sub.parent_domain_id == root.id
        assert root.original_domain_purchase_date.isoformat() == "2018-05-01"
        assert sub.domain_expiry_date is None  # Never guessed
        # Zero fabricated renewal history or pending updates
        assert RenewalEvent.query.count() == 0
        assert PendingUpdate.query.count() == 0
        # Notes migrated to application guidance
        assert WorkbookGuidance.query.count() == 1

    # Export produces strictly 3 operational sheets with canonical column ordering
    exp = auth_client.get("/api/workbooks/active/export")
    assert exp.status_code == 200
    wb_out = load_workbook(io.BytesIO(exp.data))
    assert wb_out.sheetnames == [SHEET_CURRENT, SHEET_PENDING, SHEET_RENEWALS]
    assert [c.value for c in wb_out[SHEET_CURRENT][1]] == CURRENT_EXPORT_COLUMNS
    assert [c.value for c in wb_out[SHEET_PENDING][1]] == PENDING_EXPORT_COLUMNS
    assert [c.value for c in wb_out[SHEET_RENEWALS][1]] == RENEWALS_EXPORT_COLUMNS
