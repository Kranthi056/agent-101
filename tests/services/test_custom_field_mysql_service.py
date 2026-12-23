"""Unit tests for custom_field_mysql_service (MOCKED — no live MySQL server)."""

from __future__ import annotations

import datetime as dt
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from app.services.custom_field_mysql_service import (
    CustomFieldMySQLError,
    define_or_update_custom_field_mysql,
    get_custom_field_map_for_assets_mysql,
)


@contextmanager
def _fake_tx(pool=None):
    yield object()


class TestCustomFieldMySQLService(unittest.TestCase):
    def test_date_custom_field_cannot_auto_enable_monitoring_without_metadata(self):
        admin = SimpleNamespace(id=1, role="ADMIN", email="admin@example.com")
        existing = {
            "id": 3,
            "field_key": "cf_audit_due",
            "original_header": "Audit Due",
            "display_name": "Audit Due",
            "data_type": "date",
            "status": "APPROVED",
            "allowed_options_json": [],
            "sample_values_json": [],
            "notification_rules_json": {},
            "is_monitoring_enabled": False,
        }
        with (
            patch("app.services.custom_field_mysql_service.transaction", _fake_tx),
            patch("app.services.custom_field_mysql_service.CustomFieldRepository") as repo_cls,
        ):
            repo_cls.return_value.find_definition_by_id.return_value = existing
            with self.assertRaises(CustomFieldMySQLError) as ctx:
                define_or_update_custom_field_mysql(
                    pool=object(),
                    user=admin,
                    field_id=3,
                    payload={"is_monitoring_enabled": True},
                )
            self.assertEqual(ctx.exception.status_code, 400)

    def test_get_custom_field_map_returns_typed_display_values(self):
        rows = [
            {
                "asset_id": 10,
                "display_name": "Go-Live",
                "data_type": "date",
                "value_date": dt.date(2026, 5, 1),
            },
            {
                "asset_id": 10,
                "display_name": "Critical",
                "data_type": "boolean",
                "value_bool": 1,
            },
            {
                "asset_id": 10,
                "display_name": "Budget",
                "data_type": "currency",
                "value_number": 4500.5,
            },
        ]
        with patch("app.services.custom_field_mysql_service.CustomFieldRepository") as repo_cls:
            repo_cls.return_value.get_values_for_assets.return_value = rows
            out = get_custom_field_map_for_assets_mysql(pool=object(), asset_ids=[10], approved_only=True)
            self.assertEqual(out[10]["Go-Live"], "2026-05-01")
            self.assertTrue(out[10]["Critical"])
            self.assertEqual(out[10]["Budget"], 4500.5)


if __name__ == "__main__":
    unittest.main()
