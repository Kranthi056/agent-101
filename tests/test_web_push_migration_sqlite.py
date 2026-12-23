"""Isolated pure-stdlib SQLite 3.40+ migration chain tests for Prompt 12.2.

Executes the REAL Python `upgrade()` and `downgrade()` functions from
`migrations/versions/0001_*.py` through `0011_web_push_xor_constraints.py`
against temporary SQLite databases using a minimal test-only `alembic.op` /
`sqlalchemy` shim (used only when Flask/Alembic/SQLAlchemy are not installed
in the runtime environment).

NOTE: This validates actual SQLite DDL, indexes, foreign keys, unique
constraints, XOR CHECK constraints, pre-flight row validation, data
preservation across batch rebuilds, and downgrade behavior inside real
SQLite. It does NOT replace running `flask db upgrade` once Flask-Migrate
and Alembic are installed in a deployment environment.
"""

from __future__ import annotations

import contextlib
import importlib.util
import re
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
VERSIONS_DIR = REPO_ROOT / "migrations" / "versions"


# ---------------------------------------------------------------------------
# Minimal test-only SQLAlchemy / Alembic shim backed by real stdlib sqlite3
# ---------------------------------------------------------------------------


class _SqlExpr:
    def __init__(self, sql: str):
        self.sql = sql

    def __str__(self) -> str:
        return self.sql


class _ColType:
    def __init__(self, sql_type: str):
        self.sql_type = sql_type


class _Column:
    def __init__(self, name: str, col_type: Any, *args: Any, **kwargs: Any):
        self.name = name
        self.col_type = col_type.sql_type if isinstance(col_type, _ColType) else str(col_type)
        self.primary_key = bool(kwargs.get("primary_key", False))
        self.nullable = bool(kwargs.get("nullable", True))
        self.server_default = kwargs.get("server_default")
        self.unique = bool(kwargs.get("unique", False))
        self.foreign_keys: list[_ForeignKey] = [a for a in args if isinstance(a, _ForeignKey)]


class _ForeignKey:
    def __init__(self, target: str, name: str | None = None, ondelete: str | None = None):
        self.target = target
        self.name = name
        self.ondelete = ondelete


class _ForeignKeyConstraint:
    def __init__(self, columns: list[str], refcolumns: list[str], name: str | None = None, ondelete: str | None = None):
        self.columns = list(columns)
        self.refcolumns = list(refcolumns)
        self.name = name
        self.ondelete = ondelete


class _UniqueConstraint:
    def __init__(self, *columns: str, name: str | None = None):
        self.columns = list(columns)
        self.name = name


class _CheckConstraint:
    def __init__(self, sqltext: Any, name: str | None = None):
        self.sqltext = str(sqltext)
        self.name = name


def _format_default(val: Any) -> str:
    if isinstance(val, _SqlExpr):
        return val.sql
    if isinstance(val, bool):
        return "1" if val else "0"
    if isinstance(val, (int, float)):
        return str(val)
    text = str(val)
    if re.fullmatch(r"-?\d+(\.\d+)?", text):
        return text
    return "'" + text.replace("'", "''") + "'"


def _col_sql(col: _Column) -> str:
    parts = [f'"{col.name}"', col.col_type]
    if col.primary_key:
        parts.append("PRIMARY KEY")
    elif not col.nullable:
        parts.append("NOT NULL")
    if col.unique:
        parts.append("UNIQUE")
    if col.server_default is not None:
        parts.append(f"DEFAULT {_format_default(col.server_default)}")
    for fk in col.foreign_keys:
        ref_table, ref_col = fk.target.split(".", 1)
        clause = f'REFERENCES "{ref_table}" ("{ref_col}")'
        if fk.ondelete:
            clause += f" ON DELETE {fk.ondelete}"
        parts.append(clause)
    return " ".join(parts)


class _Result:
    def __init__(self, cur: sqlite3.Cursor):
        self._rows = cur.fetchall()

    def scalar(self) -> Any:
        return self._rows[0][0] if self._rows else None

    def fetchall(self) -> list[tuple]:
        return self._rows


class _Dialect:
    name = "sqlite"


class _Bind:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.dialect = _Dialect()

    def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> _Result:
        sql = str(stmt)
        if params:
            cur = self.conn.execute(sql, params)
        else:
            cur = self.conn.execute(sql)
        return _Result(cur)


class _TableMeta:
    def __init__(self, name: str):
        self.name = name
        self.columns: list[_Column] = []
        self.fks: list[_ForeignKeyConstraint] = []
        self.uniques: list[_UniqueConstraint] = []
        self.checks: list[_CheckConstraint] = []
        self.indexes: list[tuple[str, list[str], bool]] = []


class _BatchOp:
    def __init__(self, harness: "_SqliteMigrationHarness", table_name: str):
        self.h = harness
        self.table_name = table_name
        self.ops: list[tuple[str, Any]] = []

    def add_column(self, col: _Column) -> None:
        self.ops.append(("add_column", col))

    def drop_column(self, col_name: str) -> None:
        self.ops.append(("drop_column", col_name))

    def alter_column(self, col_name: str, **kwargs: Any) -> None:
        self.ops.append(("alter_column", (col_name, kwargs)))

    def create_foreign_key(self, name: str, referent_table: str, local_cols: list[str], remote_cols: list[str], **kwargs: Any) -> None:
        self.ops.append(("create_fk", _ForeignKeyConstraint(local_cols, [f"{referent_table}.{c}" for c in remote_cols], name=name, ondelete=kwargs.get("ondelete"))))

    def create_unique_constraint(self, name: str, columns: list[str]) -> None:
        self.ops.append(("create_unique", _UniqueConstraint(*columns, name=name)))

    def create_check_constraint(self, name: str, condition: Any) -> None:
        self.ops.append(("create_check", _CheckConstraint(condition, name=name)))

    def drop_constraint(self, name: str, type_: str | None = None) -> None:
        self.ops.append(("drop_constraint", (name, type_)))

    def create_index(self, name: str, columns: list[str], unique: bool = False) -> None:
        self.ops.append(("create_index", (name, list(columns), unique)))

    def drop_index(self, name: str) -> None:
        self.ops.append(("drop_index", name))


class _SqliteMigrationHarness:
    """Tracks full declarative schema alongside real SQLite DDL for batch rebuilds."""

    def __init__(self, db_path: Path):
        self.conn = sqlite3.connect(str(db_path))
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.bind = _Bind(self.conn)
        self.tables: dict[str, _TableMeta] = {}

    def close(self) -> None:
        self.conn.close()

    def _emit_create_table(self, meta: _TableMeta, *, table_name: str | None = None) -> str:
        name = table_name or meta.name
        items: list[str] = [_col_sql(c) for c in meta.columns]
        for uq in meta.uniques:
            cols = ", ".join(f'"{c}"' for c in uq.columns)
            prefix = f'CONSTRAINT "{uq.name}" ' if uq.name else ""
            items.append(f"{prefix}UNIQUE ({cols})")
        for ck in meta.checks:
            prefix = f'CONSTRAINT "{ck.name}" ' if ck.name else ""
            items.append(f"{prefix}CHECK ({ck.sqltext})")
        for fk in meta.fks:
            lcols = ", ".join(f'"{c}"' for c in fk.columns)
            ref_table = fk.refcolumns[0].split(".", 1)[0]
            rcols = ", ".join(f'"{rc.split(".", 1)[1]}"' for rc in fk.refcolumns)
            prefix = f'CONSTRAINT "{fk.name}" ' if fk.name else ""
            clause = f'{prefix}FOREIGN KEY ({lcols}) REFERENCES "{ref_table}" ({rcols})'
            if fk.ondelete:
                clause += f" ON DELETE {fk.ondelete}"
            items.append(clause)
        return f'CREATE TABLE "{name}" (\n  ' + ",\n  ".join(items) + "\n)"

    def create_table(self, name: str, *elements: Any, **kwargs: Any) -> None:
        meta = _TableMeta(name)
        for el in elements:
            if isinstance(el, _Column):
                meta.columns.append(el)
            elif isinstance(el, _UniqueConstraint):
                meta.uniques.append(el)
            elif isinstance(el, _CheckConstraint):
                meta.checks.append(el)
            elif isinstance(el, _ForeignKeyConstraint):
                meta.fks.append(el)
        self.tables[name] = meta
        self.conn.execute(self._emit_create_table(meta))

    def drop_table(self, name: str) -> None:
        self.tables.pop(name, None)
        self.conn.execute(f'DROP TABLE IF EXISTS "{name}"')

    def create_index(self, name: str, table_name: str, columns: list[str], unique: bool = False, **kwargs: Any) -> None:
        meta = self.tables[table_name]
        meta.indexes = [idx for idx in meta.indexes if idx[0] != name]
        meta.indexes.append((name, list(columns), bool(unique)))
        uniq_sql = "UNIQUE " if unique else ""
        cols = ", ".join(f'"{c}"' for c in columns)
        where_sql = ""
        if kwargs.get("sqlite_where") is not None:
            where_sql = f" WHERE {kwargs['sqlite_where']}"
        self.conn.execute(f'CREATE {uniq_sql}INDEX "{name}" ON "{table_name}" ({cols}){where_sql}')

    def drop_index(self, name: str, table_name: str | None = None) -> None:
        if table_name and table_name in self.tables:
            self.tables[table_name].indexes = [idx for idx in self.tables[table_name].indexes if idx[0] != name]
        self.conn.execute(f'DROP INDEX IF EXISTS "{name}"')

    def execute(self, stmt: Any) -> None:
        self.conn.execute(str(stmt))

    @contextlib.contextmanager
    def batch_alter_table(self, table_name: str, schema: str | None = None):
        batch = _BatchOp(self, table_name)
        yield batch
        meta = self.tables[table_name]
        old_cols = [c.name for c in meta.columns]
        new_meta = _TableMeta(table_name)
        new_meta.columns = list(meta.columns)
        new_meta.fks = list(meta.fks)
        new_meta.uniques = list(meta.uniques)
        new_meta.checks = list(meta.checks)
        new_meta.indexes = list(meta.indexes)

        for kind, payload in batch.ops:
            if kind == "add_column":
                new_meta.columns.append(payload)
            elif kind == "drop_column":
                new_meta.columns = [c for c in new_meta.columns if c.name != payload]
                new_meta.indexes = [
                    (n, cols, uq) for n, cols, uq in new_meta.indexes if payload not in cols
                ]
            elif kind == "alter_column":
                col_name, kw = payload
                for i, c in enumerate(new_meta.columns):
                    if c.name == col_name:
                        updated = _Column(
                            c.name,
                            kw.get("type_", c.col_type),
                            primary_key=c.primary_key,
                            nullable=kw.get("nullable", c.nullable),
                            server_default=kw.get("server_default", c.server_default),
                            unique=c.unique,
                        )
                        updated.foreign_keys = c.foreign_keys
                        new_meta.columns[i] = updated
            elif kind == "create_fk":
                new_meta.fks.append(payload)
            elif kind == "create_unique":
                new_meta.uniques.append(payload)
            elif kind == "create_check":
                new_meta.checks.append(payload)
            elif kind == "drop_constraint":
                cname, ctype = payload
                if ctype == "check":
                    new_meta.checks = [ck for ck in new_meta.checks if ck.name != cname]
                elif ctype == "unique":
                    new_meta.uniques = [uq for uq in new_meta.uniques if uq.name != cname]
                elif ctype == "foreignkey":
                    new_meta.fks = [fk for fk in new_meta.fks if fk.name != cname]
                else:
                    new_meta.checks = [ck for ck in new_meta.checks if ck.name != cname]
                    new_meta.uniques = [uq for uq in new_meta.uniques if uq.name != cname]
                    new_meta.fks = [fk for fk in new_meta.fks if fk.name != cname]
            elif kind == "create_index":
                name, cols, uq = payload
                new_meta.indexes = [idx for idx in new_meta.indexes if idx[0] != name]
                new_meta.indexes.append((name, cols, uq))
            elif kind == "drop_index":
                new_meta.indexes = [idx for idx in new_meta.indexes if idx[0] != payload]

        tmp_name = f"_alembic_tmp_{table_name}"
        self.conn.execute(f'DROP TABLE IF EXISTS "{tmp_name}"')
        self.conn.execute(self._emit_create_table(new_meta, table_name=tmp_name))

        common_cols = [c.name for c in new_meta.columns if c.name in old_cols]
        col_list = ", ".join(f'"{c}"' for c in common_cols)
        self.conn.execute(f'INSERT INTO "{tmp_name}" ({col_list}) SELECT {col_list} FROM "{table_name}"')
        self.conn.execute(f'DROP TABLE "{table_name}"')
        self.conn.execute(f'ALTER TABLE "{tmp_name}" RENAME TO "{table_name}"')
        for idx_name, idx_cols, idx_uq in new_meta.indexes:
            uniq_sql = "UNIQUE " if idx_uq else ""
            cols = ", ".join(f'"{c}"' for c in idx_cols)
            self.conn.execute(f'CREATE {uniq_sql}INDEX IF NOT EXISTS "{idx_name}" ON "{table_name}" ({cols})')
        self.tables[table_name] = new_meta

    def make_modules(self) -> tuple[types.ModuleType, types.ModuleType]:
        sa_mod = types.ModuleType("sqlalchemy")
        sa_mod.Column = _Column
        sa_mod.ForeignKey = _ForeignKey
        sa_mod.ForeignKeyConstraint = _ForeignKeyConstraint
        sa_mod.UniqueConstraint = _UniqueConstraint
        sa_mod.CheckConstraint = _CheckConstraint
        sa_mod.Integer = lambda *a, **k: _ColType("INTEGER")
        sa_mod.Boolean = lambda *a, **k: _ColType("BOOLEAN")
        sa_mod.Text = lambda *a, **k: _ColType("TEXT")
        sa_mod.JSON = lambda *a, **k: _ColType("TEXT")
        sa_mod.Date = lambda *a, **k: _ColType("DATE")
        sa_mod.DateTime = lambda *a, **k: _ColType("DATETIME")
        sa_mod.Numeric = lambda *a, **k: _ColType("NUMERIC")
        sa_mod.Float = lambda *a, **k: _ColType("REAL")
        sa_mod.String = lambda length=None, **k: _ColType(f"VARCHAR({length})" if length else "VARCHAR")
        sa_mod.text = lambda s: _SqlExpr(s)
        sa_mod.true = lambda: _SqlExpr("1")
        sa_mod.false = lambda: _SqlExpr("0")

        op_mod = types.ModuleType("alembic.op")
        op_mod.get_bind = lambda: self.bind
        op_mod.create_table = self.create_table
        op_mod.drop_table = self.drop_table
        op_mod.create_index = self.create_index
        op_mod.drop_index = self.drop_index
        op_mod.execute = self.execute
        op_mod.batch_alter_table = self.batch_alter_table
        op_mod.add_column = lambda tbl, col: self._single_add_col(tbl, col)
        op_mod.drop_column = lambda tbl, col_name: self._single_drop_col(tbl, col_name)

        alembic_pkg = types.ModuleType("alembic")
        alembic_pkg.op = op_mod
        return sa_mod, alembic_pkg

    def _single_add_col(self, tbl: str, col: _Column) -> None:
        with self.batch_alter_table(tbl) as b:
            b.add_column(col)

    def _single_drop_col(self, tbl: str, col_name: str) -> None:
        with self.batch_alter_table(tbl) as b:
            b.drop_column(col_name)

    def load_and_exec(self, path: Path, fn_name: str = "upgrade") -> types.ModuleType:
        sa_mod, alembic_pkg = self.make_modules()
        saved = {k: sys.modules.get(k) for k in ("sqlalchemy", "alembic", "alembic.op")}
        sys.modules["sqlalchemy"] = sa_mod
        sys.modules["alembic"] = alembic_pkg
        sys.modules["alembic.op"] = alembic_pkg.op
        try:
            spec = importlib.util.spec_from_file_location(f"mig_test_{path.stem}", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            getattr(mod, fn_name)()
            self.conn.commit()
            return mod
        finally:
            for k, old in saved.items():
                if old is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = old


def _discover_revision_chain() -> list[tuple[str, str | None, Path]]:
    revs: dict[str, tuple[str | None, Path]] = {}
    for p in sorted(VERSIONS_DIR.glob("*.py")):
        src = p.read_text(encoding="utf-8")
        rev_m = re.search(r'^revision\s*=\s*"([^"]+)"', src, re.M)
        down_m = re.search(r'^down_revision\s*=\s*(None|"[^"]+")', src, re.M)
        if not rev_m or not down_m:
            raise AssertionError(f"Missing revision/down_revision in {p}")
        rev = rev_m.group(1)
        down = None if down_m.group(1) == "None" else down_m.group(1).strip('"')
        if rev in revs:
            raise AssertionError(f"Duplicate revision ID: {rev}")
        revs[rev] = (down, p)

    # Order from root (down_revision=None) to head
    ordered: list[tuple[str, str | None, Path]] = []
    children: dict[str | None, list[str]] = {}
    for rev, (down, _p) in revs.items():
        if down is not None and down not in revs:
            raise AssertionError(f"Missing parent revision '{down}' required by '{rev}'")
        children.setdefault(down, []).append(rev)
    if len(children.get(None, [])) != 1:
        raise AssertionError(f"Expected single root migration, got: {children.get(None)}")
    cur: str | None = children[None][0]
    while cur is not None:
        down, path = revs[cur]
        ordered.append((cur, down, path))
        nxt = children.get(cur, [])
        if len(nxt) > 1:
            raise AssertionError(f"Branching migration detected after '{cur}': {nxt}")
        cur = nxt[0] if nxt else None
    if len(ordered) != len(revs):
        raise AssertionError("Disconnected revision graph detected.")
    return ordered


def _seed_prereq_rows(conn: sqlite3.Connection) -> dict[str, Any]:
    ts = "2026-12-22T01:00:00+00:00"
    exp = "2027-01-01T01:00:00+00:00"
    conn.execute(
        "INSERT INTO users (email, full_name, password_hash, role, is_active, created_at, expires_at, retention_status, scheduled_deletion_status) "
        "VALUES (?, ?, ?, ?, 1, ?, ?, 'ACTIVE', 'SCHEDULED')",
        ("admin@example.com", "Admin", "hash", "ADMIN", ts, exp),
    )
    user_id = conn.execute("SELECT id FROM users WHERE email = 'admin@example.com'").fetchone()[0]
    conn.execute(
        "INSERT INTO authorised_contacts (contact_name, email_address, email_verified, phone_verified, role, asset_scope_mode, is_active, email_notifications_enabled, created_at, updated_at, expires_at, retention_status, scheduled_deletion_status) "
        "VALUES (?, ?, 1, 0, 'NOTIFY_ONLY', 'ASSIGNED_ONLY', 1, 1, ?, ?, ?, 'ACTIVE', 'SCHEDULED')",
        ("Ops Contact", "ops@example.com", ts, ts, exp),
    )
    contact_id = conn.execute("SELECT id FROM authorised_contacts WHERE email_address = 'ops@example.com'").fetchone()[0]
    wb_id = "11111111-1111-1111-1111-111111111111"
    conn.execute(
        "INSERT INTO workbooks (id, original_filename, stored_filename, storage_scope, sha256_hash, file_size_bytes, state, validation_status, import_status, is_active, source_format, sheet_names_json, validation_summary_json, last_import_summary_json, uploaded_by, uploaded_at, deletion_status, created_at, expires_at, retention_status, scheduled_deletion_status) "
        "VALUES (?, 'seed.xlsx', 'seed.xlsx', 'active', ?, 1024, 'ACTIVE', 'PASSED', 'IMPORTED', 1, 'three_sheet', '[]', '{}', '{}', 'admin@example.com', ?, 'ACTIVE', ?, ?, 'ACTIVE', 'SCHEDULED')",
        (wb_id, "0" * 64, ts, ts, exp),
    )
    conn.execute(
        "INSERT INTO assets (workbook_id, asset_id, domain_or_subdomain, extra_fields_json, created_at, updated_at, expires_at, retention_status, scheduled_deletion_status) "
        "VALUES (?, 'AST-1', 'app.example.com', '{}', ?, ?, ?, 'ACTIVE', 'SCHEDULED')",
        (wb_id, ts, ts, exp),
    )
    asset_id = conn.execute("SELECT id FROM assets WHERE asset_id = 'AST-1'").fetchone()[0]
    conn.execute(
        "INSERT INTO notification_logs (asset_id, notification_type, expiry_cycle, notification_stage, channel, recipient, delivery_status, created_at, expires_at, retention_status, scheduled_deletion_status) "
        "VALUES (?, 'SSL_EXPIRY', 'SSL:2026-12-30', '5D', 'DASHBOARD', 'dashboard', 'PENDING', ?, ?, 'ACTIVE', 'SCHEDULED')",
        (asset_id, ts, exp),
    )
    notif_id = conn.execute("SELECT id FROM notification_logs LIMIT 1").fetchone()[0]
    conn.commit()
    return {"user_id": user_id, "contact_id": contact_id, "wb_id": wb_id, "asset_id": asset_id, "notif_id": notif_id, "ts": ts, "exp": exp}


class TestWebPushMigrationSqlite(unittest.TestCase):
    """Real SQLite 3.40+ verification of migration chain 0001 -> 0010 -> 0011 and downgrade."""

    def test_revision_chain_single_linear_head_0011(self):
        chain = _discover_revision_chain()
        revs = [r[0] for r in chain]
        self.assertEqual(chain[0][0], "0001_initial_schema")
        idx_10 = revs.index("0010_web_push_notifications")
        self.assertEqual(revs[idx_10 + 1], "0011_web_push_xor_constraints")
        self.assertEqual(revs[idx_10 + 2], "0012_incoming_email_verification")
        self.assertEqual(revs[-1], "0013_workbook_custom_fields_and_ai_chat")
        self.assertEqual(len(chain), 13)

    def test_fresh_db_migration_chain_0001_to_0011(self):
        chain = _discover_revision_chain()
        with tempfile.TemporaryDirectory() as tmp:
            h = _SqliteMigrationHarness(Path(tmp) / "fresh.sqlite3")
            try:
                for _rev, _down, path in chain:
                    h.load_and_exec(path, "upgrade")

                self.assertEqual(h.conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                self.assertEqual(h.conn.execute("PRAGMA foreign_key_check").fetchall(), [])

                sub_ddl = h.conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='push_subscriptions'"
                ).fetchone()[0]
                deliv_ddl = h.conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='push_delivery_records'"
                ).fetchone()[0]
                self.assertIn("ck_push_sub_owner_xor", sub_ddl)
                self.assertNotIn("ck_push_sub_owner_required", sub_ddl)
                self.assertIn("uq_push_sub_endpoint_hash", sub_ddl)
                self.assertIn("ck_push_delivery_source_xor_event", deliv_ddl)
                self.assertIn("uq_push_delivery_reminder_dedup", deliv_ddl)
                self.assertIn("uq_push_delivery_event_dedup", deliv_ddl)

                # All push indexes exist
                idx_names = {
                    row[0]
                    for row in h.conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name IN ('push_subscriptions', 'push_delivery_records')"
                    ).fetchall()
                }
                for expected in (
                    "ix_push_subscriptions_user_id",
                    "ix_push_subscriptions_contact_id",
                    "ix_push_sub_user_status",
                    "ix_push_sub_contact_status",
                    "ix_push_sub_expires_at",
                    "ix_push_delivery_records_source_notification_id",
                    "ix_push_delivery_records_subscription_id",
                    "ix_push_deliv_status_next_retry",
                    "ix_push_deliv_asset_type_status",
                    "ix_push_deliv_expires_at",
                ):
                    self.assertIn(expected, idx_names)

                seed = _seed_prereq_rows(h.conn)
                # Foreign key enforcement active
                with self.assertRaises(sqlite3.IntegrityError):
                    h.conn.execute(
                        "INSERT INTO push_subscriptions (user_id, contact_id, endpoint_hash, encrypted_endpoint, encrypted_subscription_keys, created_at, updated_at, expires_at) "
                        "VALUES (99999, NULL, ?, 'e', 'k', ?, ?, ?)",
                        ("f" * 64, seed["ts"], seed["ts"], seed["exp"]),
                    )
                # XOR constraint rejects both set and neither set
                with self.assertRaises(sqlite3.IntegrityError):
                    h.conn.execute(
                        "INSERT INTO push_subscriptions (user_id, contact_id, endpoint_hash, encrypted_endpoint, encrypted_subscription_keys, created_at, updated_at, expires_at) "
                        "VALUES (?, ?, ?, 'e', 'k', ?, ?, ?)",
                        (seed["user_id"], seed["contact_id"], "1" * 64, seed["ts"], seed["ts"], seed["exp"]),
                    )
                with self.assertRaises(sqlite3.IntegrityError):
                    h.conn.execute(
                        "INSERT INTO push_subscriptions (user_id, contact_id, endpoint_hash, encrypted_endpoint, encrypted_subscription_keys, created_at, updated_at, expires_at) "
                        "VALUES (NULL, NULL, ?, 'e', 'k', ?, ?, ?)",
                        ("2" * 64, seed["ts"], seed["ts"], seed["exp"]),
                    )
            finally:
                h.close()

    def test_upgrade_existing_0010_preserves_valid_rows_enforces_xor_and_downgrades(self):
        chain = _discover_revision_chain()
        with tempfile.TemporaryDirectory() as tmp:
            h = _SqliteMigrationHarness(Path(tmp) / "upgrade.sqlite3")
            try:
                # Apply through 0010
                for rev, _down, path in chain:
                    if rev == "0011_web_push_xor_constraints":
                        break
                    h.load_and_exec(path, "upgrade")

                seed = _seed_prereq_rows(h.conn)
                # Insert valid user-owned and contact-owned subscriptions + reminder & event deliveries
                h.conn.execute(
                    "INSERT INTO push_subscriptions (user_id, contact_id, endpoint_hash, encrypted_endpoint, encrypted_subscription_keys, device_label, created_at, updated_at, expires_at) "
                    "VALUES (?, NULL, ?, 'enc-u', 'key-u', 'User Device', ?, ?, ?)",
                    (seed["user_id"], "a" * 64, seed["ts"], seed["ts"], seed["exp"]),
                )
                h.conn.execute(
                    "INSERT INTO push_subscriptions (user_id, contact_id, endpoint_hash, encrypted_endpoint, encrypted_subscription_keys, device_label, created_at, updated_at, expires_at) "
                    "VALUES (NULL, ?, ?, 'enc-c', 'key-c', 'Contact Device', ?, ?, ?)",
                    (seed["contact_id"], "b" * 64, seed["ts"], seed["ts"], seed["exp"]),
                )
                user_sub_id = h.conn.execute("SELECT id FROM push_subscriptions WHERE device_label='User Device'").fetchone()[0]
                contact_sub_id = h.conn.execute("SELECT id FROM push_subscriptions WHERE device_label='Contact Device'").fetchone()[0]

                h.conn.execute(
                    "INSERT INTO push_delivery_records (source_notification_id, event_key, workbook_id, asset_id, subscription_id, user_id, notification_type, title, body_preview, created_at, updated_at, expires_at) "
                    "VALUES (?, NULL, ?, ?, ?, ?, 'SSL_EXPIRY', 'SSL Alert', 'Body', ?, ?, ?)",
                    (seed["notif_id"], seed["wb_id"], seed["asset_id"], user_sub_id, seed["user_id"], seed["ts"], seed["ts"], seed["exp"]),
                )
                h.conn.execute(
                    "INSERT INTO push_delivery_records (source_notification_id, event_key, workbook_id, asset_id, subscription_id, contact_id, notification_type, title, body_preview, created_at, updated_at, expires_at) "
                    "VALUES (NULL, 'evt:renewal:1', ?, ?, ?, ?, 'RENEWAL_APPROVED', 'Renewed', 'Body', ?, ?, ?)",
                    (seed["wb_id"], seed["asset_id"], contact_sub_id, seed["contact_id"], seed["ts"], seed["ts"], seed["exp"]),
                )
                h.conn.commit()

                # Legacy 0010 permitted dual owner before 0011 (verify!)
                mig_0011 = next(p for rev, _d, p in chain if rev == "0011_web_push_xor_constraints")
                h.load_and_exec(mig_0011, "upgrade")

                # Existing valid rows survived untouched (no cascade delete during batch rebuild!)
                subs_after = h.conn.execute("SELECT id, user_id, contact_id, device_label FROM push_subscriptions ORDER BY id").fetchall()
                delivs_after = h.conn.execute("SELECT source_notification_id, event_key, subscription_id FROM push_delivery_records ORDER BY id").fetchall()
                self.assertEqual(len(subs_after), 2)
                self.assertEqual(len(delivs_after), 2)
                self.assertEqual(delivs_after[0], (seed["notif_id"], None, user_sub_id))
                self.assertEqual(delivs_after[1], (None, "evt:renewal:1", contact_sub_id))
                self.assertEqual(h.conn.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(h.conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)

                # Invalid owner combinations rejected
                with self.assertRaises(sqlite3.IntegrityError):
                    h.conn.execute(
                        "INSERT INTO push_subscriptions (user_id, contact_id, endpoint_hash, encrypted_endpoint, encrypted_subscription_keys, created_at, updated_at, expires_at) "
                        "VALUES (?, ?, ?, 'e', 'k', ?, ?, ?)",
                        (seed["user_id"], seed["contact_id"], "c" * 64, seed["ts"], seed["ts"], seed["exp"]),
                    )
                with self.assertRaises(sqlite3.IntegrityError):
                    h.conn.execute(
                        "INSERT INTO push_subscriptions (user_id, contact_id, endpoint_hash, encrypted_endpoint, encrypted_subscription_keys, created_at, updated_at, expires_at) "
                        "VALUES (NULL, NULL, ?, 'e', 'k', ?, ?, ?)",
                        ("d" * 64, seed["ts"], seed["ts"], seed["exp"]),
                    )

                # Invalid source/event combinations rejected
                with self.assertRaises(sqlite3.IntegrityError):
                    h.conn.execute(
                        "INSERT INTO push_delivery_records (source_notification_id, event_key, subscription_id, notification_type, title, body_preview, created_at, updated_at, expires_at) "
                        "VALUES (?, 'evt:both', ?, 'SSL_EXPIRY', 'T', 'B', ?, ?, ?)",
                        (seed["notif_id"], user_sub_id, seed["ts"], seed["ts"], seed["exp"]),
                    )
                with self.assertRaises(sqlite3.IntegrityError):
                    h.conn.execute(
                        "INSERT INTO push_delivery_records (source_notification_id, event_key, subscription_id, notification_type, title, body_preview, created_at, updated_at, expires_at) "
                        "VALUES (NULL, NULL, ?, 'SSL_EXPIRY', 'T', 'B', ?, ?, ?)",
                        (user_sub_id, seed["ts"], seed["ts"], seed["exp"]),
                    )

                # Re-running 0011 upgrade is idempotent
                h.load_and_exec(mig_0011, "upgrade")

                # Safe downgrade back to 0010 preserves all valid rows
                h.load_and_exec(mig_0011, "downgrade")
                self.assertEqual(h.conn.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0], 2)
                self.assertEqual(h.conn.execute("SELECT COUNT(*) FROM push_delivery_records").fetchone()[0], 2)
                self.assertEqual(h.conn.execute("PRAGMA foreign_key_check").fetchall(), [])
                sub_ddl = h.conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='push_subscriptions'"
                ).fetchone()[0]
                deliv_ddl = h.conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='push_delivery_records'"
                ).fetchone()[0]
                self.assertIn("ck_push_sub_owner_required", sub_ddl)
                self.assertNotIn("ck_push_sub_owner_xor", sub_ddl)
                self.assertNotIn("ck_push_delivery_source_xor_event", deliv_ddl)
            finally:
                h.close()

    def test_0011_aborts_loudly_on_invalid_existing_rows_without_deleting(self):
        chain = _discover_revision_chain()
        with tempfile.TemporaryDirectory() as tmp:
            h = _SqliteMigrationHarness(Path(tmp) / "invalid.sqlite3")
            try:
                for rev, _down, path in chain:
                    if rev == "0011_web_push_xor_constraints":
                        break
                    h.load_and_exec(path, "upgrade")
                seed = _seed_prereq_rows(h.conn)
                # Allowed under legacy 0010 OR constraint
                h.conn.execute(
                    "INSERT INTO push_subscriptions (user_id, contact_id, endpoint_hash, encrypted_endpoint, encrypted_subscription_keys, device_label, created_at, updated_at, expires_at) "
                    "VALUES (?, ?, ?, 'enc', 'key', 'Dual Owner', ?, ?, ?)",
                    (seed["user_id"], seed["contact_id"], "e" * 64, seed["ts"], seed["ts"], seed["exp"]),
                )
                bad_sub_id = h.conn.execute("SELECT id FROM push_subscriptions WHERE device_label='Dual Owner'").fetchone()[0]
                h.conn.execute(
                    "INSERT INTO push_delivery_records (source_notification_id, event_key, subscription_id, notification_type, title, body_preview, created_at, updated_at, expires_at) "
                    "VALUES (NULL, '   ', ?, 'EVENT', 'T', 'B', ?, ?, ?)",
                    (bad_sub_id, seed["ts"], seed["ts"], seed["exp"]),
                )
                h.conn.commit()

                mig_0011 = next(p for rev, _d, p in chain if rev == "0011_web_push_xor_constraints")
                with self.assertRaises(RuntimeError) as ctx:
                    h.load_and_exec(mig_0011, "upgrade")
                msg = str(ctx.exception)
                self.assertIn("push_subscriptions", msg)
                self.assertIn("push_delivery_records", msg)
                self.assertIn(str(bad_sub_id), msg)
                self.assertIn("empty/whitespace", msg)
                # Invalid rows must NOT be silently deleted
                self.assertEqual(h.conn.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0], 1)
                self.assertEqual(h.conn.execute("SELECT COUNT(*) FROM push_delivery_records").fetchone()[0], 1)
            finally:
                h.close()


if __name__ == "__main__":
    unittest.main()
