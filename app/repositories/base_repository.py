"""Base PyMySQL repository using parameterized SQL and strict identifier allowlists.

Rules:
- Never concatenate or interpolate user-provided values into SQL.
- Always pass parameters via `%s` placeholders.
- Never accept arbitrary table/column identifiers; validate against explicit allowlists.
- Never silently commit inside repository methods; transaction ownership belongs to
  the caller via `database.transaction.transaction()`.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from database.exceptions import DatabaseQueryError
from database.pool import MySQLConnectionPool
from database.sql import quote_identifier, validate_identifier
from database.transaction import get_cursor

Params = Sequence[Any] | Mapping[str, Any] | None


class BaseRepository:
    """Reusable parameterized SQL helpers shared across PyMySQL repositories."""

    TABLE_NAME: str = ""
    ALLOWED_TABLES: frozenset[str] = frozenset()
    ALLOWED_COLUMNS: frozenset[str] = frozenset()

    def __init__(self, pool: MySQLConnectionPool | None = None) -> None:
        self._pool = pool

    @property
    def pool(self) -> MySQLConnectionPool | None:
        return self._pool

    def validate_table(self, table_name: str) -> str:
        allowed = self.ALLOWED_TABLES or (
            frozenset({self.TABLE_NAME}) if self.TABLE_NAME else frozenset()
        )
        return validate_identifier(table_name, allowlist=allowed)

    def quote_table(self, table_name: str) -> str:
        return f"`{self.validate_table(table_name)}`"

    def validate_column(self, column_name: str, *, allowlist: frozenset[str] | None = None) -> str:
        target = allowlist if allowlist is not None else self.ALLOWED_COLUMNS
        return validate_identifier(column_name, allowlist=target)

    def quote_column(self, column_name: str, *, allowlist: frozenset[str] | None = None) -> str:
        return f"`{self.validate_column(column_name, allowlist=allowlist)}`"

    def build_select_columns(
        self,
        columns: Sequence[str],
        *,
        allowlist: frozenset[str] | None = None,
    ) -> str:
        if not columns:
            raise DatabaseQueryError("Column list cannot be empty.")
        return ", ".join(self.quote_column(col, allowlist=allowlist) for col in columns)

    def build_where_eq(
        self,
        filters: Mapping[str, Any],
        *,
        allowlist: frozenset[str] | None = None,
    ) -> tuple[str, tuple[Any, ...]]:
        if not filters:
            raise DatabaseQueryError("Filter mapping cannot be empty.")
        clauses: list[str] = []
        values: list[Any] = []
        for col, val in filters.items():
            qcol = self.quote_column(col, allowlist=allowlist)
            if val is None:
                clauses.append(f"{qcol} IS NULL")
            else:
                clauses.append(f"{qcol} = %s")
                values.append(val)
        return " AND ".join(clauses), tuple(values)

    def fetch_one(
        self,
        sql: str,
        params: Params = None,
        *,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        try:
            with get_cursor(connection=connection, pool=self._pool) as cursor:
                cursor.execute(sql, params)
                row = cursor.fetchone()
                if row is None:
                    return None
                return dict(row) if isinstance(row, Mapping) else row
        except DatabaseQueryError:
            raise
        except Exception as exc:
            raise DatabaseQueryError(f"fetch_one failed ({exc.__class__.__name__}).") from exc

    def fetch_all(
        self,
        sql: str,
        params: Params = None,
        *,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        try:
            with get_cursor(connection=connection, pool=self._pool) as cursor:
                cursor.execute(sql, params)
                rows = cursor.fetchall() or []
                return [dict(r) if isinstance(r, Mapping) else r for r in rows]
        except DatabaseQueryError:
            raise
        except Exception as exc:
            raise DatabaseQueryError(f"fetch_all failed ({exc.__class__.__name__}).") from exc

    def execute(
        self,
        sql: str,
        params: Params = None,
        *,
        connection: Any | None = None,
    ) -> int:
        try:
            with get_cursor(connection=connection, pool=self._pool) as cursor:
                rowcount = cursor.execute(sql, params)
                return int(rowcount if rowcount is not None else cursor.rowcount)
        except DatabaseQueryError:
            raise
        except Exception as exc:
            raise DatabaseQueryError(f"execute failed ({exc.__class__.__name__}).") from exc

    def execute_insert(
        self,
        sql: str,
        params: Params = None,
        *,
        connection: Any | None = None,
    ) -> int:
        try:
            with get_cursor(connection=connection, pool=self._pool) as cursor:
                cursor.execute(sql, params)
                return int(cursor.lastrowid or 0)
        except DatabaseQueryError:
            raise
        except Exception as exc:
            raise DatabaseQueryError(f"execute_insert failed ({exc.__class__.__name__}).") from exc

    def execute_many(
        self,
        sql: str,
        seq_of_params: Sequence[Sequence[Any] | Mapping[str, Any]],
        *,
        connection: Any | None = None,
    ) -> int:
        if not seq_of_params:
            return 0
        try:
            with get_cursor(connection=connection, pool=self._pool) as cursor:
                rowcount = cursor.executemany(sql, seq_of_params)
                return int(rowcount if rowcount is not None else cursor.rowcount)
        except DatabaseQueryError:
            raise
        except Exception as exc:
            raise DatabaseQueryError(f"execute_many failed ({exc.__class__.__name__}).") from exc

    def quote_identifier_from(self, name: str, allowlist: frozenset[str] | set[str]) -> str:
        return quote_identifier(name, allowlist=allowlist)
