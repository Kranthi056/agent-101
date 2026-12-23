"""Unit tests for workbook_mysql_service & pending_verification_mysql_service (MOCKED)."""

from __future__ import annotations

import datetime as dt
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from app.services.pending_verification_mysql_service import (
    PendingVerificationError,
    apply_pending_action_mysql,
)
from app.services.workbook_mysql_service import (
    WorkbookMySQLError,
    _sanitize_excel_cell,
    build_merge_preview_dict,
    build_replacement_preview_dict,
    replace_active_workbook_mysql,
)


@contextmanager
def _fake_tx(pool=None):
    yield object()


class TestWorkbookMySQLService(unittest.TestCase):
    def test_sanitize_excel_cell_blocks_formula_injection(self):
        self.assertEqual(_sanitize_excel_cell("=CMD|' /C calc'!A0"), "'=CMD|' /C calc'!A0")
        self.assertEqual(_sanitize_excel_cell("+1+1"), "'+1+1")
        self.assertEqual(_sanitize_excel_cell("@SUM(A1)"), "'@SUM(A1)")
        self.assertEqual(_sanitize_excel_cell("-5"), "'-5")
        self.assertEqual(_sanitize_excel_cell("normal"), "normal")
        self.assertEqual(_sanitize_excel_cell(42), 42)

    def test_merge_preview_skips_immutable_purchase_date_conflict(self):
        existing = [
            {
                "asset_id": "AST-001",
                "domain_purchase_date": dt.date(2020, 1, 1),
                "original_domain_purchase_date": dt.date(2020, 1, 1),
                "ssl_provider": None,
            }
        ]
        incoming = {
            "current": [
                {
                    "asset_id": "AST-001",
                    "domain_purchase_date": "2026-01-01",
                    "ssl_provider": "Let's Encrypt",
                }
            ],
            "pending": [],
            "renewals": [],
        }
        diff = build_merge_preview_dict(existing, [], incoming)
        conflict_fields = [c["field"] for c in diff["conflicts"]]
        self.assertNotIn("domain_purchase_date", conflict_fields)
        self.assertEqual(diff["counts"]["safe_fills"], 1)

    def test_replace_deactivates_old_before_activating_new(self):
        events: list[str] = []
        old_wb = {
            "id": "wb-old",
            "original_filename": "old.xlsx",
            "state": "ACTIVE",
            "is_active": True,
            "stored_filename": None,
            "expires_at": dt.datetime(2026, 12, 20, tzinfo=dt.timezone.utc),
        }
        new_wb = {
            "id": "wb-new",
            "original_filename": "new.xlsx",
            "state": "READY_FOR_IMPORT",
            "validation_status": "PASSED",
            "is_active": False,
            "stored_filename": None,
            "parsed_payload_json": {"parsed_data": {"current": [], "pending": [], "renewals": []}, "guidance_entries": []},
            "expires_at": dt.datetime(2026, 12, 20, tzinfo=dt.timezone.utc),
        }
        with (
            patch("app.services.workbook_mysql_service.transaction", _fake_tx),
            patch("app.services.workbook_mysql_service.require_active_workbook_mysql", return_value=old_wb),
            patch("app.services.workbook_mysql_service.get_workbook_by_id_mysql", return_value=new_wb),
            patch("app.services.workbook_mysql_service.WorkbookRepository") as wb_cls,
            patch("app.services.workbook_mysql_service.AssetRepository"),
            patch("app.services.workbook_mysql_service.PendingUpdateRepository"),
            patch("app.services.workbook_mysql_service.VerificationRepository"),
        ):
            wb_cls.return_value.deactivate_workbook.side_effect = lambda *a, **k: events.append("deactivate") or 1
            wb_cls.return_value.activate_workbook.side_effect = lambda *a, **k: events.append("activate") or 1
            wb_cls.return_value.find_by_id.return_value = {**new_wb, "is_active": True, "state": "ACTIVE"}

            res = replace_active_workbook_mysql(
                pool=object(), workbook_id="wb-new", actor_email="admin@example.com", confirmed=True
            )
            self.assertEqual(events, ["deactivate", "activate"])
            self.assertTrue(res["is_active"])

    def test_replace_requires_explicit_confirmation(self):
        with self.assertRaises(WorkbookMySQLError) as ctx:
            replace_active_workbook_mysql(pool=object(), workbook_id="wb-new", actor_email="admin@example.com", confirmed=False)
        self.assertEqual(ctx.exception.status_code, 400)

    def test_replacement_preview_counts_added_removed_changed(self):
        existing_assets = [
            {"asset_id": "AST-001", "organisation": "OrgA", "domain_or_subdomain": "a.com"},
            {"asset_id": "AST-002", "organisation": "OrgA", "domain_or_subdomain": "b.com"},
        ]
        incoming = {
            "current": [
                {"asset_id": "AST-001", "organisation": "OrgB", "domain_or_subdomain": "a.com"},
                {"asset_id": "AST-003", "organisation": "OrgC", "domain_or_subdomain": "c.com"},
            ],
            "pending": [],
            "renewals": [],
        }
        diff = build_replacement_preview_dict(existing_assets, [], [], incoming)
        self.assertEqual(diff["added_count"], 1)
        self.assertEqual(diff["removed_count"], 1)
        self.assertEqual(diff["changed_count"], 1)

    def test_pending_action_blocks_self_approval(self):
        reviewer = SimpleNamespace(id=7, role="ADMIN", email="same@example.com")
        pending = {
            "id": 12,
            "update_id": "UPD-12",
            "target_asset_code": "AST-001",
            "processing_status": "PENDING_CONFIRMATION",
            "submitted_by_user_id": 7,
            "sender_identity": "same@example.com",
        }
        with (
            patch("app.services.pending_verification_mysql_service.transaction", _fake_tx),
            patch("app.services.pending_verification_mysql_service.PendingUpdateRepository") as p_cls,
        ):
            p_cls.return_value.find_by_id.return_value = pending
            with self.assertRaises(PendingVerificationError) as ctx:
                apply_pending_action_mysql(
                    pool=object(),
                    user=reviewer,
                    workbook_id="wb-1",
                    pending_id=12,
                    action="APPROVE",
                )
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertEqual(ctx.exception.code, "SELF_APPROVAL_FORBIDDEN")


if __name__ == "__main__":
    unittest.main()
