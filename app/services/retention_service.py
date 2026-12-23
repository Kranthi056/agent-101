"""Central 10-day complete-deletion retention service (Option B).

ALL retained user-related and operational data is permanently hard-deleted after 10 days:
- User records (usernames, emails, password hashes, personal details)
- Workbooks, status history, imported guidance
- Current assets, domain & SSL records
- Pending updates
- Renewal history (no permanent renewal history)
- Authorised contacts & conversation logs
- Notification logs & monitoring logs
- Audit logs
- Non-technical / expired system settings (minimal code-enforced technical defaults remain)
- Temporary, upload, active workbook, and backup files

SQLite cleanup runs PRAGMA wal_checkpoint(TRUNCATE) + VACUUM in AUTOCOMMIT mode.
Note: software deletion cannot guarantee physical erasure from SSD wear-leveling blocks.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Iterable

from flask import current_app
from sqlalchemy import or_ as sa_or, text

from app.extensions import db
from app.models.access import AssetAccessAssignment
from app.models.asset import Asset
from app.models.audit import AuditLog
from app.models.chat_job import MessageProcessingJob
from app.models.contact import AuthorisedContact, ContactVerificationChallenge
from app.models.conversation import Conversation, ConversationLog, MessageAttachment
from app.models.custom_field import AssetCustomFieldValue, CustomFieldDefinition
from app.models.email_notification import EmailDeliveryRecord, GmailIntegration, GmailOAuthState
from app.models.monitoring import MonitoringLog, MonitoringRun, SchedulerLease
from app.models.notification import NotificationLog
from app.models.pending import PendingUpdate
from app.models.push_notification import PushDeliveryRecord, PushSubscription
from app.models.renewal import RenewalEvent
from app.models.renewal_agent import (
    IncomingRenewalMessage,
    RenewalConfirmationDelivery,
    RenewalVerificationCase,
)
from app.models.setting import (
    SystemSetting,
    TECHNICAL_SETTING_KEYS,
    set_system_workbook_state,
)
from app.models.user import User
from app.models.workbook import (
    Workbook,
    WorkbookGuidance,
    WorkbookState,
    WorkbookStatusHistory,
)
from app.utils.security import UnsafeFileError, resolve_confined_path
from app.utils.time_utils import (
    compute_expiry,
    ensure_utc,
    is_expired,
    to_ist_display,
    to_utc_iso,
    utc_now,
)

logger = logging.getLogger(__name__)

_EXTERNAL_PURGE_HOOKS: list = []
_WORKBOOK_EXPIRY_HOOKS: list = []


def register_purge_hook(hook) -> None:
    """Register callable(reference_utc) -> int for any future retained table."""
    if hook not in _EXTERNAL_PURGE_HOOKS:
        _EXTERNAL_PURGE_HOOKS.append(hook)


def register_workbook_expiry_hook(hook) -> None:
    """Register callable(workbook_id) invoked when an active workbook expires."""
    if hook not in _WORKBOOK_EXPIRY_HOOKS:
        _WORKBOOK_EXPIRY_HOOKS.append(hook)


def retention_days() -> int:
    """Enforce retention period strictly capped at 10 days (code-level fallback)."""
    configured = int(current_app.config.get("RETENTION_DAYS", 10))
    return min(max(configured, 1), 10)


def stamp_retention_fields(created_at: datetime | None = None) -> dict:
    created = ensure_utc(created_at) or utc_now()
    return {
        "created_at": created,
        "expires_at": compute_expiry(created, retention_days()),
        "retention_status": "ACTIVE",
        "scheduled_deletion_status": "SCHEDULED",
    }


def is_record_accessible(record, reference: datetime | None = None) -> bool:
    """Return False if any record (including User or Workbook) is expired/deleted/purged."""
    if record is None:
        return False
    if getattr(record, "retention_status", "ACTIVE") != "ACTIVE":
        return False
    if getattr(record, "scheduled_deletion_status", "SCHEDULED") == "DELETED":
        return False
    if is_expired(getattr(record, "expires_at", None), reference=reference):
        return False
    return True


def _safe_remove_file(base_dir: Path, filename: str | None) -> bool:
    if not filename:
        return False
    try:
        target = resolve_confined_path(base_dir, filename)
    except UnsafeFileError:
        logger.warning("Refused to delete file outside confined directory: %s", filename)
        return False
    if target.exists() and target.is_file():
        target.unlink()
        return True
    return False


def purge_expired_files(directories: Iterable[Path], reference: datetime | None = None) -> int:
    """Delete expired files (including temp artifacts) recursively inside confined directories."""
    ref = ensure_utc(reference) or utc_now()
    cutoff_seconds = retention_days() * 86400
    removed = 0
    for directory in directories:
        if not directory.exists() or not directory.is_dir():
            continue
        for entry in directory.rglob("*"):
            if not entry.is_file() or entry.name == ".gitkeep":
                continue
            try:
                if (ref.timestamp() - entry.stat().st_mtime) >= cutoff_seconds:
                    entry.unlink()
                    removed += 1
            except OSError as exc:
                logger.warning("Failed to delete expired file %s: %s", entry, exc)
    return removed


def delete_workbook_storage_files(workbook: Workbook) -> int:
    removed = 0
    if not workbook.stored_filename:
        return 0
    for scope_dir in (
        current_app.config["UPLOAD_STAGING_DIR"],
        current_app.config["ACTIVE_WORKBOOK_DIR"],
    ):
        if _safe_remove_file(Path(scope_dir), workbook.stored_filename):
            removed += 1
    return removed


def is_backup_eligible_for_restore(backup_path: Path, reference: datetime | None = None) -> bool:
    """Block restoring backups older than the 10-day retention boundary."""
    if not backup_path.exists() or not backup_path.is_file():
        return False
    backup_root = Path(current_app.config["BACKUP_DIR"]).resolve()
    try:
        resolved = resolve_confined_path(
            backup_root, str(backup_path.resolve().relative_to(backup_root))
        )
    except (ValueError, UnsafeFileError):
        return False
    ref = ensure_utc(reference) or utc_now()
    return (ref.timestamp() - resolved.stat().st_mtime) < (retention_days() * 86400)


def _sqlite_compact_after_purge() -> bool:
    """Checkpoint WAL journal and VACUUM freelist pages using AUTOCOMMIT outside any transaction."""
    uri = str(current_app.config.get("SQLALCHEMY_DATABASE_URI", ""))
    if not uri.startswith("sqlite") or ":memory:" in uri:
        return False
    try:
        with db.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
            conn.execute(text("VACUUM"))
        return True
    except Exception as exc:
        logger.warning("SQLite compaction skipped: %s", exc)
        return False


def clear_scheduler_lease_workbook_references(
    workbook_ids: Iterable[str] | None = None,
    *,
    clear_orphaned: bool = False,
    reference: datetime | None = None,
) -> int:
    """Clear expired, deleted, replaced, or orphaned workbook IDs from SchedulerLease rows.

    Updates strictly ``last_completed_workbook_id`` to ``None`` so active lease
    ownership tokens, generation fencing, heartbeats, and slot-completion dates
    remain intact without retaining workbook identifiers past their lifetime.
    """
    ref = ensure_utc(reference) or utc_now()
    explicit_ids = [str(wb_id).strip() for wb_id in (workbook_ids or []) if wb_id]
    conds = []
    if explicit_ids:
        conds.append(SchedulerLease.last_completed_workbook_id.in_(explicit_ids))
    if clear_orphaned:
        active_wb_ids = [
            row[0]
            for row in db.session.query(Workbook.id)
            .filter(
                Workbook.is_active.is_(True),
                Workbook.state == WorkbookState.ACTIVE.value,
                Workbook.retention_status == "ACTIVE",
                Workbook.scheduled_deletion_status != "DELETED",
                Workbook.expires_at > ref,
            )
            .all()
        ]
        if active_wb_ids:
            conds.append(~SchedulerLease.last_completed_workbook_id.in_(active_wb_ids))
        else:
            conds.append(SchedulerLease.last_completed_workbook_id.is_not(None))
    if not conds:
        return 0
    return int(
        SchedulerLease.query.filter(
            SchedulerLease.last_completed_workbook_id.is_not(None),
            sa_or(*conds),
        ).update(
            {SchedulerLease.last_completed_workbook_id: None},
            synchronize_session=False,
        )
        or 0
    )


def has_any_expired_records(reference: datetime | None = None) -> bool:
    """Fast indexed check so before_request stays lightweight when nothing is expired."""
    ref = ensure_utc(reference) or utc_now()
    for model in (
        Workbook,
        User,
        Asset,
        PendingUpdate,
        RenewalEvent,
        AuthorisedContact,
        ContactVerificationChallenge,
        AssetAccessAssignment,
        Conversation,
        ConversationLog,
        MessageAttachment,
        NotificationLog,
        EmailDeliveryRecord,
        GmailOAuthState,
        GmailIntegration,
        PushDeliveryRecord,
        PushSubscription,
        MonitoringLog,
        MonitoringRun,
        MessageProcessingJob,
        CustomFieldDefinition,
        AssetCustomFieldValue,
        IncomingRenewalMessage,
        RenewalVerificationCase,
        RenewalConfirmationDelivery,
        WorkbookGuidance,
        WorkbookStatusHistory,
        AuditLog,
    ):
        if db.session.query(model.id).filter(model.expires_at <= ref).first() is not None:
            return True
    if db.session.query(GmailOAuthState.id).filter(GmailOAuthState.state_expires_at <= ref).first() is not None:
        return True
    if (
        db.session.query(PushSubscription.id)
        .filter(
            PushSubscription.subscription_expires_at.is_not(None),
            PushSubscription.subscription_expires_at <= ref,
        )
        .first()
        is not None
    ):
        return True
    # Only inactive or expired-TTL SchedulerLease rows are eligible for purge;
    # actively owned RUNNING leases (lease_expires_at > ref) must never be deleted.
    if (
        db.session.query(SchedulerLease.id)
        .filter(
            SchedulerLease.expires_at <= ref,
            ~(
                (SchedulerLease.worker_state == "RUNNING")
                & (SchedulerLease.lease_expires_at.is_not(None))
                & (SchedulerLease.lease_expires_at > ref)
            ),
        )
        .first()
        is not None
    ):
        return True
    # Active leases must never retain an expired, deleted, or replaced workbook ID.
    active_wb_ids = [
        row[0]
        for row in db.session.query(Workbook.id)
        .filter(
            Workbook.is_active.is_(True),
            Workbook.state == WorkbookState.ACTIVE.value,
            Workbook.retention_status == "ACTIVE",
            Workbook.scheduled_deletion_status != "DELETED",
            Workbook.expires_at > ref,
        )
        .all()
    ]
    stale_ref_query = db.session.query(SchedulerLease.id).filter(
        SchedulerLease.last_completed_workbook_id.is_not(None)
    )
    if active_wb_ids:
        stale_ref_query = stale_ref_query.filter(
            ~SchedulerLease.last_completed_workbook_id.in_(active_wb_ids)
        )
    if stale_ref_query.first() is not None:
        return True
    if (
        db.session.query(SystemSetting.id)
        .filter(
            SystemSetting.expires_at.is_not(None),
            SystemSetting.expires_at <= ref,
            ~SystemSetting.setting_key.in_(TECHNICAL_SETTING_KEYS),
        )
        .first()
        is not None
    ):
        return True
    return False


def purge_if_any_expired(reference: datetime | None = None) -> dict | None:
    """Run full purge only when expired rows exist (safe on first request after downtime)."""
    if has_any_expired_records(reference=reference):
        return purge_expired_data(reference=reference)
    return None


def purge_expired_data(reference: datetime | None = None, compact_db: bool = True) -> dict:
    """Hard-delete expired records across ALL retained tables (including users) and files.

    Idempotent: running repeatedly with no newly expired records is a safe no-op.
    """
    ref = ensure_utc(reference) or utc_now()
    counts = {
        "workbooks_purged": 0,
        "active_workbook_expired": False,
        "users_purged": 0,
        "assets_purged": 0,
        "pending_purged": 0,
        "renewals_purged": 0,
        "guidance_purged": 0,
        "history_purged": 0,
        "contacts_purged": 0,
        "challenges_purged": 0,
        "asset_access_purged": 0,
        "conversations_purged": 0,
        "conversation_threads_purged": 0,
        "attachments_purged": 0,
        "notifications_purged": 0,
        "email_deliveries_purged": 0,
        "incoming_messages_purged": 0,
        "verification_cases_purged": 0,
        "confirmation_deliveries_purged": 0,
        "gmail_oauth_states_purged": 0,
        "gmail_integrations_purged": 0,
        "push_deliveries_purged": 0,
        "push_subscriptions_purged": 0,
        "monitoring_purged": 0,
        "monitoring_runs_purged": 0,
        "scheduler_leases_purged": 0,
        "scheduler_lease_workbook_refs_cleared": 0,
        "audit_purged": 0,
        "settings_purged": 0,
        "files_removed": 0,
        "external_purged": 0,
        "sqlite_compacted": False,
    }

    expired_active_ids: list[str] = []
    expired_workbook_ids: list[str] = []

    # 1. Expired workbooks cascade-delete dependent rows & remove files
    expired_workbooks = Workbook.query.filter(Workbook.expires_at <= ref).all()
    for wb in expired_workbooks:
        expired_workbook_ids.append(wb.id)
        if wb.is_active:
            counts["active_workbook_expired"] = True
            expired_active_ids.append(wb.id)
        wb.retention_status = "PURGED"
        wb.scheduled_deletion_status = "DELETED"
        if wb.state not in (WorkbookState.DELETED.value, WorkbookState.EXPIRED.value):
            wb.state = WorkbookState.EXPIRED.value
        wb.is_active = False
        wb.deletion_status = "EXPIRED_PURGED"
        wb.parsed_payload_json = None
        wb.validation_summary_json = {}
        counts["files_removed"] += delete_workbook_storage_files(wb)
        db.session.delete(wb)
        counts["workbooks_purged"] += 1

    # 2a. Delete physical files for expired attachments (or attachments under expired threads/messages)
    # BEFORE cascading SQL deletes remove stored_filename metadata.
    expired_conv_ids = [r[0] for r in db.session.query(Conversation.id).filter(Conversation.expires_at <= ref).all()]
    expired_msg_ids = [r[0] for r in db.session.query(ConversationLog.id).filter(ConversationLog.expires_at <= ref).all()]
    att_query = MessageAttachment.query.filter(MessageAttachment.expires_at <= ref)
    if expired_conv_ids or expired_msg_ids:
        from sqlalchemy import or_ as sa_or

        conds = [MessageAttachment.expires_at <= ref]
        if expired_conv_ids:
            conds.append(MessageAttachment.conversation_id.in_(expired_conv_ids))
        if expired_msg_ids:
            conds.append(MessageAttachment.message_id.in_(expired_msg_ids))
        att_query = MessageAttachment.query.filter(sa_or(*conds))
    expired_attachments = att_query.all()
    att_dir = Path(current_app.config["ATTACHMENTS_DIR"]) if current_app.config.get("ATTACHMENTS_DIR") else None
    if att_dir is not None:
        for att in expired_attachments:
            if _safe_remove_file(att_dir, att.stored_filename):
                counts["files_removed"] += 1
    if expired_attachments:
        att_ids = [att.id for att in expired_attachments]
        counts["attachments_purged"] = MessageAttachment.query.filter(
            MessageAttachment.id.in_(att_ids)
        ).delete(synchronize_session=False)

    # 2b. Hard-delete independently expired rows across ALL operational tables
    counts["chat_jobs_purged"] = MessageProcessingJob.query.filter(
        MessageProcessingJob.expires_at <= ref
    ).delete(synchronize_session=False)
    counts["conversations_purged"] = ConversationLog.query.filter(
        ConversationLog.expires_at <= ref
    ).delete(synchronize_session=False)
    counts["conversation_threads_purged"] = Conversation.query.filter(
        Conversation.expires_at <= ref
    ).delete(synchronize_session=False)
    counts["custom_field_values_purged"] = AssetCustomFieldValue.query.filter(
        AssetCustomFieldValue.expires_at <= ref
    ).delete(synchronize_session=False)
    counts["custom_field_defs_purged"] = CustomFieldDefinition.query.filter(
        CustomFieldDefinition.expires_at <= ref
    ).delete(synchronize_session=False)
    counts["notifications_purged"] = NotificationLog.query.filter(
        NotificationLog.expires_at <= ref
    ).delete(synchronize_session=False)
    counts["email_deliveries_purged"] = EmailDeliveryRecord.query.filter(
        EmailDeliveryRecord.expires_at <= ref
    ).delete(synchronize_session=False)
    counts["confirmation_deliveries_purged"] = RenewalConfirmationDelivery.query.filter(
        RenewalConfirmationDelivery.expires_at <= ref
    ).delete(synchronize_session=False)
    counts["verification_cases_purged"] = RenewalVerificationCase.query.filter(
        RenewalVerificationCase.expires_at <= ref
    ).delete(synchronize_session=False)
    counts["incoming_messages_purged"] = IncomingRenewalMessage.query.filter(
        IncomingRenewalMessage.expires_at <= ref
    ).delete(synchronize_session=False)
    counts["gmail_oauth_states_purged"] = GmailOAuthState.query.filter(
        sa_or(GmailOAuthState.expires_at <= ref, GmailOAuthState.state_expires_at <= ref)
    ).delete(synchronize_session=False)
    counts["push_deliveries_purged"] = PushDeliveryRecord.query.filter(
        PushDeliveryRecord.expires_at <= ref
    ).delete(synchronize_session=False)
    counts["monitoring_purged"] = MonitoringLog.query.filter(
        MonitoringLog.expires_at <= ref
    ).delete(synchronize_session=False)
    counts["monitoring_runs_purged"] = MonitoringRun.query.filter(
        MonitoringRun.expires_at <= ref
    ).delete(synchronize_session=False)
    # Preserve strictly active technical coordination leases (RUNNING with live TTL);
    # all inactive/stale expired leases and all expired operational history are hard-deleted.
    counts["scheduler_leases_purged"] = SchedulerLease.query.filter(
        SchedulerLease.expires_at <= ref,
        ~(
            (SchedulerLease.worker_state == "RUNNING")
            & (SchedulerLease.lease_expires_at.is_not(None))
            & (SchedulerLease.lease_expires_at > ref)
        ),
    ).delete(synchronize_session=False)
    counts["challenges_purged"] = ContactVerificationChallenge.query.filter(
        ContactVerificationChallenge.expires_at <= ref
    ).delete(synchronize_session=False)
    counts["asset_access_purged"] = AssetAccessAssignment.query.filter(
        AssetAccessAssignment.expires_at <= ref
    ).delete(synchronize_session=False)
    expired_contact_ids = [
        r[0] for r in db.session.query(AuthorisedContact.id).filter(AuthorisedContact.expires_at <= ref).all()
    ]
    if expired_contact_ids:
        counts["push_deliveries_purged"] += PushDeliveryRecord.query.filter(
            PushDeliveryRecord.contact_id.in_(expired_contact_ids)
        ).delete(synchronize_session=False)
        counts["push_subscriptions_purged"] += PushSubscription.query.filter(
            PushSubscription.contact_id.in_(expired_contact_ids)
        ).delete(synchronize_session=False)
    counts["contacts_purged"] = AuthorisedContact.query.filter(
        AuthorisedContact.expires_at <= ref
    ).delete(synchronize_session=False)
    counts["assets_purged"] = Asset.query.filter(Asset.expires_at <= ref).delete(
        synchronize_session=False
    )
    counts["pending_purged"] = PendingUpdate.query.filter(PendingUpdate.expires_at <= ref).delete(
        synchronize_session=False
    )
    counts["renewals_purged"] = RenewalEvent.query.filter(RenewalEvent.expires_at <= ref).delete(
        synchronize_session=False
    )
    counts["guidance_purged"] = WorkbookGuidance.query.filter(
        WorkbookGuidance.expires_at <= ref
    ).delete(synchronize_session=False)
    counts["history_purged"] = WorkbookStatusHistory.query.filter(
        WorkbookStatusHistory.expires_at <= ref
    ).delete(synchronize_session=False)
    counts["audit_purged"] = AuditLog.query.filter(AuditLog.expires_at <= ref).delete(
        synchronize_session=False
    )

    # 3. Hard-delete expired User records (no indefinite usernames, emails, or password hashes)
    expired_user_ids = [r[0] for r in db.session.query(User.id).filter(User.expires_at <= ref).all()]
    if expired_user_ids:
        # Remove stored OAuth tokens/credentials when their integration owner expires
        counts["gmail_integrations_purged"] += GmailIntegration.query.filter(
            GmailIntegration.connected_by_user_id.in_(expired_user_ids)
        ).delete(synchronize_session=False)
        counts["push_deliveries_purged"] += PushDeliveryRecord.query.filter(
            PushDeliveryRecord.user_id.in_(expired_user_ids)
        ).delete(synchronize_session=False)
        counts["push_subscriptions_purged"] += PushSubscription.query.filter(
            PushSubscription.user_id.in_(expired_user_ids)
        ).delete(synchronize_session=False)
    expired_sub_ids = [
        r[0]
        for r in db.session.query(PushSubscription.id)
        .filter(
            sa_or(
                PushSubscription.expires_at <= ref,
                (
                    PushSubscription.subscription_expires_at.is_not(None)
                    & (PushSubscription.subscription_expires_at <= ref)
                ),
            )
        )
        .all()
    ]
    if expired_sub_ids:
        counts["push_deliveries_purged"] += PushDeliveryRecord.query.filter(
            PushDeliveryRecord.subscription_id.in_(expired_sub_ids)
        ).delete(synchronize_session=False)
        counts["push_subscriptions_purged"] += PushSubscription.query.filter(
            PushSubscription.id.in_(expired_sub_ids)
        ).delete(synchronize_session=False)
    counts["gmail_integrations_purged"] += GmailIntegration.query.filter(
        GmailIntegration.expires_at <= ref
    ).delete(synchronize_session=False)
    counts["users_purged"] = User.query.filter(User.expires_at <= ref).delete(
        synchronize_session=False
    )

    # 4. Delete expired non-technical settings only; keep minimal non-user-specific technical config
    # (and code-level defaults always apply if technical settings are absent)
    counts["settings_purged"] = SystemSetting.query.filter(
        SystemSetting.expires_at.is_not(None),
        SystemSetting.expires_at <= ref,
        ~SystemSetting.setting_key.in_(TECHNICAL_SETTING_KEYS),
    ).delete(synchronize_session=False)

    # 5. If an active workbook expired (or none remains active), force workbook_active_state = NO_ACTIVE_WORKBOOK
    remaining_active = Workbook.query.filter(
        Workbook.is_active.is_(True),
        Workbook.state == WorkbookState.ACTIVE.value,
        Workbook.expires_at > ref,
        Workbook.retention_status == "ACTIVE",
    ).first()
    if counts["active_workbook_expired"] or remaining_active is None:
        set_system_workbook_state(WorkbookState.NO_ACTIVE_WORKBOOK.value)

    # 5b. Clear expired, deleted, replaced, or orphaned workbook references from surviving
    # SchedulerLease rows WITHOUT deleting active leases or altering fencing state.
    counts["scheduler_lease_workbook_refs_cleared"] = clear_scheduler_lease_workbook_references(
        expired_workbook_ids, clear_orphaned=True, reference=ref
    )

    for hook in _EXTERNAL_PURGE_HOOKS:
        counts["external_purged"] += int(hook(ref) or 0)

    db.session.commit()

    # 6. Cancel scheduled monitoring jobs & notifications for expired active workbooks
    for wb_id in expired_active_ids:
        for hook in _WORKBOOK_EXPIRY_HOOKS:
            hook(wb_id)

    # 7. Compact SQLite WAL journal / freelist pages safely outside transaction
    total_db_purged = sum(
        counts[k]
        for k in (
            "workbooks_purged",
            "users_purged",
            "assets_purged",
            "pending_purged",
            "renewals_purged",
            "guidance_purged",
            "history_purged",
            "contacts_purged",
            "challenges_purged",
            "asset_access_purged",
            "conversations_purged",
            "conversation_threads_purged",
            "chat_jobs_purged",
            "custom_field_values_purged",
            "custom_field_defs_purged",
            "attachments_purged",
            "notifications_purged",
            "email_deliveries_purged",
            "gmail_oauth_states_purged",
            "gmail_integrations_purged",
            "push_deliveries_purged",
            "push_subscriptions_purged",
            "monitoring_purged",
            "monitoring_runs_purged",
            "scheduler_leases_purged",
            "incoming_messages_purged",
            "verification_cases_purged",
            "confirmation_deliveries_purged",
            "audit_purged",
            "settings_purged",
        )
    )
    if compact_db and total_db_purged > 0:
        counts["sqlite_compacted"] = _sqlite_compact_after_purge()

    # 8. Purge expired stored & temporary files (staging, active, backups, attachments)
    purge_dirs = [
        Path(current_app.config["UPLOAD_STAGING_DIR"]),
        Path(current_app.config["ACTIVE_WORKBOOK_DIR"]),
        Path(current_app.config["BACKUP_DIR"]),
    ]
    if current_app.config.get("ATTACHMENTS_DIR"):
        purge_dirs.append(Path(current_app.config["ATTACHMENTS_DIR"]))
    counts["files_removed"] += purge_expired_files(purge_dirs, reference=ref)
    return counts


def record_audit_event(
    actor_email: str,
    action: str,
    entity_type: str,
    entity_id: str | None = None,
    status: str = "SUCCESS",
    summary: str = "",
    actor_id: int | None = None,
) -> AuditLog:
    meta = stamp_retention_fields()
    entry = AuditLog(
        actor_id=actor_id,
        actor_identity=actor_email,
        action=action,
        target_type=entity_type,
        target_id=entity_id,
        status=status,
        action_summary=summary[:500],
        timestamp=meta["created_at"],
        **meta,
    )
    db.session.add(entry)
    return entry


def get_retention_overview(include_counts: bool = True) -> dict:
    now = utc_now()
    active_wb = Workbook.query.filter(
        Workbook.is_active.is_(True),
        Workbook.expires_at > now,
        Workbook.retention_status == "ACTIVE",
    ).first()

    retained_counts: dict[str, int] = {}
    if include_counts:
        retained_counts = {
            "users": User.query.filter(User.expires_at > now, User.retention_status == "ACTIVE").count(),
            "assets": Asset.query.filter(Asset.expires_at > now, Asset.retention_status == "ACTIVE").count(),
            "pending_updates": PendingUpdate.query.filter(
                PendingUpdate.expires_at > now, PendingUpdate.retention_status == "ACTIVE"
            ).count(),
            "renewal_events": RenewalEvent.query.filter(
                RenewalEvent.expires_at > now, RenewalEvent.retention_status == "ACTIVE"
            ).count(),
            "contacts": AuthorisedContact.query.filter(
                AuthorisedContact.expires_at > now, AuthorisedContact.retention_status == "ACTIVE"
            ).count(),
            "verification_challenges": ContactVerificationChallenge.query.filter(
                ContactVerificationChallenge.expires_at > now,
                ContactVerificationChallenge.retention_status == "ACTIVE",
            ).count(),
            "asset_assignments": AssetAccessAssignment.query.filter(
                AssetAccessAssignment.expires_at > now,
                AssetAccessAssignment.retention_status == "ACTIVE",
            ).count(),
            "conversations": ConversationLog.query.filter(
                ConversationLog.expires_at > now, ConversationLog.retention_status == "ACTIVE"
            ).count(),
            "conversation_threads": Conversation.query.filter(
                Conversation.expires_at > now, Conversation.retention_status == "ACTIVE"
            ).count(),
            "chat_jobs": MessageProcessingJob.query.filter(
                MessageProcessingJob.expires_at > now, MessageProcessingJob.retention_status == "ACTIVE"
            ).count(),
            "custom_field_definitions": CustomFieldDefinition.query.filter(
                CustomFieldDefinition.expires_at > now, CustomFieldDefinition.retention_status == "ACTIVE"
            ).count(),
            "custom_field_values": AssetCustomFieldValue.query.filter(
                AssetCustomFieldValue.expires_at > now, AssetCustomFieldValue.retention_status == "ACTIVE"
            ).count(),
            "message_attachments": MessageAttachment.query.filter(
                MessageAttachment.expires_at > now, MessageAttachment.retention_status == "ACTIVE"
            ).count(),
            "notifications": NotificationLog.query.filter(
                NotificationLog.expires_at > now, NotificationLog.retention_status == "ACTIVE"
            ).count(),
            "email_deliveries": EmailDeliveryRecord.query.filter(
                EmailDeliveryRecord.expires_at > now, EmailDeliveryRecord.retention_status == "ACTIVE"
            ).count(),
            "gmail_oauth_states": GmailOAuthState.query.filter(
                GmailOAuthState.expires_at > now, GmailOAuthState.retention_status == "ACTIVE"
            ).count(),
            "push_subscriptions": PushSubscription.query.filter(
                PushSubscription.expires_at > now, PushSubscription.retention_status == "ACTIVE"
            ).count(),
            "push_deliveries": PushDeliveryRecord.query.filter(
                PushDeliveryRecord.expires_at > now, PushDeliveryRecord.retention_status == "ACTIVE"
            ).count(),
            "monitoring_logs": MonitoringLog.query.filter(
                MonitoringLog.expires_at > now, MonitoringLog.retention_status == "ACTIVE"
            ).count(),
            "monitoring_runs": MonitoringRun.query.filter(
                MonitoringRun.expires_at > now, MonitoringRun.retention_status == "ACTIVE"
            ).count(),
            "scheduler_leases": SchedulerLease.query.filter(
                SchedulerLease.retention_status == "ACTIVE",
                (SchedulerLease.expires_at > now)
                | (
                    (SchedulerLease.worker_state == "RUNNING")
                    & (SchedulerLease.lease_expires_at.is_not(None))
                    & (SchedulerLease.lease_expires_at > now)
                ),
            ).count(),
            "audit_records": AuditLog.query.filter(
                AuditLog.expires_at > now, AuditLog.retention_status == "ACTIVE"
            ).count(),
        }

    return {
        "policy": "OPTION_B_COMPLETE_DELETION",
        "retention_days": retention_days(),
        "storage_timezone": "UTC",
        "display_timezone": current_app.config.get("DISPLAY_TIMEZONE", "Asia/Kolkata"),
        "checked_at_utc": to_utc_iso(now),
        "checked_at_display": to_ist_display(now),
        "active_workbook_expires_at_utc": to_utc_iso(active_wb.expires_at) if active_wb else None,
        "active_workbook_expires_at_display": to_ist_display(active_wb.expires_at) if active_wb else None,
        "retained_counts": retained_counts,
        "permanent_renewal_history": False,
        "users_subject_to_retention": True,
        "expired_backup_restore_blocked": True,
        "physical_erasure_note": (
            "Logical database rows, SQLite WAL journals, and stored files are purged via hard DELETE, "
            "wal_checkpoint(TRUNCATE), and VACUUM; physical erasure from SSD wear-leveling blocks "
            "cannot be guaranteed by software alone."
        ),
    }


def prevent_expired_record_access(query, model, reference: datetime | None = None):
    ref = ensure_utc(reference) or utc_now()
    return query.filter(
        model.expires_at > ref,
        model.retention_status == "ACTIVE",
        model.scheduled_deletion_status != "DELETED",
    )


def ensure_file_not_expired(path: Path, reference: datetime | None = None) -> bool:
    if not path.exists():
        return False
    ref = ensure_utc(reference) or utc_now()
    return (ref.timestamp() - os.path.getmtime(path)) < (retention_days() * 86400)
