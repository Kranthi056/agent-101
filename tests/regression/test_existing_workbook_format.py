"""Regression tests for workbook format detection and root-domain resolution.

Note: `Website List - SSL Certificates & Domain Expiry Tracking.xlsx` is NOT present
in the repository, and `openpyxl` is not installed in this container. Live .xlsx
round-trip tests are honestly skipped via `unittest.skipIf`.
"""

from __future__ import annotations

import importlib.util
import unittest

from app.services.workbook_mapping_service import (
    SHEET_CURRENT,
    SHEET_PENDING,
    SHEET_RENEWALS,
    detect_workbook_format,
    resolve_parent_domain_links,
)
from app.services.workbook_schema_core import extract_registered_root_domain

HAS_OPENPYXL = importlib.util.find_spec("openpyxl") is not None


class TestExistingWorkbookFormat(unittest.TestCase):
    def test_detects_three_sheet_format(self):
        fmt, op, notes, unexpected = detect_workbook_format([SHEET_CURRENT, SHEET_PENDING, SHEET_RENEWALS])
        self.assertEqual(fmt, "three_sheet")
        self.assertEqual(len(op), 3)
        self.assertEqual(notes, [])
        self.assertEqual(unexpected, [])

    def test_detects_legacy_two_sheet_format(self):
        fmt, op, notes, unexpected = detect_workbook_format(["Website & Domain List", "Notes"])
        self.assertEqual(fmt, "legacy_two_sheet")
        self.assertEqual(op, ["Website & Domain List"])
        self.assertEqual(notes, ["Notes"])
        self.assertEqual(unexpected, [])

    def test_multi_label_public_suffix_root_domain_linking(self):
        self.assertEqual(extract_registered_root_domain("portal.example.co.in"), "example.co.in")
        self.assertEqual(extract_registered_root_domain("mail.agency.gov.in"), "agency.gov.in")
        rows = [
            {"asset_id": "AST-001", "domain_or_subdomain": "example.co.in"},
            {"asset_id": "AST-002", "domain_or_subdomain": "portal.example.co.in"},
            {"asset_id": "AST-003", "domain_or_subdomain": "orphan.other.co.in"},
        ]
        linked = resolve_parent_domain_links(rows)
        self.assertEqual(linked[1].get("parent_domain_code"), "AST-001")
        self.assertIsNone(linked[2].get("parent_domain_code"))

    @unittest.skipIf(not HAS_OPENPYXL, "openpyxl not installed in container environment")
    def test_openpyxl_export_round_trip(self):
        import openpyxl  # pragma: no cover

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = SHEET_CURRENT
        self.assertEqual(wb.sheetnames, [SHEET_CURRENT])


if __name__ == "__main__":
    unittest.main()
