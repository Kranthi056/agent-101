"""Unit tests for asset_mysql_service (MOCKED — no live MySQL server)."""

from __future__ import annotations

import datetime as dt
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.services.asset_mysql_service import (
    AssetMySQLError,
    get_asset_detail_mysql,
    list_assets_mysql,
    serialize_asset_row_mysql,
)


class TestAssetMySQLService(unittest.TestCase):
    def test_independent_domain_and_ssl_statuses_in_ist(self):
        ref = dt.date(2026, 12, 1)
        asset = {
            "id": 1,
            "asset_id": "AST-001",
            "domain_or_subdomain": "example.co.in",
            "domain_expiry_date": dt.date(2026, 12, 10),  # 9 days -> Renewal Upcoming
            "domain_renewal_in_progress": False,
            "ssl_expiry_date": dt.date(2027, 6, 1),  # > 15 days -> Active
            "ssl_renewal_in_progress": False,
        }
        row = serialize_asset_row_mysql(asset, threshold_days=15, reference_date=ref)
        self.assertEqual(row["domain_status"], "Renewal Upcoming")
        self.assertEqual(row["domain_days_remaining"], 9)
        self.assertEqual(row["ssl_status"], "Active")
        self.assertEqual(row["domain_verification_status"], "Unverified")
        self.assertEqual(row["ssl_verification_status"], "Unverified")

    def test_renewal_in_progress_keeps_urgency_warning_separate(self):
        ref = dt.date(2026, 12, 1)
        asset = {
            "id": 2,
            "asset_id": "AST-002",
            "domain_or_subdomain": "urgent.example.com",
            "domain_expiry_date": dt.date(2026, 11, 28),  # overdue
            "domain_renewal_in_progress": True,
            "ssl_expiry_date": None,
            "ssl_renewal_in_progress": False,
        }
        row = serialize_asset_row_mysql(asset, threshold_days=15, reference_date=ref)
        self.assertEqual(row["domain_status"], "Renewal Progress")
        self.assertTrue(row["domain_urgency_warning"])
        self.assertEqual(row["domain_urgency_label"], "OVERDUE_IN_PROGRESS")
        self.assertEqual(row["ssl_status"], "Unknown")

    def test_viewer_cannot_access_unassigned_asset_detail(self):
        viewer = SimpleNamespace(id=42, role="VIEWER")
        with patch("app.services.asset_mysql_service.AssetAccessRepository") as access_cls:
            access_cls.return_value.user_has_asset_access.return_value = False
            with self.assertRaises(AssetMySQLError) as ctx:
                get_asset_detail_mysql(pool=object(), user=viewer, workbook_id="wb-1", asset_code="AST-999")
            self.assertEqual(ctx.exception.status_code, 403)

    def test_list_assets_matches_exact_api_contract(self):
        admin = SimpleNamespace(id=1, role="ADMIN")
        sample = [
            {
                "id": 10,
                "asset_id": "AST-010",
                "organisation": "GovOrg",
                "asset_type": "Domain",
                "domain_or_subdomain": "a.gov.in",
                "domain_expiry_date": dt.date(2027, 2, 1),
                "ssl_expiry_date": dt.date(2026, 12, 5),
            }
        ]
        with (
            patch("app.services.asset_mysql_service.AssetRepository") as asset_cls,
            patch("app.services.asset_mysql_service.WorkbookRepository") as wb_cls,
            patch("app.services.asset_mysql_service.get_custom_field_map_for_assets_mysql", return_value={10: {"Owner Team": "Platform"}}),
        ):
            asset_cls.return_value.list_by_workbook.return_value = sample
            wb_cls.return_value.get_system_setting.return_value = "15"
            res = list_assets_mysql(
                pool=object(),
                user=admin,
                workbook_id="wb-1",
                reference_date=dt.date(2026, 12, 1),
            )
            self.assertTrue(res["has_active_workbook"])
            self.assertEqual(res["total"], 1)
            self.assertEqual(res["threshold_days"], 15)
            self.assertEqual(res["facets"]["organisations"], ["GovOrg"])
            self.assertEqual(res["items"][0]["custom_fields"], {"Owner Team": "Platform"})
            self.assertEqual(res["items"][0]["domain_status"], "Active")
            self.assertEqual(res["items"][0]["ssl_status"], "Renewal Upcoming")


if __name__ == "__main__":
    unittest.main()
