"""Unit tests for WorkbookRepository single-active ordering and retention (MOCKED)."""

from __future__ import annotations

import datetime as dt
import unittest

from app.repositories.workbook_repository import WorkbookRepository


class _RecordingWorkbookRepo(WorkbookRepository):
    def __init__(self):
        super().__init__(pool=None)
        self.calls: list[tuple[str, str, tuple]] = []

    def fetch_one(self, sql, params=None, *, connection=None):
        self.calls.append(("one", sql, tuple(params or ())))
        return {
            "id": "wb-1",
            "original_filename": "sites.xlsx",
            "is_active": 1,
            "sheet_names_json": '["Current"]',
            "validation_summary_json": '{"is_valid": true}',
            "last_import_summary_json": "{}",
            "parsed_payload_json": None,
        }

    def execute(self, sql, params=None, *, connection=None):
        self.calls.append(("exec", sql, tuple(params or ())))
        return 1

    def execute_insert(self, sql, params=None, *, connection=None):
        self.calls.append(("insert", sql, tuple(params or ())))
        return 1


class TestWorkbookRepository(unittest.TestCase):
    def test_get_active_workbook_filters_retention_and_deletion(self):
        repo = _RecordingWorkbookRepo()
        wb = repo.get_active_workbook()
        self.assertTrue(wb["is_active"])
        self.assertEqual(wb["sheet_names_json"], ["Current"])
        sql = repo.calls[0][1]
        self.assertIn("`is_active` = 1", sql)
        self.assertIn("`state` = 'ACTIVE'", sql)
        self.assertIn("`deletion_status` = 'NOT_DELETED'", sql)
        self.assertIn("`retention_status` = 'ACTIVE'", sql)

    def test_deactivate_sets_is_active_zero_and_clears_payload(self):
        repo = _RecordingWorkbookRepo()
        repo.deactivate_workbook("wb-old")
        sql = repo.calls[0][1]
        self.assertIn("`is_active` = 0", sql)
        self.assertIn("`parsed_payload_json` = NULL", sql)
        self.assertIn("`stored_filename` = NULL", sql)

    def test_activate_sets_is_active_one(self):
        repo = _RecordingWorkbookRepo()
        repo.activate_workbook("wb-new", last_import_summary={"mode": "INITIAL_IMPORT"})
        sql = repo.calls[0][1]
        self.assertIn("`is_active` = 1", sql)
        self.assertIn("`state` = 'ACTIVE'", sql)

    def test_set_system_workbook_state_uses_upsert(self):
        repo = _RecordingWorkbookRepo()
        repo.set_system_workbook_state("NO_ACTIVE_WORKBOOK")
        sql, params = repo.calls[0][1], repo.calls[0][2]
        self.assertIn("ON DUPLICATE KEY UPDATE", sql)
        self.assertEqual(params[0], "NO_ACTIVE_WORKBOOK")


if __name__ == "__main__":
    unittest.main()
