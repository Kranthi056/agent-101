"""Durable multi-user AI chat job queue, crash recovery, and worker service (Prompt 12.4).

Strict guarantees:
- Accepted messages are saved and queued BEFORE AI processing begins.
- Short DB transactions: NO DB write transaction is ever held open while waiting on Gemini.
- Atomic claims with claim_token allow concurrent processing across distinct conversations
  while preserving message order inside each conversation.
- Stale claims from crashed workers are safely recovered to RETRY_PENDING.
- Cross-user conversation history isolation is enforced strictly per conversation_id.
- Renewal completion claims are routed through Prompt 12.3 independent verification
  and NEVER directly modify Current asset records.
"""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta
from typing import Any

from flask import current_app
from sqlalchemy import desc, or_
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.asset import Asset
from app.models.chat_job import MessageProcessingJob
from app.models.contact import AuthorisedContact
from app.models.conversation import CONVERSATION_STATUS_OPEN, Conversation, ConversationLog
from app.models.renewal_agent import RenewalVerificationCase
from app.models.user import User
from app.services.authorization_service import contact_has_asset_access, user_can_access_asset
from app.services.chat_processing_core import (
    DEFAULT_GEMINI_CHAT_MODEL,
    JOB_AI_NOT_CONFIGURED,
    JOB_CLAIMED,
    JOB_COMPLETED,
    JOB_FAILED,
    JOB_PROCESSING,
    JOB_QUEUED,
    JOB_RETRY_PENDING,
    build_asset_provenance_summary,
    build_conversation_turns,
    build_message_idempotency_key,
    build_system_instruction,
    compute_chat_retry_backoff_seconds,
    is_renewal_completion_claim,
    resolve_gemini_model,
    sanitize_chat_error,
)
from app.services.custom_field_service import (
    get_approved_custom_field_definitions,
    get_custom_field_map_for_assets,
)
from app.services.gemini_chat_service import GeminiChatError, call_gemini_interaction, is_gemini_configured
from app.services.retention_service import prevent_expired_record_access, record_audit_event
from app.services.workbook_service import get_active_workbook
from app.utils.time_utils import ensure_utc, utc_now

logger = logging.getLogger(__name__)

DEFAULT_CHAT_LEASE_KEY = "ai_chat_processing"


def enqueue_chat_job(
    *,
    conversation: Conversation,
    message: ConversationLog,
    client_request_id: str | None = None,
) -> tuple[MessageProcessingJob, bool]:
    """Persist a durable processing job idempotently. Returns (job, created_new)."""
    existing = MessageProcessingJob.query.filter_by(message_id=message.id).first()
    if existing is not None:
        return existing, False

    owner_scope = (
        f"u:{conversation.owner_user_id}"
        if conversation.owner_user_id is not None
        else f"c:{conversation.contact_id or 'anon'}"
    )
    idem_key = build_message_idempotency_key(
        owner_scope=owner_scope,
        conversation_uid=conversation.conversation_uid,
        client_request_id=client_request_id or message.message_uid,
        message_text=message.message_content,
    )
    dup_key = MessageProcessingJob.query.filter_by(idempotency_key=idem_key).first()
    if dup_key is not None:
        return dup_key, False

    now = utc_now()
    api_key = current_app.config.get("GEMINI_API_KEY", "")
    initial_status = JOB_QUEUED if is_gemini_configured(api_key) else JOB_AI_NOT_CONFIGURED
    model_name = resolve_gemini_model(current_app.config.get("GEMINI_CHAT_MODEL", DEFAULT_GEMINI_CHAT_MODEL))
    max_attempts = int(current_app.config.get("CHAT_JOB_MAX_ATTEMPTS", 3))
    exp = min(
        [d for d in (ensure_utc(conversation.expires_at), ensure_utc(message.expires_at)) if d is not None]
        or [now + timedelta(days=10)]
    )

    job = MessageProcessingJob(
        job_uid=str(uuid.uuid4()),
        conversation_id=conversation.id,
        message_id=message.id,
        owner_user_id=conversation.owner_user_id,
        contact_id=conversation.contact_id,
        idempotency_key=idem_key,
        status=initial_status,
        model_name=model_name,
        attempt_count=0,
        max_attempts=max_attempts,
        next_retry_at=now if initial_status == JOB_QUEUED else None,
        created_at=now,
        updated_at=now,
        expires_at=exp,
        retention_status="ACTIVE",
        scheduled_deletion_status="SCHEDULED",
    )
    db.session.add(job)
    try:
        db.session.flush()
        return job, True
    except IntegrityError:
        db.session.rollback()
        found = MessageProcessingJob.query.filter(
            or_(
                MessageProcessingJob.message_id == message.id,
                MessageProcessingJob.idempotency_key == idem_key,
            )
        ).first()
        if found is not None:
            return found, False
        raise


def recover_stale_chat_claims(*, stale_seconds: int | None = None) -> int:
    """Recover CLAIMED/PROCESSING jobs left behind by stopped/crashed workers."""
    now = utc_now()
    cutoff = now - timedelta(
        seconds=int(stale_seconds or current_app.config.get("CHAT_JOB_STALE_CLAIM_SECONDS", 180))
    )
    stale = MessageProcessingJob.query.filter(
        MessageProcessingJob.retention_status == "ACTIVE",
        MessageProcessingJob.status.in_([JOB_CLAIMED, JOB_PROCESSING]),
        MessageProcessingJob.claimed_at.is_not(None),
        MessageProcessingJob.claimed_at <= cutoff,
    ).all()
    recovered = 0
    for job in stale:
        if int(job.attempt_count or 0) >= int(job.max_attempts or 3):
            job.status = JOB_FAILED
            job.last_error_code = "STALE_CLAIM_EXHAUSTED"
            job.last_error_summary = "Worker stopped unexpectedly and retry limit was reached."
        else:
            job.status = JOB_RETRY_PENDING
            job.next_retry_at = now
            job.last_error_code = "WORKER_INTERRUPTED"
            job.last_error_summary = "Recovered from interrupted worker; queued for safe retry."
        job.claim_token = None
        job.updated_at = now
        recovered += 1
    if recovered:
        db.session.commit()
    return recovered


def _load_authorized_assets_for_conversation(conv: Conversation) -> list[dict[str, Any]]:
    active_wb = get_active_workbook()
    if active_wb is None:
        return []
    assets = prevent_expired_record_access(
        Asset.query.filter_by(workbook_id=active_wb.id), Asset
    ).all()

    user = db.session.get(User, conv.owner_user_id) if conv.owner_user_id else None
    contact = db.session.get(AuthorisedContact, conv.contact_id) if conv.contact_id else None

    permitted: list[Asset] = []
    for a in assets:
        if conv.asset_code and a.asset_id != conv.asset_code:
            continue
        if user is not None:
            if user_can_access_asset(user, a.asset_id):
                permitted.append(a)
        elif contact is not None:
            if contact_has_asset_access(contact, a.asset_id):
                permitted.append(a)

    cf_map = get_custom_field_map_for_assets([a.id for a in permitted], approved_only=True)
    out: list[dict[str, Any]] = []
    for a in permitted:
        d = a.to_dict()
        d["custom_fields"] = cf_map.get(a.id, {})
        out.append(build_asset_provenance_summary(d))
    return out


def _maybe_create_verification_case_from_chat(conv: Conversation, msg: ConversationLog) -> str | None:
    """If the user claims a renewal was completed, route through Prompt 12.3 safe intake."""
    if not is_renewal_completion_claim(msg.message_content):
        return None
    try:
        from app.services.incoming_gmail_service import process_incoming_renewal_message

        contact = db.session.get(AuthorisedContact, conv.contact_id) if conv.contact_id else None
        if contact is None and conv.sender_identity:
            contact = AuthorisedContact.query.filter(
                db.func.lower(AuthorisedContact.email_address) == conv.sender_identity.strip().lower()
            ).first()
        if contact is None:
            return None
        res = process_incoming_renewal_message(
            gmail_message_id=f"chatjob-{msg.message_uid}",
            gmail_thread_id=conv.conversation_uid,
            from_header=conv.sender_identity or contact.email_address,
            subject=conv.subject or f"Agent Chat renewal claim ({conv.asset_code or ''})",
            body_text=msg.message_content,
            source_channel="AGENT_CHAT",
            forced_contact=contact,
            skip_header_auth=True,
        )
        return res.get("case_code")
    except Exception:
        logger.exception("Renewal claim routing failed for message %s", msg.message_uid)
        return None


def process_chat_jobs_cycle(*, worker_id: str = "chat-worker", llm_callable=None) -> dict[str, Any]:
    """Process eligible chat jobs with short DB transactions & strict per-conversation ordering."""
    summary = {"recovered": 0, "claimed": 0, "completed": 0, "retried": 0, "failed": 0, "unconfigured": 0}
    summary["recovered"] = recover_stale_chat_claims()

    now = utc_now()
    api_key = current_app.config.get("GEMINI_API_KEY", "")
    has_key = is_gemini_configured(api_key) or llm_callable is not None
    if not has_key:
        # Leave jobs preserved honestly as AI_NOT_CONFIGURED (never silently drop or fake)
        queued = MessageProcessingJob.query.filter(
            MessageProcessingJob.retention_status == "ACTIVE",
            MessageProcessingJob.status == JOB_QUEUED,
        ).all()
        for qj in queued:
            qj.status = JOB_AI_NOT_CONFIGURED
            qj.last_error_code = "AI_NOT_CONFIGURED"
            qj.last_error_summary = "GEMINI_API_KEY is not configured on the server."
            qj.updated_at = now
            summary["unconfigured"] += 1
        if queued:
            db.session.commit()
        return summary

    batch = int(current_app.config.get("CHAT_JOB_BATCH_SIZE", 10))
    base_backoff = int(current_app.config.get("CHAT_JOB_BASE_BACKOFF_SECONDS", 30))
    max_backoff = int(current_app.config.get("CHAT_JOB_MAX_BACKOFF_SECONDS", 900))
    timeout_sec = float(current_app.config.get("GEMINI_CHAT_TIMEOUT_SECONDS", 25.0))
    model_name = resolve_gemini_model(current_app.config.get("GEMINI_CHAT_MODEL", DEFAULT_GEMINI_CHAT_MODEL))

    candidates = (
        MessageProcessingJob.query.filter(
            MessageProcessingJob.retention_status == "ACTIVE",
            MessageProcessingJob.status.in_([JOB_QUEUED, JOB_RETRY_PENDING]),
            or_(
                MessageProcessingJob.next_retry_at.is_(None),
                MessageProcessingJob.next_retry_at <= now,
            ),
        )
        .order_by(MessageProcessingJob.conversation_id.asc(), MessageProcessingJob.created_at.asc(), MessageProcessingJob.id.asc())
        .limit(batch)
        .all()
    )

    seen_convs: set[int] = set()
    for cand in candidates:
        # Enforce strict FIFO order within each conversation (at most 1 active job per conv)
        if cand.conversation_id in seen_convs:
            continue
        busy = MessageProcessingJob.query.filter(
            MessageProcessingJob.conversation_id == cand.conversation_id,
            MessageProcessingJob.status.in_([JOB_CLAIMED, JOB_PROCESSING]),
            MessageProcessingJob.id != cand.id,
        ).first()
        if busy is not None:
            continue
        seen_convs.add(cand.conversation_id)

        claim_tok = uuid.uuid4().hex
        claimed = MessageProcessingJob.query.filter(
            MessageProcessingJob.id == cand.id,
            MessageProcessingJob.status.in_([JOB_QUEUED, JOB_RETRY_PENDING]),
        ).update(
            {
                MessageProcessingJob.status: JOB_CLAIMED,
                MessageProcessingJob.worker_id: worker_id[:120],
                MessageProcessingJob.claim_token: claim_tok,
                MessageProcessingJob.claimed_at: now,
                MessageProcessingJob.attempt_count: int(cand.attempt_count or 0) + 1,
                MessageProcessingJob.updated_at: now,
            },
            synchronize_session=False,
        )
        db.session.commit()
        if not claimed:
            continue
        summary["claimed"] += 1

        # Snapshot context inside a short transaction, then release DB lock BEFORE Gemini HTTP call
        job = db.session.get(MessageProcessingJob, cand.id)
        if job is None or job.claim_token != claim_tok:
            continue
        conv = db.session.get(Conversation, job.conversation_id)
        msg = db.session.get(ConversationLog, job.message_id)
        if conv is None or msg is None:
            job.status = JOB_FAILED
            job.last_error_code = "PARENT_MISSING"
            job.last_error_summary = "Conversation or message expired before processing."
            db.session.commit()
            summary["failed"] += 1
            continue

        job.status = JOB_PROCESSING
        job.started_at = utc_now()
        msg.processing_status = JOB_PROCESSING
        case_code = _maybe_create_verification_case_from_chat(conv, msg)
        if case_code:
            job.renewal_case_code = case_code

        allowed_assets = _load_authorized_assets_for_conversation(conv)
        cf_defs = get_approved_custom_field_definitions()
        asset_codes = [a["asset_id"] for a in allowed_assets if a.get("asset_id")]
        open_cases: list[dict[str, Any]] = []
        if asset_codes:
            rows = (
                prevent_expired_record_access(RenewalVerificationCase.query, RenewalVerificationCase)
                .filter(RenewalVerificationCase.renewal_type.in_(["DOMAIN", "SSL"]))
                .order_by(desc(RenewalVerificationCase.updated_at))
                .limit(10)
                .all()
            )
            open_cases = [
                {
                    "case_code": r.case_code,
                    "renewal_type": r.renewal_type,
                    "verification_status": r.verification_status,
                    "outcome_code": r.outcome_code,
                }
                for r in rows
                if r.asset is not None and r.asset.asset_id in asset_codes
            ]

        # Strict per-conversation isolation: ONLY load retained messages from conv.id
        conv_msgs = (
            prevent_expired_record_access(
                ConversationLog.query.filter_by(conversation_id=conv.id), ConversationLog
            )
            .filter(ConversationLog.id <= msg.id)
            .order_by(ConversationLog.message_timestamp.asc(), ConversationLog.id.asc())
            .all()
        )
        turns = build_conversation_turns([m.to_dict() for m in conv_msgs], max_turns=16)
        renewal_note = (
            f"A renewal claim was logged under verification case {case_code}. Current asset records "
            "were NOT updated automatically; explain that independent verification is required."
            if case_code
            else None
        )
        sys_inst = build_system_instruction(
            allowed_assets=allowed_assets,
            custom_field_defs=cf_defs,
            pending_cases=open_cases,
            renewal_claim_note=renewal_note,
        )
        job_id_val = job.id
        db.session.commit()  # Release SQLite write lock BEFORE external Gemini call!

        # --- External Gemini call (NO open DB write transaction!) ---
        try:
            caller = llm_callable or (
                lambda **kw: call_gemini_interaction(api_key=api_key, timeout_seconds=timeout_sec, **kw)
            )
            result = caller(system_instruction=sys_inst, turns=turns, model=model_name)
            reply_text = str(result.get("text") or "").strip()
            used_model = str(result.get("model") or model_name)
        except GeminiChatError as exc:
            job = db.session.get(MessageProcessingJob, job_id_val)
            if job is not None and job.claim_token == claim_tok:
                job.last_error_code = exc.error_code[:64]
                job.last_error_summary = sanitize_chat_error(str(exc), 450)
                if exc.error_code == "AI_NOT_CONFIGURED":
                    job.status = JOB_AI_NOT_CONFIGURED
                    summary["unconfigured"] += 1
                elif exc.retryable and int(job.attempt_count or 0) < int(job.max_attempts or 3):
                    job.status = JOB_RETRY_PENDING
                    delay = compute_chat_retry_backoff_seconds(int(job.attempt_count or 1), base_backoff, max_backoff)
                    job.next_retry_at = utc_now() + timedelta(seconds=delay)
                    summary["retried"] += 1
                else:
                    job.status = JOB_FAILED
                    summary["failed"] += 1
                msg = db.session.get(ConversationLog, job.message_id)
                if msg is not None:
                    msg.processing_status = job.status
                job.claim_token = None
                job.updated_at = utc_now()
                db.session.commit()
            continue
        except Exception as exc:
            job = db.session.get(MessageProcessingJob, job_id_val)
            if job is not None and job.claim_token == claim_tok:
                job.last_error_code = "UNEXPECTED_ERROR"
                job.last_error_summary = sanitize_chat_error(str(exc), 450)
                if int(job.attempt_count or 0) < int(job.max_attempts or 3):
                    job.status = JOB_RETRY_PENDING
                    delay = compute_chat_retry_backoff_seconds(int(job.attempt_count or 1), base_backoff, max_backoff)
                    job.next_retry_at = utc_now() + timedelta(seconds=delay)
                    summary["retried"] += 1
                else:
                    job.status = JOB_FAILED
                    summary["failed"] += 1
                job.claim_token = None
                job.updated_at = utc_now()
                db.session.commit()
            continue

        # --- Commit outbound reply atomically in a short transaction ---
        done_at = utc_now()
        job = db.session.get(MessageProcessingJob, job_id_val)
        conv = db.session.get(Conversation, job.conversation_id) if job else None
        msg = db.session.get(ConversationLog, job.message_id) if job else None
        if job is None or conv is None or msg is None or job.claim_token != claim_tok:
            db.session.rollback()
            continue

        reply_msg = ConversationLog(
            message_uid=str(uuid.uuid4()),
            conversation_id=conv.id,
            user_id=None,
            contact_id=conv.contact_id,
            sender_identity="agent",
            recipient_identity=conv.sender_identity or "user",
            channel=conv.channel,
            asset_id=conv.asset_id,
            asset_code=conv.asset_code,
            message_direction="OUTBOUND",
            message_content=reply_text,
            message_timestamp=done_at,
            processing_status=JOB_COMPLETED,
            created_at=done_at,
            expires_at=min(ensure_utc(conv.expires_at), ensure_utc(msg.expires_at)),
            retention_status="ACTIVE",
            scheduled_deletion_status="SCHEDULED",
        )
        db.session.add(reply_msg)
        db.session.flush()

        msg.processing_status = JOB_COMPLETED
        conv.status = CONVERSATION_STATUS_OPEN
        conv.updated_at = done_at
        job.response_message_id = reply_msg.id
        job.model_name = used_model
        job.status = JOB_COMPLETED
        job.completed_at = done_at
        job.claim_token = None
        job.last_error_code = None
        job.last_error_summary = None
        job.updated_at = done_at

        record_audit_event(
            "ai_chat_worker",
            "CHAT_JOB_COMPLETED",
            "conversation",
            conv.conversation_uid,
            "SUCCESS",
            f"job={job.job_uid} model={used_model} attempt={job.attempt_count}",
        )
        db.session.commit()
        summary["completed"] += 1

    return summary


def get_chat_monitor_snapshot() -> dict[str, Any]:
    """Administrator monitoring snapshot for conversations, queue states, and worker health."""
    now = utc_now()
    active_convs = prevent_expired_record_access(Conversation.query, Conversation).count()
    jobs = prevent_expired_record_access(MessageProcessingJob.query, MessageProcessingJob).order_by(
        desc(MessageProcessingJob.updated_at)
    ).limit(50).all()

    counts = {
        JOB_QUEUED: 0,
        JOB_CLAIMED: 0,
        JOB_PROCESSING: 0,
        JOB_COMPLETED: 0,
        JOB_RETRY_PENDING: 0,
        JOB_FAILED: 0,
        JOB_AI_NOT_CONFIGURED: 0,
    }
    all_jobs = prevent_expired_record_access(MessageProcessingJob.query, MessageProcessingJob).all()
    for j in all_jobs:
        counts[j.status] = counts.get(j.status, 0) + 1

    from app.models.monitoring import SchedulerLease

    lease = SchedulerLease.query.filter_by(lease_key=DEFAULT_CHAT_LEASE_KEY).first()
    worker_state = lease.worker_state if lease else "STOPPED"
    lease_live = bool(
        lease and lease.worker_state == "RUNNING" and lease.lease_expires_at and ensure_utc(lease.lease_expires_at) > now
    )
    return {
        "active_conversations": active_convs,
        "counts": counts,
        "ai_configured": is_gemini_configured(current_app.config.get("GEMINI_API_KEY", "")),
        "model": resolve_gemini_model(current_app.config.get("GEMINI_CHAT_MODEL", DEFAULT_GEMINI_CHAT_MODEL)),
        "worker": {
            "state": worker_state if lease_live else ("STALE" if worker_state == "RUNNING" else worker_state),
            "worker_id": lease.worker_id if lease else None,
            "lease_live": lease_live,
        },
        "recent_jobs": [j.to_safe_dict() for j in jobs],
    }


def retry_chat_job_by_uid(job_uid: str, actor_email: str) -> dict[str, Any]:
    job = prevent_expired_record_access(
        MessageProcessingJob.query.filter_by(job_uid=str(job_uid).strip()), MessageProcessingJob
    ).first()
    if job is None:
        raise ValueError("Chat processing job not found or expired.")
    job.status = JOB_QUEUED if is_gemini_configured(current_app.config.get("GEMINI_API_KEY", "")) else JOB_AI_NOT_CONFIGURED
    job.next_retry_at = utc_now()
    job.claim_token = None
    job.last_error_code = None
    job.last_error_summary = None
    job.updated_at = utc_now()
    record_audit_event(actor_email, "CHAT_JOB_MANUAL_RETRY", "chat_job", job.job_uid, "SUCCESS", f"status={job.status}")
    db.session.commit()
    return job.to_safe_dict()
