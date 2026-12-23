"""Phase 3.1 unit tests for retention_mysql_service covering all 31 tables + schema_migrations."""

from __future__ import annotations

import datetime as dt
import unittest

from app.services.retention_mysql_service import (
    EXEMPT_METADATA_TABLES,
    RETENTION_TABLE_ORDER,
    TECHNICAL_SETTING_KEYS,
    _purge_where_clause,
    purge_expired_data_mysql,
)


class _FakeCursor:
    def __init__(self, rowcounts: dict[str, int] | None = None) -> None:
        self.queries: list[tuple[str, tuple]] = []
        self._rowcounts = rowcounts or {}
        self.rowcount = 0
        self._last_sql = ""

    def execute(self, sql: str, params=()) -> None:
        self.queries.append((sql, tuple(params)))
        self._last_sql = sql
        self.rowcount = 0
        for table, cnt in self._rowcounts.items():
            if f"DELETE FROM `{table}`" in sql:
                self.rowcount = cnt
                self._rowcounts[table] = 0
                break

    def fetchone(self):
        return None

    def close(self) -> None:
        pass


class _FakeConn:
    def __init__(self, cursor: _FakeCursor) -> None:
        self._cursor = cursor

    def cursor(self):
        return self._cursor

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        pass


class _FakePool:
    def __init__(self, cursor: _FakeCursor) -> None:
        self._cursor = cursor

    def acquire(self):
        return _FakeConn(self._cursor)


class TestRetentionMySQLService(unittest.TestCase):
    def test_covers_all_34_application_tables_and_exempts_schema_migrations(self) -> None:
        tables = [name for name, _ in RETENTION_TABLE_ORDER]
        self.assertEqual(len(tables), 34)
        self.assertEqual(len(set(tables)), 34)
        self.assertIn("background_jobs", tables)
        self.assertIn("firebase_user_mappings", tables)
        self.assertIn("user_notification_preferences", tables)
        self.assertIn("auth_email_otps", tables)
        self.assertIn("renewal_events", tables)
        self.assertIn("audit_logs", tables)
        self.assertIn("users", tables)
        self.assertNotIn("schema_migrations", tables)
        self.assertIn("schema_migrations", EXEMPT_METADATA_TABLES)
        self.assertLess(tables.index("firebase_user_mappings"), tables.index("users"))
        self.assertLess(tables.index("user_notification_preferences"), tables.index("users"))
        # Child-before-parent check
        self.assertLess(tables.index("background_jobs"), tables.index("monitoring_runs"))
        self.assertLess(tables.index("background_jobs"), tables.index("assets"))
        self.assertLess(tables.index("asset_custom_field_values"), tables.index("assets"))
        self.assertLess(tables.index("renewal_events"), tables.index("workbooks"))
        self.assertLess(tables.index("push_delivery_records"), tables.index("push_subscriptions"))
        self.assertLess(tables.index("auth_email_otps"), tables.index("users"))

    def test_scheduler_lease_and_system_settings_guards(self) -> None:
        ref = dt.datetime(2026, 2, 1, 0, 0, 0)
        lease_where, lease_params = _purge_where_clause("scheduler_leases", ref)
        self.assertIn("worker_state", lease_where)
        self.assertIn("lease_expires_at", lease_where)
        self.assertEqual(lease_params, (ref, ref))

        set_where, set_params = _purge_where_clause("system_settings", ref)
        self.assertIn("NOT IN", set_where)
        self.assertEqual(set_params[1:], TECHNICAL_SETTING_KEYS)

    def test_purge_executes_all_tables_when_auth_extensions_enabled(self) -> None:
        cur = _FakeCursor(
            rowcounts={"renewal_events": 4, "auth_email_otps": 2, "audit_logs": 3, "background_jobs": 5}
        )
        pool = _FakePool(cur)
        result = purge_expired_data_mysql(
            pool=pool,
            reference=dt.datetime(2026, 2, 1, 0, 0, 0, tzinfo=dt.timezone.utc),
            include_auth_extensions=True,
            batch_size=100,
        )
        self.assertEqual(result["renewals_purged"], 4)
        self.assertEqual(result["auth_email_otps_purged"], 2)
        self.assertEqual(result["audit_purged"], 3)
        self.assertEqual(result["background_jobs_purged"], 5)
        self.assertEqual(result["total_db_purged"], 14)
        delete_sqls = [sql for sql, _ in cur.queries if sql.startswith("DELETE FROM `")]
        self.assertEqual(len(delete_sqls), 34)


if __name__ == "__main__":
    unittest.main()
