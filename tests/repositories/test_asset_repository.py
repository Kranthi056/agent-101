"""Unit tests for AssetRepository (MOCKED cursor/pool — no live MySQL server)."""

from __future__ import annotations

import datetime as dt
import unittest

from app.repositories.asset_repository import AssetRepository
from database.exceptions import DatabaseQueryError


class _FakeCursor:
    def __init__(self, log: list[tuple[str, tuple]], fetch_one_val=None, fetch_all_val=None, rowcount=1, lastrowid=42):
        self._log = log
        self._fetch_one_val = fetch_one_val
        self._fetch_all_val = fetch_all_val if fetch_all_val is not None else []
        self.rowcount = rowcount
        self.lastrowid = lastrowid

    def execute(self, sql, params=None):
        self._log.append((sql, tuple(params) if params is not None else ()))
        return self.rowcount

    def fetchone(self):
        return self._fetch_one_val

    def fetchall(self):
        return list(self._fetch_all_val)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeConn:
    def __init__(self, log, cursor_factory):
        self._log = log
        self._cursor_factory = cursor_factory

    def cursor(self):
        return self._cursor_factory(self._log)


class _FakePool:
    def __init__(self, fetch_one_val=None, fetch_all_val=None, rowcount=1, lastrowid=42):
        self.log: list[tuple[str, tuple]] = []
        self.fetch_one_val = fetch_one_val
        self.fetch_all_val = fetch_all_val
        self.rowcount = rowcount
        self.lastrowid = lastrowid

    def acquire(self):
        return _FakeConn(
            self.log,
            lambda log: _FakeCursor(log, self.fetch_one_val, self.fetch_all_val, self.rowcount, self.lastrowid),
        )


class TestAssetRepository(unittest.TestCase):
    def test_find_by_code_enforces_retention_filters(self):
        pool = _FakePool(fetch_one_val={"id": 1, "asset_id": "AST-001", "extra_fields_json": '{"env":"prod"}'})
        repo = AssetRepository(pool=pool)
        now = dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.timezone.utc)
        row = repo.find_by_code("wb-1", "AST-001", now=now)
        self.assertIsNotNone(row)
        self.assertEqual(row["extra_fields_json"], {"env": "prod"})
        sql, params = pool.log[0]
        self.assertIn("`retention_status` = 'ACTIVE'", sql)
        self.assertIn("`scheduled_deletion_status` <> 'DELETED'", sql)
        self.assertIn("`expires_at` > %s", sql)
        self.assertEqual(params[0], "wb-1")
        self.assertEqual(params[1], "AST-001")

    def test_list_by_workbook_empty_scope_short_circuits(self):
        pool = _FakePool()
        repo = AssetRepository(pool=pool)
        rows = repo.list_by_workbook("wb-1", permitted_asset_codes=set())
        self.assertEqual(rows, [])
        self.assertEqual(pool.log, [])

    def test_list_by_workbook_escapes_like_and_applies_sort_allowlist(self):
        pool = _FakePool(fetch_all_val=[])
        repo = AssetRepository(pool=pool)
        repo.list_by_workbook("wb-1", search="foo%_bar", sort_by="DROP TABLE assets; --", sort_dir="desc")
        sql, params = pool.log[0]
        self.assertIn("ORDER BY `domain_or_subdomain` DESC", sql)
        self.assertIn("%foo\\%\\_bar%", params)

    def test_create_asset_rejects_unknown_column(self):
        repo = AssetRepository(pool=_FakePool())
        with self.assertRaises(DatabaseQueryError):
            repo.create_asset({"workbook_id": "wb-1", "asset_id": "A1", "domain_or_subdomain": "x.com", "expires_at": dt.datetime(2026, 12, 11), "bogus_col": 1})

    def test_update_preserves_immutable_original_domain_purchase_date(self):
        pool = _FakePool(
            fetch_one_val={
                "id": 7,
                "asset_id": "AST-007",
                "original_domain_purchase_date": dt.date(2020, 1, 15),
                "extra_fields_json": "{}",
            }
        )
        repo = AssetRepository(pool=pool)
        changed = repo.update_approved_fields(
            7,
            "wb-1",
            {
                "original_domain_purchase_date": dt.date(2026, 1, 1),
                "domain_purchase_date": dt.date(2026, 1, 1),
            },
        )
        self.assertEqual(changed, 0)
        # Only the SELECT check executed, no UPDATE issued
        self.assertEqual(len(pool.log), 1)
        self.assertTrue(pool.log[0][0].startswith("SELECT"))

    def test_update_supports_expected_version_optimistic_lock(self):
        pool = _FakePool(rowcount=1)
        repo = AssetRepository(pool=pool)
        changed = repo.update_approved_fields(7, "wb-1", {"ssl_provider": "DigiCert"}, expected_version=3)
        self.assertEqual(changed, 1)
        sql, params = pool.log[0]
        self.assertIn("`version` = `version` + 1", sql)
        self.assertIn("`version` = %s", sql)
        self.assertEqual(params[-1], 3)


if __name__ == "__main__":
    unittest.main()
