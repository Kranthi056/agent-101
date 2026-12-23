"""Regression tests for asset permissions, independence, and unverified upload defaults (MOCKED)."""

from __future__ import annotations

import datetime as dt
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.services.asset_mysql_service import _get_permitted_codes_for_user, link_asset_parent_mysql, AssetMySQLError
from app.services.workbook_mysql_service import _build_asset_payload


class TestAssetPermissionsRegression(unittest.TestCase):
    def test_admin_gets_unrestricted_scope_and_viewer_gets_assigned_set(self):
        admin = SimpleNamespace(id=1, role="ADMIN")
        viewer = SimpleNamespace(id=2, role="VIEWER")
        self.assertIsNone(_get_permitted_codes_for_user(object(), admin))
        with patch("app.services.asset_mysql_service.AssetAccessRepository") as acc_cls:
            acc_cls.return_value.get_permitted_asset_codes_for_user.return_value = {"AST-001"}
            self.assertEqual(_get_permitted_codes_for_user(object(), viewer), {"AST-001"})

    def test_viewer_cannot_link_parent_domains(self):
        viewer = SimpleNamespace(id=2, role="VIEWER")
        with self.assertRaises(AssetMySQLError) as ctx:
            link_asset_parent_mysql(
                pool=object(), user=viewer, workbook_id="wb-1", child_asset_pk=2, parent_asset_pk=1
            )
        self.assertEqual(ctx.exception.status_code, 403)

    def test_uploaded_asset_never_marked_verified_on_upload(self):
        now = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
        exp = dt.datetime(2026, 12, 11, tzinfo=dt.timezone.utc)
        payload = _build_asset_payload(
            "wb-1",
            {
                "asset_id": "AST-001",
                "domain_or_subdomain": "example.co.in",
                "domain_purchase_date": "2020-05-10",
                "verification_status": "Verified",
                "domain_verification_status": "Verified",
                "ssl_verification_status": "Verified",
            },
            now,
            exp,
        )
        self.assertEqual(payload["domain_verification_status"], "Unverified")
        self.assertEqual(payload["ssl_verification_status"], "Unverified")
        self.assertEqual(payload["verification_status"], "Unverified")
        self.assertIsNone(payload["last_independently_verified_at"])
        self.assertEqual(payload["original_domain_purchase_date"], dt.date(2020, 5, 10))


if __name__ == "__main__":
    unittest.main()
