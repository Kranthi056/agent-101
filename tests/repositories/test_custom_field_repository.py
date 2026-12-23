"""Unit tests for CustomFieldRepository SQL JOINs and allowlists (MOCKED)."""

from __future__ import annotations

import datetime as dt
import unittest

from app.repositories.custom_field_repository import CustomFieldRepository
from database.exceptions import DatabaseQueryError


class _RecordingCFRepo(CustomFieldRepository):
    def __init__(self):
        super().__init__(pool=None)
        self.calls: list[tuple[str, str, tuple]] = []

    def fetch_one(self, sql, params=None, *, connection=None):
        self.calls.append(("one", sql, tuple(params or ())))
        return {
            "id": 2,
            "field_key": "cf_cost_center",
            "original_header": "Cost Center",
            "display_name": "Cost Center",
            "allowed_options_json": '["A","B"]',
            "sample_values_json": '["A"]',
            "notification_rules_json": "{}",
            "is_monitoring_enabled": 0,
        }

    def fetch_all(self, sql, params=None, *, connection=None):
        self.calls.append(("all", sql, tuple(params or ())))
        return []

    def execute_insert(self, sql, params=None, *, connection=None):
        self.calls.append(("insert", sql, tuple(params or ())))
        return 10

    def execute(self, sql, params=None, *, connection=None):
        self.calls.append(("exec", sql, tuple(params or ())))
        return 1


class TestCustomFieldRepository(unittest.TestCase):
    def test_find_definition_decodes_json_fields(self):
        repo = _RecordingCFRepo()
        defn = repo.find_definition_by_key("cf_cost_center")
        self.assertEqual(defn["allowed_options_json"], ["A", "B"])
        self.assertEqual(defn["sample_values_json"], ["A"])
        self.assertFalse(defn["is_monitoring_enabled"])

    def test_get_values_for_assets_uses_inner_join_and_retention(self):
        repo = _RecordingCFRepo()
        repo.get_values_for_assets([1, 2], approved_only=True)
        sql = repo.calls[0][1]
        self.assertIn("INNER JOIN `custom_field_definitions`", sql)
        self.assertIn("d.`status` = 'APPROVED'", sql)
        self.assertIn("v.`retention_status` = 'ACTIVE'", sql)
        self.assertIn("d.`retention_status` = 'ACTIVE'", sql)

    def test_update_definition_rejects_disallowed_column(self):
        repo = _RecordingCFRepo()
        with self.assertRaises(DatabaseQueryError):
            repo.update_definition(2, {"field_key": "tampered"})

    def test_archive_definition_disables_monitoring(self):
        repo = _RecordingCFRepo()
        repo.archive_definition(2)
        sql, params = repo.calls[0][1], repo.calls[0][2]
        self.assertIn("`status` = %s", sql)
        self.assertIn("`is_monitoring_enabled` = %s", sql)
        self.assertEqual(params[0], "ARCHIVED")
        self.assertEqual(params[1], 0)

    def test_upsert_value_requires_expires_at(self):
        repo = _RecordingCFRepo()
        with self.assertRaises(DatabaseQueryError):
            repo.upsert_value(workbook_id="wb-1", asset_id=1, field_definition_id=2, expires_at=None)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
