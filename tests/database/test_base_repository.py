"""Unit tests for BaseRepository parameterized SQL and identifier allowlist protection (MOCKED)."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from app.repositories.base_repository import BaseRepository
from database.exceptions import DatabaseQueryError


class _SampleRepo(BaseRepository):
    TABLE_NAME = "sample_items"
    ALLOWED_TABLES = frozenset({"sample_items"})
    ALLOWED_COLUMNS = frozenset({"id", "name", "status"})


class _FakePool:
    def __init__(self, row=None, rows=None, lastrowid=7, rowcount=1):
        self.cursor = MagicMock()
        self.cursor.fetchone.return_value = row
        self.cursor.fetchall.return_value = rows if rows is not None else []
        self.cursor.lastrowid = lastrowid
        self.cursor.rowcount = rowcount
        self.cursor.execute.return_value = rowcount
        self.cursor.executemany.return_value = rowcount
        self.conn = MagicMock()
        self.conn.cursor.return_value = self.cursor

    def acquire(self):
        return self.conn


class TestBaseRepository(unittest.TestCase):
    def test_fetch_one_returns_dict_and_uses_params(self):
        pool = _FakePool(row={"id": 1, "name": "example.com"})
        repo = _SampleRepo(pool=pool)
        result = repo.fetch_one(
            "SELECT `id`, `name` FROM `sample_items` WHERE `name` = %s",
            ("' OR 1=1 --",),
        )
        self.assertEqual(result, {"id": 1, "name": "example.com"})
        pool.cursor.execute.assert_called_once_with(
            "SELECT `id`, `name` FROM `sample_items` WHERE `name` = %s",
            ("' OR 1=1 --",),
        )
        pool.conn.commit.assert_not_called()
        pool.cursor.close.assert_called_once()
        pool.conn.close.assert_called_once()

    def test_fetch_all_execute_insert_and_many(self):
        pool = _FakePool(rows=[{"id": 1}, {"id": 2}], lastrowid=42, rowcount=2)
        repo = _SampleRepo(pool=pool)
        self.assertEqual(len(repo.fetch_all("SELECT `id` FROM `sample_items`")), 2)
        self.assertEqual(
            repo.execute_insert("INSERT INTO `sample_items` (`name`) VALUES (%s)", ("a",)),
            42,
        )
        self.assertEqual(
            repo.execute_many("INSERT INTO `sample_items` (`name`) VALUES (%s)", [("a",), ("b",)]),
            2,
        )
        self.assertEqual(repo.execute_many("INSERT INTO `sample_items` (`name`) VALUES (%s)", []), 0)

    def test_rejects_disallowed_table_and_column_identifiers(self):
        repo = _SampleRepo(pool=_FakePool())
        with self.assertRaises(DatabaseQueryError):
            repo.quote_table("users; DROP TABLE users;--")
        with self.assertRaises(DatabaseQueryError):
            repo.quote_table("users")
        with self.assertRaises(DatabaseQueryError):
            repo.quote_column("password_hash")
        with self.assertRaises(DatabaseQueryError):
            repo.build_where_eq({"id; --": 1})

    def test_build_where_eq_parameterizes_values_and_handles_null(self):
        repo = _SampleRepo(pool=_FakePool())
        clause, params = repo.build_where_eq({"id": 5, "name": None})
        self.assertEqual(clause, "`id` = %s AND `name` IS NULL")
        self.assertEqual(params, (5,))


if __name__ == "__main__":
    unittest.main()
