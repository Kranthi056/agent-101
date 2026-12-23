"""Unit tests for AssetAccessRepository XOR ownership constraint (MOCKED)."""

from __future__ import annotations

import datetime as dt
import unittest

from app.repositories.asset_access_repository import AssetAccessRepository, _validate_xor_subject
from database.exceptions import DatabaseQueryError


class _RecordingAccessRepo(AssetAccessRepository):
    def __init__(self):
        super().__init__(pool=None)
        self.calls: list[tuple[str, str, tuple]] = []

    def execute_insert(self, sql, params=None, *, connection=None):
        self.calls.append(("insert", sql, tuple(params or ())))
        return 11

    def execute(self, sql, params=None, *, connection=None):
        self.calls.append(("exec", sql, tuple(params or ())))
        return 1

    def fetch_all(self, sql, params=None, *, connection=None):
        self.calls.append(("all", sql, tuple(params or ())))
        return [{"asset_code": "AST-001"}, {"asset_code": "AST-002"}]

    def fetch_one(self, sql, params=None, *, connection=None):
        self.calls.append(("one", sql, tuple(params or ())))
        return {"id": 1}


class TestAssetAccessRepository(unittest.TestCase):
    def test_xor_validation_rejects_both_or_neither(self):
        with self.assertRaises(DatabaseQueryError):
            _validate_xor_subject(None, None)
        with self.assertRaises(DatabaseQueryError):
            _validate_xor_subject(1, 2)
        _validate_xor_subject(1, None)
        _validate_xor_subject(None, 2)

    def test_grant_user_access_sets_contact_id_null(self):
        repo = _RecordingAccessRepo()
        exp = dt.datetime(2026, 12, 20, tzinfo=dt.timezone.utc)
        row_id = repo.grant_user_access(user_id=5, asset_code="AST-001", expires_at=exp, access_level="READ")
        self.assertEqual(row_id, 11)
        kind, sql, params = repo.calls[0]
        self.assertEqual(kind, "insert")
        self.assertIn("VALUES (%s, NULL,", sql)
        self.assertEqual(params[0], 5)
        self.assertEqual(params[2], "AST-001")

    def test_grant_contact_access_sets_user_id_null(self):
        repo = _RecordingAccessRepo()
        exp = dt.datetime(2026, 12, 20, tzinfo=dt.timezone.utc)
        repo.grant_contact_access(contact_id=9, asset_code="AST-002", expires_at=exp, access_level="UPDATE")
        kind, sql, params = repo.calls[0]
        self.assertEqual(kind, "insert")
        self.assertIn("VALUES (NULL, %s,", sql)
        self.assertEqual(params[0], 9)

    def test_rejects_invalid_access_level(self):
        repo = _RecordingAccessRepo()
        with self.assertRaises(DatabaseQueryError):
            repo.grant_user_access(user_id=1, asset_code="AST-001", expires_at=dt.datetime(2026, 12, 20), access_level="SUPER")

    def test_get_permitted_asset_codes_filters_retention(self):
        repo = _RecordingAccessRepo()
        codes = repo.get_permitted_asset_codes_for_user(3)
        self.assertEqual(codes, {"AST-001", "AST-002"})
        self.assertIn("`retention_status` = 'ACTIVE'", repo.calls[0][1])
        self.assertIn("`expires_at` > %s", repo.calls[0][1])


if __name__ == "__main__":
    unittest.main()
