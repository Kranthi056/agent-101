"""Unit tests for PendingUpdateRepository atomic conditional claiming (MOCKED)."""

from __future__ import annotations

import datetime as dt
import unittest

from app.repositories.pending_update_repository import PendingUpdateRepository
from database.exceptions import DatabaseQueryError


class _RecordingPendingRepo(PendingUpdateRepository):
    def __init__(self, rowcount: int = 1):
        super().__init__(pool=None)
        self.rowcount = rowcount
        self.calls: list[tuple[str, str, tuple]] = []

    def execute(self, sql, params=None, *, connection=None):
        self.calls.append(("exec", sql, tuple(params or ())))
        return self.rowcount


class TestPendingUpdateRepository(unittest.TestCase):
    def test_atomic_claim_guards_terminal_statuses_retention_and_version(self):
        repo = _RecordingPendingRepo(rowcount=1)
        now = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
        rc = repo.atomic_claim_status(
            15,
            "wb-1",
            updates={"processing_status": "APPLIED", "reviewer_id": 2},
            expected_version=4,
            now=now,
        )
        self.assertEqual(rc, 1)
        sql, params = repo.calls[0][1], repo.calls[0][2]
        self.assertIn("`processing_status` NOT IN (", sql)
        self.assertIn("`retention_status` = 'ACTIVE'", sql)
        self.assertIn("`scheduled_deletion_status` <> 'DELETED'", sql)
        self.assertIn("`version` = `version` + 1", sql)
        self.assertIn("`version` = %s", sql)
        self.assertEqual(params[-1], 4)

    def test_atomic_claim_rejects_disallowed_column(self):
        repo = _RecordingPendingRepo()
        with self.assertRaises(DatabaseQueryError):
            repo.atomic_claim_status(1, "wb-1", updates={"processing_status": "APPLIED", "proposed_value": "hack"})

    def test_atomic_claim_requires_processing_status(self):
        repo = _RecordingPendingRepo()
        with self.assertRaises(DatabaseQueryError):
            repo.atomic_claim_status(1, "wb-1", updates={"notes": "hi"})


if __name__ == "__main__":
    unittest.main()
