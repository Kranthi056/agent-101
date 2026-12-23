"""Regression tests for workbook export columns and viewer redaction contracts (MOCKED)."""

from __future__ import annotations

import datetime as dt
import unittest

from app.services.workbook_mapping_service import (
    CURRENT_EXPORT_COLUMNS,
    PENDING_EXPORT_COLUMNS,
    RENEWALS_EXPORT_COLUMNS,
    SHEET_CURRENT,
    SHEET_PENDING,
    SHEET_RENEWALS,
)
from app.services.workbook_mysql_service import redact_workbook_summary_for_viewer, workbook_to_summary_dict


class TestWorkbookContracts(unittest.TestCase):
    def test_canonical_sheet_names_and_column_counts(self):
        self.assertEqual(SHEET_CURRENT, "Current")
        self.assertEqual(SHEET_PENDING, "Updated / Pending Verification")
        self.assertEqual(SHEET_RENEWALS, "All Renewals / History")
        self.assertEqual(len(CURRENT_EXPORT_COLUMNS), 33)
        self.assertEqual(len(PENDING_EXPORT_COLUMNS), 19)
        self.assertEqual(len(RENEWALS_EXPORT_COLUMNS), 17)

    def test_viewer_summary_redacts_uploader_and_validation_details(self):
        wb = {
            "id": "wb-1",
            "original_filename": "sites.xlsx",
            "state": "ACTIVE",
            "validation_status": "PASSED",
            "import_status": "IMPORTED",
            "is_active": True,
            "uploaded_by": "secret-admin@example.com",
            "validation_summary_json": {"errors": ["internal"]},
            "expires_at": dt.datetime(2026, 12, 20, tzinfo=dt.timezone.utc),
            "retention_status": "ACTIVE",
        }
        full = workbook_to_summary_dict(wb)
        redacted = redact_workbook_summary_for_viewer(full)
        self.assertIsNotNone(redacted)
        self.assertNotIn("uploaded_by", redacted)
        self.assertNotIn("validation_summary", redacted)
        self.assertEqual(redacted["state"], "ACTIVE")
        self.assertIsNone(redact_workbook_summary_for_viewer(None))


if __name__ == "__main__":
    unittest.main()
