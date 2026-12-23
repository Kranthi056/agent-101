"""Prompt 2 workbook lifecycle tests updated to use Prompt 3 schema & column names."""

from __future__ import annotations

import io
import os
import time
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from app.extensions import db
from app.models.asset import Asset
from app.models.audit import AuditLog
from app.models.pending import PendingUpdate
from app.models.renewal import RenewalEvent
from app.models.workbook import Workbook, WorkbookState
from app.services.retention_service import is_backup_eligible_for_restore, purge_expired_data
from app.services.workbook_service import NO_ACTIVE_WORKBOOK_MESSAGE
from app.utils.time_utils import utc_now
from tests.conftest import build_xlsx_bytes


def _sample_current_row(asset_id="AST-001", domain="example.org", domain_exp="2027-06-30", ssl_exp="2027-03-15"):
    return [
        asset_id,
        "Org A",
        domain,
        "Root Domain",
        "2020-01-10",
        domain_exp,
        1500,
        "Let's Encrypt",
        ssl_exp,
        0,
        f"https://{domain}",
    ]


def _upload(client, buf: io.BytesIO, filename="sample.xlsx"):
    return client.post(
        "/api/workbooks/upload",
        data={"file": (buf, filename)},
        content_type="multipart/form-data",
    )


def test_01_valid_workbook_upload(auth_client):
    buf = build_xlsx_bytes(
        current_rows=[_sample_current_row()],
        pending_rows=[["UPD-1", "AST-001", "SSL", "ssl_expiry_date", "2027-03-15", "2028-03-15", "PENDING_CONFIRMATION"]],
        renewal_rows=[["REN-1", "AST-001", "DOMAIN", "2026-06-30", "2026-06-30", "2027-06-30", 1500, "Renewed"]],
    )
    resp = _upload(auth_client, buf, "valid.xlsx")
    assert resp.status_code == 201
    assert resp.get_json()["workbook"]["state"] == WorkbookState.READY_FOR_IMPORT.value


def test_02_invalid_file_extension(auth_client):
    resp = _upload(auth_client, io.BytesIO(b"not excel"), "malware.xlsm")
    assert resp.status_code == 400


def test_03_corrupted_workbook(auth_client):
    resp = _upload(auth_client, io.BytesIO(b"corrupted"), "broken.xlsx")
    assert resp.status_code == 422


def test_04_missing_worksheet(auth_client):
    buf = build_xlsx_bytes(sheet_names=["Current", "Updated / Pending Verification"])
    resp = _upload(auth_client, buf, "missing_sheet.xlsx")
    assert resp.status_code == 422


def test_05_incorrect_worksheet_name(auth_client):
    buf = build_xlsx_bytes(sheet_names=["Current", "Pending Updates", "All Renewals / History"])
    resp = _upload(auth_client, buf, "bad_name.xlsx")
    assert resp.status_code == 422


def test_06_missing_required_column(auth_client):
    buf = build_xlsx_bytes(current_headers=["Organisation", "Domain / Subdomain"], current_rows=[["Org", "a.org"]])
    resp = _upload(auth_client, buf, "missing_col.xlsx")
    assert resp.status_code == 422


def test_07_duplicate_assets(auth_client):
    buf = build_xlsx_bytes(current_rows=[_sample_current_row("AST-001"), _sample_current_row("AST-001", "b.org")])
    resp = _upload(auth_client, buf, "dupes.xlsx")
    assert resp.status_code == 422


def test_08_invalid_dates(auth_client):
    buf = build_xlsx_bytes(current_rows=[_sample_current_row("AST-001", domain_exp="not-a-date")])
    resp = _upload(auth_client, buf, "bad_date.xlsx")
    assert resp.status_code == 422


def test_09_blank_domain_expiry(auth_client, app):
    buf = build_xlsx_bytes(current_rows=[_sample_current_row("AST-001", domain_exp="")])
    wb_id = _upload(auth_client, buf).get_json()["workbook"]["id"]
    auth_client.post(f"/api/workbooks/{wb_id}/import", json={"confirmed": True})
    with app.app_context():
        assert Asset.query.filter_by(asset_id="AST-001").first().domain_expiry_date is None


def test_10_blank_ssl_expiry(auth_client, app):
    buf = build_xlsx_bytes(current_rows=[_sample_current_row("AST-001", ssl_exp="")])
    wb_id = _upload(auth_client, buf).get_json()["workbook"]["id"]
    auth_client.post(f"/api/workbooks/{wb_id}/import", json={"confirmed": True})
    with app.app_context():
        assert Asset.query.filter_by(asset_id="AST-001").first().ssl_expiry_date is None


def test_11_initial_import(auth_client):
    wb_id = _upload(auth_client, build_xlsx_bytes(current_rows=[_sample_current_row()])).get_json()["workbook"]["id"]
    assert auth_client.post(f"/api/workbooks/{wb_id}/import", json={"confirmed": False}).status_code == 400
    imp = auth_client.post(f"/api/workbooks/{wb_id}/import", json={"confirmed": True})
    assert imp.status_code == 200
    assert imp.get_json()["workbook"]["is_active"] is True


def test_12_replacement_preview(auth_client):
    wb1_id = _upload(auth_client, build_xlsx_bytes(current_rows=[_sample_current_row("AST-001"), _sample_current_row("AST-002", "old.org")])).get_json()["workbook"]["id"]
    auth_client.post(f"/api/workbooks/{wb1_id}/import", json={"confirmed": True})
    wb2_id = _upload(auth_client, build_xlsx_bytes(current_rows=[_sample_current_row("AST-001", "new.org"), _sample_current_row("AST-003", "added.org")])).get_json()["workbook"]["id"]
    diff = auth_client.get(f"/api/workbooks/{wb2_id}/replace/preview").get_json()["diff"]
    assert diff["added_count"] == 1 and diff["disappearing_count"] == 1


def test_13_successful_replacement(auth_client, app):
    wb1_id = _upload(auth_client, build_xlsx_bytes(current_rows=[_sample_current_row("AST-001")])).get_json()["workbook"]["id"]
    auth_client.post(f"/api/workbooks/{wb1_id}/import", json={"confirmed": True})
    wb2_id = _upload(auth_client, build_xlsx_bytes(current_rows=[_sample_current_row("AST-002", "v2.org")])).get_json()["workbook"]["id"]
    assert auth_client.post(f"/api/workbooks/{wb2_id}/replace", json={"confirmed": True}).status_code == 200
    with app.app_context():
        assert db.session.get(Workbook, wb1_id).is_active is False
        assert Asset.query.filter_by(asset_id="AST-002").count() == 1


def test_14_failed_replacement_rollback(auth_client, app):
    wb1_id = _upload(auth_client, build_xlsx_bytes(current_rows=[_sample_current_row("AST-001")])).get_json()["workbook"]["id"]
    auth_client.post(f"/api/workbooks/{wb1_id}/import", json={"confirmed": True})
    wb2_id = _upload(auth_client, build_xlsx_bytes(current_rows=[_sample_current_row("AST-002", "v2.org")])).get_json()["workbook"]["id"]
    with patch("app.services.workbook_service._persist_parsed_rows", side_effect=RuntimeError("boom")):
        assert auth_client.post(f"/api/workbooks/{wb2_id}/replace", json={"confirmed": True}).status_code == 500
    with app.app_context():
        assert db.session.get(Workbook, wb1_id).is_active is True
        assert Asset.query.filter_by(asset_id="AST-001").count() == 1


def test_15_merge_preview(auth_client):
    wb1_id = _upload(auth_client, build_xlsx_bytes(current_rows=[_sample_current_row("AST-001", domain_exp="")])).get_json()["workbook"]["id"]
    auth_client.post(f"/api/workbooks/{wb1_id}/import", json={"confirmed": True})
    wb2_id = _upload(auth_client, build_xlsx_bytes(current_rows=[_sample_current_row("AST-001", domain_exp="2028-06-30"), _sample_current_row("AST-002", "extra.org")])).get_json()["workbook"]["id"]
    diff = auth_client.get(f"/api/workbooks/{wb2_id}/merge/preview").get_json()["diff"]
    assert diff["new_record_count"] == 1 and diff["changed_record_count"] == 1


def test_16_merge_conflict_handling(auth_client, app):
    wb1_id = _upload(auth_client, build_xlsx_bytes(current_rows=[_sample_current_row("AST-001", "orig.org")])).get_json()["workbook"]["id"]
    auth_client.post(f"/api/workbooks/{wb1_id}/import", json={"confirmed": True})
    wb2_id = _upload(
        auth_client,
        build_xlsx_bytes(
            current_rows=[_sample_current_row("AST-001", "conflict.org")],
            renewal_rows=[["REN-NEW", "AST-001", "SSL", "2026-12-01", "2027-03-15", "2028-03-15", 0, "Merge"]],
        ),
    ).get_json()["workbook"]["id"]
    assert auth_client.post(f"/api/workbooks/{wb2_id}/merge", json={"confirmed": True}).status_code == 200
    with app.app_context():
        assert Asset.query.filter_by(asset_id="AST-001").first().domain_or_subdomain == "orig.org"
        assert RenewalEvent.query.filter_by(event_id="REN-NEW").count() == 0
        assert PendingUpdate.query.count() == 1


def test_17_successful_deletion(auth_client, app):
    wb_id = _upload(auth_client, build_xlsx_bytes(current_rows=[_sample_current_row()])).get_json()["workbook"]["id"]
    auth_client.post(f"/api/workbooks/{wb_id}/import", json={"confirmed": True})
    assert auth_client.delete("/api/workbooks/active", json={"confirmed": True}).status_code == 200
    with app.app_context():
        assert Workbook.query.filter_by(is_active=True).count() == 0
        assert Asset.query.count() == 0


def test_18_no_active_workbook_protection(auth_client):
    assert auth_client.get("/api/workbooks/guard-check").status_code == 423
    assert auth_client.get("/api/workbooks/guard-check").get_json()["error"] == NO_ACTIVE_WORKBOOK_MESSAGE


def test_19_expired_workbook_deletion(auth_client, app):
    wb_id = _upload(auth_client, build_xlsx_bytes(current_rows=[_sample_current_row()])).get_json()["workbook"]["id"]
    auth_client.post(f"/api/workbooks/{wb_id}/import", json={"confirmed": True})
    with app.app_context():
        wb = db.session.get(Workbook, wb_id)
        wb.expires_at = utc_now() - timedelta(minutes=1)
        db.session.commit()
    assert auth_client.get("/api/workbooks/guard-check").status_code == 423


def test_20_ten_day_retention_purge(auth_client, app):
    wb_id = _upload(auth_client, build_xlsx_bytes(current_rows=[_sample_current_row()])).get_json()["workbook"]["id"]
    auth_client.post(f"/api/workbooks/{wb_id}/import", json={"confirmed": True})
    with app.app_context():
        counts = purge_expired_data(reference=utc_now() + timedelta(days=11))
        assert counts["workbooks_purged"] >= 1
        assert Asset.query.count() == 0
        assert AuditLog.query.count() == 0


def test_21_prevention_of_expired_data_recovery(app):
    with app.app_context():
        backup = Path(app.config["BACKUP_DIR"]) / "old_backup.db"
        backup.write_bytes(b"old snapshot")
        old_ts = time.time() - (11 * 86400)
        os.utime(backup, (old_ts, old_ts))
        assert is_backup_eligible_for_restore(backup) is False
        purge_expired_data()
        assert not backup.exists()
