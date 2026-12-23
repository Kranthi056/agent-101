"""Enforce strict XOR constraints for Web Push subscriptions and deliveries (Prompt 12.2).

Revision ID: 0011_web_push_xor_constraints
Revises: 0010_web_push_notifications
Create Date: 2026-12-22 01:30:00

Replaces the legacy OR owner check (`ck_push_sub_owner_required`) on
`push_subscriptions` with strict XOR ownership (`ck_push_sub_owner_xor`), and
adds strict XOR source-vs-event validation (`ck_push_delivery_source_xor_event`)
on `push_delivery_records`.

Safety guarantees:
- Fails loudly with a clear RuntimeError if any existing row violates either
  invariant; NEVER deletes or silently alters rows.
- SQLite-compatible via Alembic batch table rebuilds, disabling
  `PRAGMA foreign_keys` strictly around rebuilding `push_subscriptions` so
  existing child `push_delivery_records` rows are NOT cascade-deleted, then
  restoring the original pragma and running `PRAGMA foreign_key_check`.
- Safe downgrade restores `ck_push_sub_owner_required` and drops
  `ck_push_delivery_source_xor_event` without losing valid records.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0011_web_push_xor_constraints"
down_revision = "0010_web_push_notifications"
branch_labels = None
depends_on = None

SUB_LEGACY_CHECK = "ck_push_sub_owner_required"
SUB_XOR_CHECK = "ck_push_sub_owner_xor"
DELIV_XOR_CHECK = "ck_push_delivery_source_xor_event"

SUB_LEGACY_EXPR = "(user_id IS NOT NULL OR contact_id IS NOT NULL)"
SUB_XOR_EXPR = (
    "((user_id IS NOT NULL AND contact_id IS NULL) "
    "OR (user_id IS NULL AND contact_id IS NOT NULL))"
)
DELIV_XOR_EXPR = (
    "((source_notification_id IS NOT NULL AND event_key IS NULL) "
    "OR (source_notification_id IS NULL AND event_key IS NOT NULL))"
)


def _validate_existing_rows(bind) -> None:
    """Abort migration cleanly if existing rows violate either strict XOR invariant."""
    errors: list[str] = []

    bad_sub_count = bind.execute(
        sa.text(
            """
            SELECT COUNT(*) FROM push_subscriptions
            WHERE (user_id IS NOT NULL AND contact_id IS NOT NULL)
               OR (user_id IS NULL AND contact_id IS NULL)
            """
        )
    ).scalar() or 0
    if bad_sub_count:
        sample_ids = [
            row[0]
            for row in bind.execute(
                sa.text(
                    """
                    SELECT id FROM push_subscriptions
                    WHERE (user_id IS NOT NULL AND contact_id IS NOT NULL)
                       OR (user_id IS NULL AND contact_id IS NULL)
                    ORDER BY id
                    LIMIT 10
                    """
                )
            ).fetchall()
        ]
        errors.append(
            f"push_subscriptions has {bad_sub_count} row(s) violating strict XOR owner "
            f"(both user_id and contact_id set, or both NULL); sample id(s): {sample_ids}."
        )

    bad_deliv_count = bind.execute(
        sa.text(
            """
            SELECT COUNT(*) FROM push_delivery_records
            WHERE (source_notification_id IS NOT NULL AND event_key IS NOT NULL)
               OR (source_notification_id IS NULL AND event_key IS NULL)
            """
        )
    ).scalar() or 0
    if bad_deliv_count:
        sample_ids = [
            row[0]
            for row in bind.execute(
                sa.text(
                    """
                    SELECT id FROM push_delivery_records
                    WHERE (source_notification_id IS NOT NULL AND event_key IS NOT NULL)
                       OR (source_notification_id IS NULL AND event_key IS NULL)
                    ORDER BY id
                    LIMIT 10
                    """
                )
            ).fetchall()
        ]
        errors.append(
            f"push_delivery_records has {bad_deliv_count} row(s) violating strict XOR "
            f"source_notification_id/event_key; sample id(s): {sample_ids}."
        )

    blank_event_count = bind.execute(
        sa.text(
            """
            SELECT COUNT(*) FROM push_delivery_records
            WHERE event_key IS NOT NULL AND TRIM(event_key) = ''
            """
        )
    ).scalar() or 0
    if blank_event_count:
        sample_ids = [
            row[0]
            for row in bind.execute(
                sa.text(
                    """
                    SELECT id FROM push_delivery_records
                    WHERE event_key IS NOT NULL AND TRIM(event_key) = ''
                    ORDER BY id
                    LIMIT 10
                    """
                )
            ).fetchall()
        ]
        errors.append(
            f"push_delivery_records has {blank_event_count} row(s) with empty/whitespace "
            f"event_key; sample id(s): {sample_ids}."
        )

    if errors:
        raise RuntimeError(
            "Migration 0011_web_push_xor_constraints aborted without modifying or deleting data. "
            "Resolve the invalid rows explicitly before re-running upgrade: "
            + " | ".join(errors)
        )


def _sqlite_constraint_present(bind, table_name: str, constraint_name: str) -> bool:
    if bind.dialect.name != "sqlite":
        return False
    ddl = bind.execute(
        sa.text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = :name"),
        {"name": table_name},
    ).scalar()
    if not ddl:
        return False
    return constraint_name in ddl


def _sqlite_in_transaction(bind) -> bool:
    raw_conn = getattr(bind, "conn", None)
    if raw_conn is not None and hasattr(raw_conn, "in_transaction"):
        return bool(raw_conn.in_transaction)
    in_tx_fn = getattr(bind, "in_transaction", None)
    if callable(in_tx_fn):
        return bool(in_tx_fn())
    return False


def _run_sqlite_fk_safe(bind, fn) -> None:
    """Prevent SQLite ON DELETE CASCADE from wiping child rows during batch table rebuild.

    SQLite ignores `PRAGMA foreign_keys = ON/OFF` inside an active transaction.
    When called outside a transaction, this helper turns foreign keys OFF for the
    rebuild, commits the rebuild statements if SQLite opened an implicit
    transaction, restores `PRAGMA foreign_keys = ON`, and verifies
    `PRAGMA foreign_key_check`.
    """
    is_sqlite = bind.dialect.name == "sqlite"
    prev_fk = None
    was_in_tx = _sqlite_in_transaction(bind) if is_sqlite else False
    toggled_off = False
    if is_sqlite and not was_in_tx:
        prev_fk = bind.execute(sa.text("PRAGMA foreign_keys")).scalar()
        if prev_fk:
            bind.execute(sa.text("PRAGMA foreign_keys = OFF"))
            toggled_off = True
    try:
        fn()
    finally:
        if is_sqlite and toggled_off:
            if _sqlite_in_transaction(bind):
                raw_conn = getattr(bind, "conn", None)
                if raw_conn is not None and hasattr(raw_conn, "commit"):
                    raw_conn.commit()
                else:
                    bind.execute(sa.text("COMMIT"))
            bind.execute(sa.text("PRAGMA foreign_keys = ON"))
            violations = bind.execute(sa.text("PRAGMA foreign_key_check")).fetchall()
            if violations:
                raise RuntimeError(
                    f"SQLite foreign_key_check failed after migration 0011 rebuild: {violations[:5]}"
                )


def _has_check_constraint(bind, table_name: str, constraint_name: str) -> bool:
    if bind.dialect.name == "sqlite":
        return _sqlite_constraint_present(bind, table_name, constraint_name)
    inspector = sa.inspect(bind)
    return any(
        (ck.get("name") == constraint_name)
        for ck in (inspector.get_check_constraints(table_name) or [])
    )


def upgrade() -> None:
    bind = op.get_bind()
    _validate_existing_rows(bind)

    has_legacy_sub = _has_check_constraint(bind, "push_subscriptions", SUB_LEGACY_CHECK)
    has_xor_sub = _has_check_constraint(bind, "push_subscriptions", SUB_XOR_CHECK)
    has_xor_deliv = _has_check_constraint(bind, "push_delivery_records", DELIV_XOR_CHECK)

    def _apply() -> None:
        if has_legacy_sub or not has_xor_sub:
            with op.batch_alter_table("push_subscriptions", schema=None) as batch_op:
                if has_legacy_sub:
                    batch_op.drop_constraint(SUB_LEGACY_CHECK, type_="check")
                if not has_xor_sub:
                    batch_op.create_check_constraint(SUB_XOR_CHECK, SUB_XOR_EXPR)

        if not has_xor_deliv:
            with op.batch_alter_table("push_delivery_records", schema=None) as batch_op:
                batch_op.create_check_constraint(DELIV_XOR_CHECK, DELIV_XOR_EXPR)

    _run_sqlite_fk_safe(bind, _apply)


def downgrade() -> None:
    bind = op.get_bind()
    has_legacy_sub = _has_check_constraint(bind, "push_subscriptions", SUB_LEGACY_CHECK)
    has_xor_sub = _has_check_constraint(bind, "push_subscriptions", SUB_XOR_CHECK)
    has_xor_deliv = _has_check_constraint(bind, "push_delivery_records", DELIV_XOR_CHECK)

    def _revert() -> None:
        if has_xor_deliv:
            with op.batch_alter_table("push_delivery_records", schema=None) as batch_op:
                batch_op.drop_constraint(DELIV_XOR_CHECK, type_="check")

        if has_xor_sub or not has_legacy_sub:
            with op.batch_alter_table("push_subscriptions", schema=None) as batch_op:
                if has_xor_sub:
                    batch_op.drop_constraint(SUB_XOR_CHECK, type_="check")
                if not has_legacy_sub:
                    batch_op.create_check_constraint(SUB_LEGACY_CHECK, SUB_LEGACY_EXPR)

    _run_sqlite_fk_safe(bind, _revert)
