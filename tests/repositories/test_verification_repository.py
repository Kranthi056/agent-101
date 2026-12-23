"""Unit tests for VerificationRepository (MOCKED)."""

from __future__ import annotations

import datetime as dt
import unittest

from app.repositories.verification_repository import VerificationRepository
from database.exceptions import DatabaseQueryError


class _RecordingVerRepo(VerificationRepository):
    def __init__(self):
        super().__init__(pool=None)
        self.calls: list[tuple[str, str, tuple]] = []

    def execute_insert(self, sql, params=None, *, connection=None):
        self.calls.append(("insert", sql, tuple(params or ())))
        return 77

    def execute(self, sql, params=None, *, connection=None):
        self.calls.append(("exec", sql, tuple(params or ())))
        return 1

    def fetch_all(self, sql, params=None, *, connection=None):
        self.calls.append(("all", sql, tuple(params or ())))
        return [{"id": 1, "event_id": "REN-1", "extra_fields_json": "{}"}]


class TestVerificationRepository(unittest.TestCase):
    def test_rejects_invalid_renewal_type(self):
        repo = _RecordingVerRepo()
        with self.assertRaises(DatabaseQueryError):
            repo.create_verification_case(
                {
                    "case_code": "CASE-1",
                    "workbook_id": "wb-1",
                    "asset_id": 1,
                    "renewal_type": "DNS",
                    "expires_at": dt.datetime(2026, 12, 20),
                }
            )

    def test_list_renewal_events_enforces_10_day_retention(self):
        repo = _RecordingVerRepo()
        rows = repo.list_renewal_events_by_workbook("wb-1")
        self.assertEqual(len(rows), 1)
        sql = repo.calls[0][1]
        self.assertIn("`retention_status` = 'ACTIVE'", sql)
        self.assertIn("`scheduled_deletion_status` <> 'DELETED'", sql)
        self.assertIn("`expires_at` > %s", sql)

    def test_claim_case_checks_null_claim_token(self):
        repo = _RecordingVerRepo()
        repo.claim_case_for_worker(3, worker_id="w1", claim_token="tok-1")
        sql = repo.calls[0][1]
        self.assertIn("`claim_token` IS NULL", sql)
        self.assertIn("`attempt_count` = `attempt_count` + 1", sql)


if __name__ == "__main__":
    unittest.main()
