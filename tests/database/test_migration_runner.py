"""Unit tests for manual MySQL migration runner, registry, checksums, and safety gates (MOCKED)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from app.repositories.schema_version_repository import SchemaVersionRepository
from database.exceptions import MigrationError
from database.migration_registry import discover_migrations, split_sql_statements
from database.migration_runner import apply_migrations, plan_migrations


class _FakePool:
    def __init__(self) -> None:
        self.executed: list[str] = []
        self.tracking: dict[str, dict] = {}
        self.conn = MagicMock()
        self.conn.cursor.side_effect = self._new_cursor

    def _new_cursor(self):
        cur = MagicMock()
        cur.lastrowid = len(self.tracking) + 1
        cur.rowcount = 1
        cur._row = None

        def _exec(sql, params=None):
            self.executed.append(sql)
            if "FROM `schema_migrations` WHERE `version` = %s" in sql:
                cur._row = self.tracking.get(params[0])
            elif sql.startswith("INSERT INTO `schema_migrations`"):
                version, filename, checksum, status, err, ts = params
                self.tracking[version] = {
                    "id": len(self.tracking) + 1,
                    "version": version,
                    "filename": filename,
                    "checksum_sha256": checksum,
                    "status": status,
                    "error_message": err,
                    "executed_at": ts,
                }
            elif sql.startswith("UPDATE `schema_migrations`"):
                filename, checksum, status, err, ts, version = params
                self.tracking[version].update(
                    filename=filename,
                    checksum_sha256=checksum,
                    status=status,
                    error_message=err,
                    executed_at=ts,
                )
            elif "FAIL_HERE" in sql:
                raise RuntimeError("simulated DDL error")
            return 1

        cur.execute.side_effect = _exec
        cur.fetchone.side_effect = lambda: cur._row
        cur.fetchall.side_effect = lambda: list(self.tracking.values())
        return cur

    def acquire(self):
        return self.conn


class TestMigrationRunner(unittest.TestCase):
    def test_repo_migrations_discover_all_34_tables_offline(self):
        plan = plan_migrations()
        self.assertEqual(plan["total_files"], 7)
        self.assertEqual(plan["pending_count"], 7)
        self.assertFalse(plan["has_destructive"])
        total_creates = 0
        for spec in discover_migrations():
            total_creates += sum(
                1 for s in spec.statements if s.upper().startswith("CREATE TABLE IF NOT EXISTS")
            )
        self.assertEqual(total_creates, 34)

    def test_split_sql_statements_ignores_comments_and_quoted_semicolons(self):
        sql = """
        -- comment; ignored
        CREATE TABLE t1 (msg VARCHAR(50) DEFAULT 'a;b');
        /* block; comment */
        INSERT INTO t1 VALUES ('x;y');
        """
        stmts = split_sql_statements(sql)
        self.assertEqual(len(stmts), 2)
        self.assertIn("'a;b'", stmts[0])
        self.assertIn("'x;y'", stmts[1])

    def test_requires_confirm_backup_before_upgrade(self):
        pool = _FakePool()
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "001_init.sql").write_text("CREATE TABLE t1 (id INT);", encoding="utf-8")
            with self.assertRaises(MigrationError):
                apply_migrations(pool=pool, migrations_dir=Path(td), confirm_backup=False)
        self.assertEqual(pool.executed, [])

    def test_rejects_destructive_without_approval(self):
        pool = _FakePool()
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "001_drop.sql").write_text("DROP TABLE old_table;", encoding="utf-8")
            with self.assertRaises(MigrationError):
                apply_migrations(
                    pool=pool,
                    migrations_dir=Path(td),
                    confirm_backup=True,
                    approve_destructive=False,
                )

    def test_registers_checksum_and_rejects_modified_applied_migration(self):
        pool = _FakePool()
        with tempfile.TemporaryDirectory() as td:
            mig = Path(td) / "001_init.sql"
            mig.write_text("CREATE TABLE t1 (id INT);", encoding="utf-8")
            res = apply_migrations(pool=pool, migrations_dir=Path(td), confirm_backup=True)
            self.assertEqual(res["applied_versions"], ["001"])
            self.assertEqual(pool.tracking["001"]["status"], "APPLIED")

            # Mutate already-applied file -> must reject checksum drift
            mig.write_text("CREATE TABLE t1 (id INT, extra VARCHAR(20));", encoding="utf-8")
            with self.assertRaises(MigrationError):
                plan_migrations(
                    migrations_dir=Path(td),
                    version_repo=SchemaVersionRepository(pool=pool),
                )

    def test_failure_recorded_and_stops_safely(self):
        pool = _FakePool()
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "001_bad.sql").write_text("CREATE TABLE FAIL_HERE (id INT);", encoding="utf-8")
            (Path(td) / "002_never.sql").write_text("CREATE TABLE t2 (id INT);", encoding="utf-8")
            with self.assertRaises(MigrationError):
                apply_migrations(pool=pool, migrations_dir=Path(td), confirm_backup=True)
            self.assertEqual(pool.tracking["001"]["status"], "FAILED")
            self.assertNotIn("002", pool.tracking)


if __name__ == "__main__":
    unittest.main()
