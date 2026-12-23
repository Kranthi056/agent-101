"""PyMySQL repository for asset parent/subdomain hierarchy relationships (Phase 3).

Enforces:
- Multi-label registered root domain validation via `workbook_schema_core.extract_registered_root_domain`
  (never naive last-two-label splitting).
- Same-workbook constraint.
- Self-loop and ancestor cycle prevention.
- Strict 10-day retention filters on all reads.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from app.repositories.base_repository import BaseRepository
from app.services.workbook_schema_core import extract_registered_root_domain
from database.exceptions import DatabaseQueryError

ASSETS_TABLE = "assets"


def _to_naive_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return value


def _now_naive_utc(now: dt.datetime | None = None) -> dt.datetime:
    return _to_naive_utc(now) or dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


class AssetRelationshipRepository(BaseRepository):
    """Manage self-referential `parent_domain_id` and root-domain lookups in `assets`."""

    TABLE_NAME = ASSETS_TABLE
    ALLOWED_TABLES = frozenset({ASSETS_TABLE})
    ALLOWED_COLUMNS = frozenset(
        {
            "id",
            "asset_id",
            "workbook_id",
            "domain_or_subdomain",
            "parent_domain_id",
            "parent_registered_root_domain",
            "asset_type",
            "organisation",
            "updated_at",
            "expires_at",
            "retention_status",
            "scheduled_deletion_status",
        }
    )

    def _get_node(
        self,
        asset_pk: int,
        workbook_id: str,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> dict[str, Any] | None:
        ts = _now_naive_utc(now)
        sql = (
            f"SELECT `id`, `asset_id`, `workbook_id`, `domain_or_subdomain`, `parent_domain_id`, "
            f"`parent_registered_root_domain`, `asset_type`, `organisation` FROM `{ASSETS_TABLE}` "
            "WHERE `id` = %s AND `workbook_id` = %s "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' LIMIT 1"
        )
        return self.fetch_one(sql, (int(asset_pk), workbook_id, ts), connection=connection)

    def get_parent_and_children(
        self,
        asset_pk: int,
        workbook_id: str,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> dict[str, Any]:
        ts = _now_naive_utc(now)
        node = self._get_node(asset_pk, workbook_id, now=ts, connection=connection)
        if node is None:
            return {"asset": None, "parent": None, "children": []}

        parent = None
        parent_id = node.get("parent_domain_id")
        if parent_id is not None:
            parent = self._get_node(int(parent_id), workbook_id, now=ts, connection=connection)

        sql = (
            f"SELECT `id`, `asset_id`, `workbook_id`, `domain_or_subdomain`, `parent_domain_id`, "
            f"`parent_registered_root_domain`, `asset_type`, `organisation` FROM `{ASSETS_TABLE}` "
            "WHERE `workbook_id` = %s AND `parent_domain_id` = %s "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' "
            "ORDER BY `domain_or_subdomain` ASC"
        )
        children = self.fetch_all(sql, (workbook_id, int(asset_pk), ts), connection=connection)
        return {"asset": node, "parent": parent, "children": children}

    def set_parent_domain_link(
        self,
        child_pk: int,
        parent_pk: int,
        workbook_id: str,
        *,
        require_matching_root_domain: bool = True,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        child_id = int(child_pk)
        parent_id = int(parent_pk)
        if child_id == parent_id:
            raise DatabaseQueryError("An asset cannot be linked as its own parent domain.")

        ts = _now_naive_utc(now)
        child = self._get_node(child_id, workbook_id, now=ts, connection=connection)
        if child is None:
            raise DatabaseQueryError("Child asset not found or expired in workbook.")

        parent = self._get_node(parent_id, workbook_id, now=ts, connection=connection)
        if parent is None:
            raise DatabaseQueryError("Parent domain asset not found or expired in workbook.")

        # Cycle prevention: walk ancestors of parent up to a bounded depth
        visited: set[int] = {child_id}
        cursor_parent_id: int | None = parent_id
        depth = 0
        while cursor_parent_id is not None and depth < 32:
            if cursor_parent_id in visited:
                raise DatabaseQueryError("Parent domain link would create a circular hierarchy.")
            visited.add(cursor_parent_id)
            anc = self._get_node(cursor_parent_id, workbook_id, now=ts, connection=connection)
            if anc is None:
                break
            next_pid = anc.get("parent_domain_id")
            cursor_parent_id = int(next_pid) if next_pid is not None else None
            depth += 1

        child_root = child.get("parent_registered_root_domain") or extract_registered_root_domain(
            child.get("domain_or_subdomain") or ""
        )
        parent_root = parent.get("parent_registered_root_domain") or extract_registered_root_domain(
            parent.get("domain_or_subdomain") or ""
        )
        if require_matching_root_domain and child_root and parent_root and child_root != parent_root:
            raise DatabaseQueryError(
                f"Parent registered root domain mismatch ({parent_root} != {child_root})."
            )

        effective_root = parent_root or child_root or None
        sql = (
            f"UPDATE `{ASSETS_TABLE}` SET `parent_domain_id` = %s, "
            "`parent_registered_root_domain` = %s, `updated_at` = %s "
            "WHERE `id` = %s AND `workbook_id` = %s "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED'"
        )
        return self.execute(
            sql,
            (parent_id, effective_root, ts, child_id, workbook_id, ts),
            connection=connection,
        )

    def clear_parent_link(
        self,
        child_pk: int,
        workbook_id: str,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> int:
        ts = _now_naive_utc(now)
        sql = (
            f"UPDATE `{ASSETS_TABLE}` SET `parent_domain_id` = NULL, `updated_at` = %s "
            "WHERE `id` = %s AND `workbook_id` = %s "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED'"
        )
        return self.execute(sql, (ts, int(child_pk), workbook_id, ts), connection=connection)

    def list_by_registered_root_domain(
        self,
        workbook_id: str,
        root_domain: str,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        clean_root = (root_domain or "").strip().lower().rstrip(".")
        if not clean_root:
            return []
        ts = _now_naive_utc(now)
        sql = (
            f"SELECT `id`, `asset_id`, `workbook_id`, `domain_or_subdomain`, `parent_domain_id`, "
            f"`parent_registered_root_domain`, `asset_type`, `organisation` FROM `{ASSETS_TABLE}` "
            "WHERE `workbook_id` = %s AND LOWER(`parent_registered_root_domain`) = %s "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' "
            "ORDER BY `domain_or_subdomain` ASC"
        )
        return self.fetch_all(sql, (workbook_id, clean_root, ts), connection=connection)

    def list_orphaned_subdomains(
        self,
        workbook_id: str,
        *,
        now: dt.datetime | None = None,
        connection: Any | None = None,
    ) -> list[dict[str, Any]]:
        ts = _now_naive_utc(now)
        sql = (
            f"SELECT `id`, `asset_id`, `workbook_id`, `domain_or_subdomain`, `parent_domain_id`, "
            f"`parent_registered_root_domain`, `asset_type`, `organisation` FROM `{ASSETS_TABLE}` "
            "WHERE `workbook_id` = %s AND `parent_domain_id` IS NULL "
            "AND `parent_registered_root_domain` IS NOT NULL "
            "AND LOWER(`domain_or_subdomain`) <> LOWER(`parent_registered_root_domain`) "
            "AND `expires_at` > %s AND `retention_status` = 'ACTIVE' "
            "AND `scheduled_deletion_status` <> 'DELETED' "
            "ORDER BY `domain_or_subdomain` ASC"
        )
        return self.fetch_all(sql, (workbook_id, ts), connection=connection)
