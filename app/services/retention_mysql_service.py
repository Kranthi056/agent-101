"""Pure-PyMySQL 10-day complete-deletion retention purge service (Option B).

Zero SQLAlchemy imports. Covers ALL 34 application tables (plus `schema_migrations`
explicitly exempted as migration metadata = 35 total):
- No permanent renewal history exemption (`renewal_events` expires after 10 days).
- Users, OTP challenges (`auth_email_otps`), workbooks, assets, pending updates,
  custom fields, contacts, conversations, chat jobs, monitoring runs/logs,
  Gmail OAuth/deliveries, Web Push subscriptions/deliveries, incoming renewal
  messages/cases/confirmations, and audit logs are ALL subject to hard DELETE
  after 10 days.
- Actively owned RUNNING `scheduler_leases` (`lease_expires_at > ref`) are protected
  from deletion until their lease expires or stops; stale `last_completed_workbook_id`
  pointers to expired/deleted/replaced workbooks are cleared.
- Technical `system_settings` keys remain protected.
- Deletes run in dependency-safe child-before-parent order using bounded batches.
"""

from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
from typing import Any

from app.utils.time_utils import ensure_utc, to_ist_display, to_utc_iso, utc_now
from database.transaction import transaction

DEFAULT_RETENTION_DAYS = 10
DEFAULT_BATCH_SIZE = 500

# Minimal technical settings exempted from 10-day expiry (mirrors legacy app/models/setting.py)
TECHNICAL_SETTING_KEYS: tuple[str, ...] = (
    "workbook_system_state",
    "expiry_warning_threshold_days",
    "retention_days",
    "display_timezone",
    "scheduler_enabled",
    "monitoring_daily_hour_ist",
)

# Explicit table-by-table inventory covering ALL 34 application tables + 1 metadata table = 35 tables.
# Ordered strictly child-before-parent for FK-safe hard deletion.
RETENTION_TABLE_ORDER: tuple[tuple[str, str], ...] = (
    ("renewal_confirmation_deliveries", "confirmation_deliveries_purged"),
    ("renewal_verification_cases", "verification_cases_purged"),
    ("incoming_renewal_messages", "incoming_messages_purged"),
    ("push_delivery_records", "push_deliveries_purged"),
    ("push_subscriptions", "push_subscriptions_purged"),
    ("user_notification_preferences", "notification_preferences_purged"),
    ("firebase_user_mappings", "firebase_mappings_purged"),
    ("email_delivery_records", "email_deliveries_purged"),
    ("gmail_oauth_states", "gmail_oauth_states_purged"),
    ("gmail_integrations", "gmail_integrations_purged"),
    ("monitoring_logs", "monitoring_purged"),
    ("background_jobs", "background_jobs_purged"),
    ("monitoring_runs", "monitoring_runs_purged"),
    ("scheduler_leases", "scheduler_leases_purged"),
    ("message_processing_jobs", "chat_jobs_purged"),
    ("message_attachments", "attachments_purged"),
    ("conversation_logs", "conversations_purged"),
    ("conversations", "conversation_threads_purged"),
    ("notification_logs", "notifications_purged"),
    ("asset_custom_field_values", "custom_field_values_purged"),
    ("custom_field_definitions", "custom_field_defs_purged"),
    ("renewal_events", "renewals_purged"),
    ("pending_updates", "pending_purged"),
    ("asset_access_assignments", "asset_access_purged"),
    ("contact_verification_challenges", "challenges_purged"),
    ("authorised_contacts", "contacts_purged"),
    ("assets", "assets_purged"),
    ("workbook_guidance", "guidance_purged"),
    ("workbook_status_history", "history_purged"),
    ("workbooks", "workbooks_purged"),
    ("auth_email_otps", "auth_email_otps_purged"),
    ("audit_logs", "audit_purged"),
    ("users", "users_purged"),
    ("system_settings", "settings_purged"),
)

# Tables exempt from 10-day purge (DDL migration history only)
EXEMPT_METADATA_TABLES: frozenset[str] = frozenset({"schema_migrations"})

# Tables added by optional migration 004
OPTIONAL_AUTH_EXTENSION_TABLES: frozenset[str] = frozenset({"auth_email_otps"})
# Tables added by Phase 4 migrations 006/007 (tolerated if unmigrated during pre-006/007 operation)
OPTIONAL_PHASE4_TABLES: frozenset[str] = frozenset(
    {
        "background_jobs",
        "firebase_user_mappings",
        "user_notification_preferences",
    }
)

_ALLOWED_PURGE_TABLES: frozenset[str] = frozenset(name for name, _ in RETENTION_TABLE_ORDER)


def _to_naive_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return value


def _now_naive_utc(reference: dt.datetime | None = None) -> dt.datetime:
    return _to_naive_utc(ensure_utc(reference) if reference is not None else utc_now()) or dt.datetime.now(
        dt.timezone.utc
    ).replace(tzinfo=None)


def _get_retention_days() -> int:
    raw = os.getenv("RETENTION_DAYS", str(DEFAULT_RETENTION_DAYS))
    try:
        return min(max(int(raw), 1), 10)
    except ValueError:
        return DEFAULT_RETENTION_DAYS


def _purge_where_clause(table: str, ref: dt.datetime) -> tuple[str, tuple[Any, ...]]:
    if table not in _ALLOWED_PURGE_TABLES:
        raise ValueError(f"Unsupported retention table: {table}")

    if table == "system_settings":
        placeholders = ", ".join(["%s"] * len(TECHNICAL_SETTING_KEYS))
        return (
            f"`expires_at` IS NOT NULL AND `expires_at` <= %s AND `setting_key` NOT IN ({placeholders})",
            (ref, *TECHNICAL_SETTING_KEYS),
        )
    if table == "scheduler_leases":
        return (
            "`expires_at` <= %s AND NOT (`worker_state` = 'RUNNING' "
            "AND `lease_expires_at` IS NOT NULL AND `lease_expires_at` > %s)",
            (ref, ref),
        )
    if table == "gmail_oauth_states":
        return (
            "`expires_at` <= %s OR `state_expires_at` <= %s OR `retention_status` <> 'ACTIVE'",
            (ref, ref),
        )
    if table == "push_subscriptions":
        return (
            "`expires_at` <= %s OR (`subscription_expires_at` IS NOT NULL AND `subscription_expires_at` <= %s) "
            "OR `retention_status` <> 'ACTIVE'",
            (ref, ref),
        )
    if table == "auth_email_otps":
        return (
            "`expires_at` <= %s OR `otp_expires_at` <= %s OR `retention_status` <> 'ACTIVE'",
            (ref, ref),
        )
    return (
        "`expires_at` <= %s OR `retention_status` <> 'ACTIVE'",
        (ref,),
    )


def _fetch_one_value(cursor: Any, sql: str, params: tuple[Any, ...]) -> Any:
    cursor.execute(sql, params)
    row = cursor.fetchone()
    if row is None:
        return None
    if isinstance(row, dict):
        return next(iter(row.values()), None)
    return row[0] if len(row) > 0 else None


def _table_exists_or_skip(cursor: Any, table: str, include_auth_extensions: bool) -> bool:
    if table in OPTIONAL_AUTH_EXTENSION_TABLES and not include_auth_extensions:
        return False
    return True


def has_any_expired_records_mysql(
    *,
    pool: Any,
    reference: dt.datetime | None = None,
    include_auth_extensions: bool = False,
) -> bool:
    """Fast indexed check across all 31 retained MySQL tables."""
    ref = _now_naive_utc(reference)
    with transaction(pool=pool) as conn:
        cur = conn.cursor()
        try:
            for table, _counter_key in RETENTION_TABLE_ORDER:
                if not _table_exists_or_skip(cur, table, include_auth_extensions):
                    continue
                where_sql, params = _purge_where_clause(table, ref)
                sql = f"SELECT 1 FROM `{table}` WHERE {where_sql} LIMIT 1"
                try:
                    if _fetch_one_value(cur, sql, params) is not None:
                        return True
                except Exception as exc:
                    # Gracefully ignore missing optional migration 004 / 006 tables only
                    if table in OPTIONAL_AUTH_EXTENSION_TABLES or table in OPTIONAL_PHASE4_TABLES:
                        continue
                    raise exc

            # Check stale SchedulerLease.last_completed_workbook_id references
            stale_sql = (
                "SELECT 1 FROM `scheduler_leases` sl "
                "WHERE sl.`last_completed_workbook_id` IS NOT NULL "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM `workbooks` w "
                "  WHERE w.`id` = sl.`last_completed_workbook_id` "
                "  AND w.`is_active` = 1 AND w.`state` = 'ACTIVE' "
                "  AND w.`retention_status` = 'ACTIVE' "
                "  AND w.`scheduled_deletion_status` <> 'DELETED' "
                "  AND w.`expires_at` > %s"
                ") LIMIT 1"
            )
            if _fetch_one_value(cur, stale_sql, (ref,)) is not None:
                return True
            return False
        finally:
            try:
                cur.close()
            except Exception:
                pass


def _purge_expired_files(directories: list[Path], reference: dt.datetime, retention_days: int) -> int:
    removed = 0
    cutoff_ts = reference.replace(tzinfo=dt.timezone.utc).timestamp() - (retention_days * 86400)
    for base in directories:
        if not base or not base.exists() or not base.is_dir():
            continue
        for entry in base.iterdir():
            try:
                if entry.is_file() and os.path.getmtime(entry) <= cutoff_ts:
                    entry.unlink()
                    removed += 1
            except OSError:
                continue
    return removed


def purge_expired_data_mysql(
    *,
    pool: Any,
    reference: dt.datetime | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    include_auth_extensions: bool = False,
    storage_dirs: list[Path] | None = None,
) -> dict[str, Any]:
    """Hard-delete expired records across ALL 31 MySQL tables in FK-safe batched order."""
    ref = _now_naive_utc(reference)
    safe_batch = max(1, min(int(batch_size), 5000))
    counts: dict[str, Any] = {counter_key: 0 for _, counter_key in RETENTION_TABLE_ORDER}
    counts["stale_lease_refs_cleared"] = 0
    counts["files_removed"] = 0

    with transaction(pool=pool) as conn:
        cur = conn.cursor()
        try:
            for table, counter_key in RETENTION_TABLE_ORDER:
                if not _table_exists_or_skip(cur, table, include_auth_extensions):
                    continue
                where_sql, params = _purge_where_clause(table, ref)
                sql = f"DELETE FROM `{table}` WHERE {where_sql} LIMIT %s"
                while True:
                    try:
                        cur.execute(sql, (*params, safe_batch))
                    except Exception as exc:
                        if table in OPTIONAL_AUTH_EXTENSION_TABLES or table in OPTIONAL_PHASE4_TABLES:
                            break
                        raise exc
                    deleted = max(0, int(cur.rowcount or 0))
                    counts[counter_key] += deleted
                    if deleted < safe_batch:
                        break

            # Clear stale last_completed_workbook_id references on remaining active leases
            clear_stale_sql = (
                "UPDATE `scheduler_leases` sl "
                "SET sl.`last_completed_workbook_id` = NULL "
                "WHERE sl.`last_completed_workbook_id` IS NOT NULL "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM `workbooks` w "
                "  WHERE w.`id` = sl.`last_completed_workbook_id` "
                "  AND w.`is_active` = 1 AND w.`state` = 'ACTIVE' "
                "  AND w.`retention_status` = 'ACTIVE' "
                "  AND w.`scheduled_deletion_status` <> 'DELETED' "
                "  AND w.`expires_at` > %s"
                ")"
            )
            cur.execute(clear_stale_sql, (ref,))
            counts["stale_lease_refs_cleared"] = max(0, int(cur.rowcount or 0))

            # If no active unexpired workbook remains, update workbook_system_state marker
            active_wb_id = _fetch_one_value(
                cur,
                "SELECT `id` FROM `workbooks` "
                "WHERE `is_active` = 1 AND `state` = 'ACTIVE' "
                "AND `retention_status` = 'ACTIVE' "
                "AND `scheduled_deletion_status` <> 'DELETED' "
                "AND `expires_at` > %s LIMIT 1",
                (ref,),
            )
            if active_wb_id is None:
                cur.execute(
                    "INSERT INTO `system_settings` "
                    "(`setting_key`, `setting_value`, `is_protected`, `updated_at`, `expires_at`) "
                    "VALUES ('workbook_system_state', 'NO_ACTIVE_WORKBOOK', 1, %s, NULL) "
                    "ON DUPLICATE KEY UPDATE `setting_value` = 'NO_ACTIVE_WORKBOOK', `updated_at` = VALUES(`updated_at`)",
                    (ref,),
                )
        finally:
            try:
                cur.close()
            except Exception:
                pass

    if storage_dirs:
        counts["files_removed"] = _purge_expired_files(storage_dirs, ref, _get_retention_days())

    counts["total_db_purged"] = sum(counts[k] for _, k in RETENTION_TABLE_ORDER)
    return counts


def purge_if_any_expired_mysql(
    *,
    pool: Any,
    reference: dt.datetime | None = None,
    include_auth_extensions: bool = False,
    storage_dirs: list[Path] | None = None,
) -> dict[str, Any] | None:
    """Run full MySQL retention purge only when expired rows exist."""
    if has_any_expired_records_mysql(
        pool=pool,
        reference=reference,
        include_auth_extensions=include_auth_extensions,
    ):
        return purge_expired_data_mysql(
            pool=pool,
            reference=reference,
            include_auth_extensions=include_auth_extensions,
            storage_dirs=storage_dirs,
        )
    return None


def get_retention_overview_mysql(
    *,
    pool: Any,
    include_counts: bool = True,
    include_auth_extensions: bool = False,
    display_timezone: str = "Asia/Kolkata",
    reference: dt.datetime | None = None,
) -> dict[str, Any]:
    """Return retention overview matching legacy `get_retention_overview()` contract."""
    now = ensure_utc(reference) or utc_now()
    ref = _now_naive_utc(now)
    retained_counts: dict[str, int] = {}
    active_wb_exp: dt.datetime | None = None

    with transaction(pool=pool) as conn:
        cur = conn.cursor()
        try:
            row_exp = _fetch_one_value(
                cur,
                "SELECT `expires_at` FROM `workbooks` "
                "WHERE `is_active` = 1 AND `state` = 'ACTIVE' "
                "AND `retention_status` = 'ACTIVE' "
                "AND `scheduled_deletion_status` <> 'DELETED' "
                "AND `expires_at` > %s LIMIT 1",
                (ref,),
            )
            if isinstance(row_exp, dt.datetime):
                active_wb_exp = ensure_utc(row_exp)

            if include_counts:
                count_map = (
                    ("workbooks", "workbooks"),
                    ("users", "users"),
                    ("assets", "assets"),
                    ("pending_updates", "pending_updates"),
                    ("renewal_history", "renewal_events"),
                    ("contacts", "authorised_contacts"),
                    ("verification_challenges", "contact_verification_challenges"),
                    ("asset_assignments", "asset_access_assignments"),
                    ("conversations", "conversation_logs"),
                    ("conversation_threads", "conversations"),
                    ("chat_jobs", "message_processing_jobs"),
                    ("custom_field_definitions", "custom_field_definitions"),
                    ("custom_field_values", "asset_custom_field_values"),
                    ("message_attachments", "message_attachments"),
                    ("notifications", "notification_logs"),
                    ("email_deliveries", "email_delivery_records"),
                    ("gmail_oauth_states", "gmail_oauth_states"),
                    ("push_subscriptions", "push_subscriptions"),
                    ("push_deliveries", "push_delivery_records"),
                    ("monitoring_logs", "monitoring_logs"),
                    ("monitoring_runs", "monitoring_runs"),
                    ("incoming_messages", "incoming_renewal_messages"),
                    ("verification_cases", "renewal_verification_cases"),
                    ("confirmation_deliveries", "renewal_confirmation_deliveries"),
                    ("audit_records", "audit_logs"),
                )
                for key, table in count_map:
                    sql = (
                        f"SELECT COUNT(*) AS `cnt` FROM `{table}` "
                        "WHERE `expires_at` > %s AND `retention_status` = 'ACTIVE'"
                    )
                    val = _fetch_one_value(cur, sql, (ref,))
                    retained_counts[key] = int(val or 0)

                lease_val = _fetch_one_value(
                    cur,
                    "SELECT COUNT(*) AS `cnt` FROM `scheduler_leases` "
                    "WHERE `retention_status` = 'ACTIVE' AND ("
                    "`expires_at` > %s OR (`worker_state` = 'RUNNING' "
                    "AND `lease_expires_at` IS NOT NULL AND `lease_expires_at` > %s))",
                    (ref, ref),
                )
                retained_counts["scheduler_leases"] = int(lease_val or 0)

                if include_auth_extensions:
                    try:
                        otp_val = _fetch_one_value(
                            cur,
                            "SELECT COUNT(*) AS `cnt` FROM `auth_email_otps` "
                            "WHERE `expires_at` > %s AND `retention_status` = 'ACTIVE'",
                            (ref,),
                        )
                        retained_counts["auth_email_otps"] = int(otp_val or 0)
                    except Exception:
                        retained_counts["auth_email_otps"] = 0
        finally:
            try:
                cur.close()
            except Exception:
                pass

    return {
        "policy": "OPTION_B_COMPLETE_DELETION",
        "retention_days": _get_retention_days(),
        "storage_timezone": "UTC",
        "display_timezone": display_timezone,
        "checked_at_utc": to_utc_iso(now),
        "checked_at_display": to_ist_display(now),
        "active_workbook_expires_at_utc": to_utc_iso(active_wb_exp) if active_wb_exp else None,
        "active_workbook_expires_at_display": to_ist_display(active_wb_exp) if active_wb_exp else None,
        "retained_counts": retained_counts,
        "permanent_renewal_history": False,
        "users_subject_to_retention": True,
        "expired_backup_restore_blocked": True,
        "exempt_metadata_tables": sorted(EXEMPT_METADATA_TABLES),
        "physical_erasure_note": (
            "Logical database rows and stored files are purged via batched hard DELETE in MySQL 8 "
            "(InnoDB); physical erasure from SSD wear-leveling blocks or external backups "
            "cannot be guaranteed by application software alone."
        ),
    }
