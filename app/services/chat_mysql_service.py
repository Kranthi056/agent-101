"""Pure-PyMySQL multi-user AI chat & durable worker service (Phase 4.4).

Zero SQLAlchemy imports. Guarantees:
- Strict conversation ownership & asset-level authorization on every read/write/delete.
- Zero cross-user context leakage (loads ONLY the target conversation's messages and
  assets authorized for that specific user).
- Zero secrets or credentials sent to Gemini.
- Short DB transactions: NO database lock is held during outbound Gemini API calls.
- Idempotent message intake (unique client_request_id / idempotency_key).
- Supports 4+ simultaneous users via FOR UPDATE SKIP LOCKED claiming.
- Safe retry/backoff for transient Gemini errors; permanent errors stop cleanly.
- Optional minimal Firebase RTDB event emission (best-effort, non-blocking).
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import timedelta
from typing import Any, Callable

from app.repositories.asset_access_repository import AssetAccessRepository
from app.repositories.asset_repository import AssetRepository
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.conversation_repository import (
    ConversationRepository,
    serialize_chat_job_safe,
    serialize_conversation,
    serialize_message,
)
from app.repositories.custom_field_repository import CustomFieldRepository
from app.repositories.monitoring_repository import MonitoringRepository
from app.repositories.user_repository import UserRepository
from app.repositories.workbook_repository import WorkbookRepository
from app.security.auth_user import ADMIN_ROLES, AuthUser
from app.services.authorization_mysql_service import (
    PERM_USE_AGENT,
    user_has_all_assets,
    user_has_permission,
)
from app.services.chat_processing_core import (
    DEFAULT_GEMINI_CHAT_MODEL,
    JOB_AI_NOT_CONFIGURED,
    JOB_COMPLETED,
    JOB_FAILED,
    JOB_QUEUED,
    JOB_RETRY_PENDING,
    build_asset_provenance_summary,
    build_conversation_turns,
    build_message_idempotency_key,
    build_system_instruction,
    compute_chat_retry_backoff_seconds,
    resolve_gemini_model,
    sanitize_chat_error,
)
from app.services.gemini_chat_service import GeminiChatError, call_gemini_interaction, is_gemini_configured
from app.utils.time_utils import ensure_utc, utc_now

logger = logging.getLogger(__name__)

DEFAULT_CHAT_LEASE_KEY = "ai_chat_processing"
ALLOWED_CHAT_CHANNELS: frozenset[str] = frozenset({"WEB_DASHBOARD"})
ALLOWED_CHAT_FIELDS: frozenset[str] = frozenset(
    {"message", "subject", "asset_code", "channel", "conversation_uid", "client_request_id"}
)

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_ASSET_CODE_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_CLIENT_REQ_ID_RE = re.compile(r"^[A-Za-z0-9._:\-]{1,120}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

AWAITING_AI_ACK = (
    "Message received, authorised, and stored securely. "
    "AI processing is not configured yet, so no automated answer was generated."
)
QUEUED_AI_ACK = (
    "Message received, authorised, and queued for AI processing. "
    "Renewal claims are routed for independent verification and never overwrite Current records directly."
)


class ChatMySQLError(ValueError):
    def __init__(self, message: str, status_code: int = 400, outcome: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.outcome = outcome


def _validate_message(raw: Any, max_len: int = 2000) -> str:
    if not isinstance(raw, str):
        raise ChatMySQLError("Message content must be a text string.", 400)
    if "\x00" in raw:
        raise ChatMySQLError("Message content contains invalid null characters.", 400)
    cleaned = _CONTROL_CHARS_RE.sub("", raw).strip()
    if not cleaned:
        raise ChatMySQLError("Message content cannot be empty.", 400)
    if len(cleaned) > max_len:
        raise ChatMySQLError(f"Message exceeds maximum length of {max_len} characters.", 400)
    return cleaned


def _validate_subject(raw: Any, fallback: str, max_len: int = 160) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        snippet = " ".join(fallback.split())
        return snippet[:72] + ("…" if len(snippet) > 72 else "")
    if not isinstance(raw, str):
        raise ChatMySQLError("Conversation subject must be a text string.", 400)
    cleaned = _CONTROL_CHARS_RE.sub("", raw).strip()
    if len(cleaned) > max_len:
        raise ChatMySQLError(f"Subject exceeds maximum length of {max_len} characters.", 400)
    return cleaned


def _validate_uid(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ChatMySQLError("Invalid conversation identifier.", 400)
    cleaned = raw.strip().lower()
    if not _UUID_RE.fullmatch(cleaned):
        raise ChatMySQLError("Invalid conversation identifier format.", 400)
    return cleaned


def _validate_asset_code(raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ChatMySQLError("Asset code must be a string.", 400)
    cleaned = raw.strip()
    if not cleaned:
        return None
    if not _ASSET_CODE_RE.fullmatch(cleaned):
        raise ChatMySQLError("Invalid asset code format.", 400)
    return cleaned


def _validate_client_request_id(raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ChatMySQLError("client_request_id must be a string.", 400)
    cleaned = raw.strip()
    if not cleaned:
        return None
    if not _CLIENT_REQ_ID_RE.fullmatch(cleaned):
        raise ChatMySQLError("Invalid client_request_id format.", 400)
    return cleaned


def _can_user_access_conversation(pool: Any, user: Any, conv: dict[str, Any]) -> bool:
    if user is None or not getattr(user, "is_active", False):
        return False
    if getattr(user, "role", None) in ADMIN_ROLES:
        return True
    if conv.get("owner_user_id") != int(user.id):
        return False
    asset_code = conv.get("asset_code")
    if asset_code and not user_has_all_assets(user):
        return AssetAccessRepository(pool=pool).user_has_asset_access(int(user.id), str(asset_code), now=utc_now())
    return True


def _cap_expiry(base_exp, *candidates):
    result = ensure_utc(base_exp) or (utc_now() + timedelta(days=10))
    for cand in candidates:
        c_utc = ensure_utc(cand)
        if c_utc is not None and c_utc < result:
            result = c_utc
    return result


def intake_user_message_mysql(
    *,
    pool: Any,
    user: Any,
    payload: Any,
    conversation_uid: str | None = None,
    gemini_api_key: str = "",
    gemini_model: str = DEFAULT_GEMINI_CHAT_MODEL,
    max_message_len: int = 2000,
    max_attempts: int = 3,
    retention_days: int = 10,
) -> dict[str, Any]:
    """Validate, persist message + durable job in MySQL, never call Gemini inline."""
    if not isinstance(payload, dict):
        raise ChatMySQLError("Request body must be a JSON object.", 400)
    extra = sorted(k for k in payload.keys() if k not in ALLOWED_CHAT_FIELDS)
    if extra:
        raise ChatMySQLError(f"Unexpected or protected field(s) rejected: {', '.join(extra[:5])}.", 400)
    if not user_has_permission(user, PERM_USE_AGENT):
        raise ChatMySQLError("Your role does not permit sending agent messages.", 403, "INSUFFICIENT_ROLE")

    channel = str(payload.get("channel") or "WEB_DASHBOARD").strip().upper()
    if channel not in ALLOWED_CHAT_CHANNELS:
        raise ChatMySQLError(f"Unsupported communication channel '{channel}'.", 400)

    asset_code = _validate_asset_code(payload.get("asset_code"))
    body_text = _validate_message(payload.get("message"), max_len=max_message_len)
    client_req_id = _validate_client_request_id(payload.get("client_request_id"))
    conv_uid_raw = conversation_uid or payload.get("conversation_uid")
    target_uid = _validate_uid(conv_uid_raw) if conv_uid_raw is not None else None

    now = utc_now()
    if asset_code and not user_has_all_assets(user):
        if not AssetAccessRepository(pool=pool).user_has_asset_access(int(user.id), asset_code, now=now):
            AuditLogRepository(pool=pool).record_event(
                actor_identity=str(user.email),
                actor_id=int(user.id),
                action="CONVERSATION_ASSET_DENIED",
                target_type="asset",
                target_id=asset_code,
                status="DENIED",
                summary="User attempted chat message referencing unauthorized asset.",
            )
            raise ChatMySQLError("Access denied for this asset.", 403, "ASSET_ACCESS_DENIED")

    conv_repo = ConversationRepository(pool=pool)
    wb_repo = WorkbookRepository(pool=pool)
    active_wb = wb_repo.get_active_workbook(now=now)
    asset_row = (
        AssetRepository(pool=pool).find_by_code(str(active_wb["id"]), asset_code, now=now)
        if active_wb is not None and asset_code
        else None
    )

    ai_cfg = is_gemini_configured(gemini_api_key)
    model_name = resolve_gemini_model(gemini_model)
    initial_status = JOB_QUEUED if ai_cfg else JOB_AI_NOT_CONFIGURED
    base_exp = _cap_expiry(now + timedelta(days=min(max(int(retention_days), 1), 10)), getattr(user, "expires_at", None))
    created_new = False

    if target_uid is not None:
        conv = conv_repo.get_conversation_by_uid(target_uid, now=now)
        if conv is None:
            raise ChatMySQLError("Conversation not found or has expired under the 10-day retention policy.", 404)
        if not _can_user_access_conversation(pool, user, conv):
            AuditLogRepository(pool=pool).record_event(
                actor_identity=str(user.email),
                actor_id=int(user.id),
                action="CONVERSATION_ACCESS_DENIED",
                target_type="conversation",
                target_id=target_uid,
                status="DENIED",
                summary="Cross-user conversation post blocked.",
            )
            raise ChatMySQLError("You do not have permission to post to this conversation.", 403, "ASSET_ACCESS_DENIED")
        if asset_code and conv.get("asset_code") and asset_code != conv.get("asset_code"):
            raise ChatMySQLError("Asset code does not match the selected conversation.", 400)

        effective_asset_code = conv.get("asset_code") or asset_code
        effective_asset_id = conv.get("asset_id") or (asset_row["id"] if asset_row else None)
        msg_exp = _cap_expiry(base_exp, conv.get("expires_at"))

        if client_req_id:
            idem_key = build_message_idempotency_key(
                owner_scope=f"u:{user.id}",
                conversation_uid=conv["conversation_uid"],
                client_request_id=client_req_id,
                message_text=body_text,
            )
            dup_job = conv_repo.find_job_by_idempotency(
                idempotency_key=idem_key,
                owner_user_id=int(user.id),
                conversation_id=int(conv["id"]),
            )
            if dup_job is not None:
                dup_msg = conv_repo.get_message_by_id(int(dup_job["message_id"]), now=now)
                return {
                    "conversation": serialize_conversation(
                        conv, message_count=conv_repo.count_messages(int(conv["id"]), now=now)
                    ),
                    "message": serialize_message(dup_msg) if dup_msg else None,
                    "job": serialize_chat_job_safe(dup_job),
                    "processing_status": dup_job["status"],
                    "ai_configured": ai_cfg,
                    "chat_model": model_name,
                    "deduplicated": True,
                    "acknowledgement": QUEUED_AI_ACK if ai_cfg else AWAITING_AI_ACK,
                }
    else:
        subject = _validate_subject(payload.get("subject"), body_text)
        effective_asset_code = asset_code
        effective_asset_id = asset_row["id"] if asset_row else None
        conv = conv_repo.create_conversation(
            owner_user_id=int(user.id),
            contact_id=None,
            sender_identity=str(user.email),
            channel=channel,
            subject=subject,
            status=initial_status,
            asset_id=effective_asset_id,
            asset_code=effective_asset_code,
            created_at=now,
            expires_at=base_exp,
        )
        created_new = True
        msg_exp = base_exp

    msg = conv_repo.create_message(
        conversation_id=int(conv["id"]),
        user_id=int(user.id),
        contact_id=None,
        sender_identity=str(user.email),
        recipient_identity="agent",
        channel=channel,
        asset_id=effective_asset_id,
        asset_code=effective_asset_code,
        direction="INBOUND",
        content=body_text,
        processing_status=initial_status,
        created_at=now,
        expires_at=msg_exp,
    )
    idem_key = build_message_idempotency_key(
        owner_scope=f"u:{user.id}",
        conversation_uid=conv["conversation_uid"],
        client_request_id=client_req_id or msg["message_uid"],
        message_text=body_text,
    )
    correlation_id = str(uuid.uuid4())
    job, job_created = conv_repo.enqueue_job(
        conversation_id=int(conv["id"]),
        message_id=int(msg["id"]),
        owner_user_id=int(user.id),
        contact_id=None,
        idempotency_key=idem_key,
        status=initial_status,
        model_name=model_name,
        max_attempts=max_attempts,
        correlation_id=correlation_id,
        created_at=now,
        expires_at=msg_exp,
    )
    conv_repo.update_message_status(int(msg["id"]), str(job["status"]))
    conv_repo.update_conversation_status(int(conv["id"]), str(job["status"]), updated_at=now)
    msg["processing_status"] = job["status"]
    conv["status"] = job["status"]

    AuditLogRepository(pool=pool).record_event(
        actor_identity=str(user.email),
        actor_id=int(user.id),
        action="CONVERSATION_CREATED" if created_new else "MESSAGE_RECEIVED",
        target_type="conversation",
        target_id=conv["conversation_uid"],
        status="SUCCESS",
        summary=f"ch={channel} len={len(body_text)} status={job['status']} job={job['job_uid']} corr={correlation_id}",
    )
    return {
        "conversation": serialize_conversation(
            conv, message_count=conv_repo.count_messages(int(conv["id"]), now=now)
        ),
        "message": serialize_message(msg),
        "job": serialize_chat_job_safe(job),
        "processing_status": job["status"],
        "ai_configured": ai_cfg,
        "chat_model": model_name,
        "deduplicated": not job_created,
        "acknowledgement": QUEUED_AI_ACK if ai_cfg else AWAITING_AI_ACK,
    }


def list_conversations_mysql(
    *,
    pool: Any,
    user: Any,
    q: str | None = None,
    asset_code: str | None = None,
) -> list[dict[str, Any]]:
    now = utc_now()
    clean_asset = _validate_asset_code(asset_code) if asset_code else None
    is_admin = getattr(user, "role", None) in ADMIN_ROLES
    permitted: set[str] | None = None
    if not is_admin:
        permitted = AssetAccessRepository(pool=pool).get_permitted_asset_codes_for_user(int(user.id), now=now)
    if clean_asset and not is_admin and (permitted is None or clean_asset not in permitted):
        raise ChatMySQLError("Access denied for this asset.", 403, "ASSET_ACCESS_DENIED")

    conv_repo = ConversationRepository(pool=pool)
    rows = conv_repo.list_conversations_for_owner(
        owner_user_id=int(user.id),
        permitted_asset_codes=permitted,
        is_admin=is_admin,
        q=q,
        asset_code=clean_asset,
        now=now,
    )
    items: list[dict[str, Any]] = []
    for conv in rows:
        msgs = conv_repo.list_messages_for_conversation(int(conv["id"]), now=now)
        preview = msgs[-1].get("message_content", "")[:120] if msgs else ""
        items.append(serialize_conversation(conv, message_count=len(msgs), last_preview=preview))
    return items


def get_conversation_detail_mysql(
    *,
    pool: Any,
    user: Any,
    conversation_uid: str,
    gemini_api_key: str = "",
    gemini_model: str = DEFAULT_GEMINI_CHAT_MODEL,
) -> dict[str, Any]:
    uid = _validate_uid(conversation_uid)
    now = utc_now()
    conv_repo = ConversationRepository(pool=pool)
    conv = conv_repo.get_conversation_by_uid(uid, now=now)
    if conv is None:
        raise ChatMySQLError("Conversation not found or has expired under the 10-day retention policy.", 404)
    if not _can_user_access_conversation(pool, user, conv):
        AuditLogRepository(pool=pool).record_event(
            actor_identity=str(user.email),
            actor_id=int(user.id),
            action="CONVERSATION_ACCESS_DENIED",
            target_type="conversation",
            target_id=uid,
            status="DENIED",
            summary="Unauthorized conversation read blocked.",
        )
        raise ChatMySQLError("Access denied for this conversation.", 403, "ASSET_ACCESS_DENIED")

    msgs = conv_repo.list_messages_for_conversation(int(conv["id"]), now=now)
    jobs = conv_repo.list_jobs_for_conversation(int(conv["id"]), now=now)
    job_by_msg = {int(j["message_id"]): serialize_chat_job_safe(j) for j in jobs}
    serialized_msgs = [serialize_message(m, job=job_by_msg.get(int(m["id"]))) for m in msgs]
    return {
        "conversation": serialize_conversation(conv, message_count=len(msgs)),
        "messages": serialized_msgs,
        "ai_configured": is_gemini_configured(gemini_api_key),
        "chat_model": resolve_gemini_model(gemini_model),
    }


def delete_conversation_mysql(*, pool: Any, user: Any, conversation_uid: str) -> dict[str, Any]:
    uid = _validate_uid(conversation_uid)
    now = utc_now()
    conv_repo = ConversationRepository(pool=pool)
    conv = conv_repo.get_conversation_by_uid(uid, now=now)
    if conv is None:
        raise ChatMySQLError("Conversation not found or has already expired.", 404)
    if not _can_user_access_conversation(pool, user, conv):
        raise ChatMySQLError("You do not have permission to delete this conversation.", 403)
    conv_repo.delete_conversation(int(conv["id"]))
    AuditLogRepository(pool=pool).record_event(
        actor_identity=str(user.email),
        actor_id=int(user.id),
        action="CONVERSATION_DELETED",
        target_type="conversation",
        target_id=uid,
        status="SUCCESS",
        summary="Conversation permanently deleted from MySQL.",
    )
    return {"deleted": True, "conversation_uid": uid, "attachments_removed": 0}


def _load_authorized_assets_mysql(pool: Any, conv: dict[str, Any], now) -> list[dict[str, Any]]:
    wb = WorkbookRepository(pool=pool).get_active_workbook(now=now)
    if wb is None:
        return []
    owner_user_id = conv.get("owner_user_id")
    if not owner_user_id:
        return []
    user_row = UserRepository(pool=pool).find_by_id(int(owner_user_id))
    auth_user = AuthUser.from_row(user_row)
    if auth_user is None or not auth_user.is_active:
        return []

    wb_id = str(wb["id"])
    all_assets = AssetRepository(pool=pool).list_by_workbook(wb_id, now=now)
    is_admin = user_has_all_assets(auth_user)
    permitted_codes = None if is_admin else AssetAccessRepository(pool=pool).get_permitted_asset_codes_for_user(auth_user.id, now=now)

    allowed: list[dict[str, Any]] = []
    conv_asset = conv.get("asset_code")
    for asset in all_assets:
        code = str(asset.get("asset_id") or "")
        if conv_asset and code != conv_asset:
            continue
        if not is_admin and (permitted_codes is None or code not in permitted_codes):
            continue
        allowed.append(asset)

    out: list[dict[str, Any]] = []
    cf_repo = CustomFieldRepository(pool=pool)
    asset_ids = [int(a["id"]) for a in allowed if a.get("id") is not None]
    cf_map = cf_repo.get_values_map_for_assets(asset_ids, approved_only=True, now=now) if asset_ids else {}
    for a in allowed:
        enriched = dict(a)
        enriched["custom_fields"] = cf_map.get(int(a["id"]), {})
        out.append(build_asset_provenance_summary(enriched))
    return out


def process_chat_jobs_cycle_mysql(
    *,
    pool: Any,
    worker_id: str = "chat-worker",
    gemini_api_key: str = "",
    gemini_model: str = DEFAULT_GEMINI_CHAT_MODEL,
    timeout_seconds: float = 30.0,
    batch_size: int = 8,
    base_backoff_seconds: int = 15,
    max_backoff_seconds: int = 300,
    lease_seconds: int = 120,
    stale_seconds: int = 180,
    llm_callable: Callable[..., dict[str, Any]] | None = None,
    event_publisher: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Process eligible AI chat jobs with short DB transactions and strict user isolation."""
    summary = {"recovered": 0, "claimed": 0, "completed": 0, "retried": 0, "failed": 0, "unconfigured": 0}
    conv_repo = ConversationRepository(pool=pool)
    now = utc_now()
    summary["recovered"] = conv_repo.recover_expired_leases(now=now, stale_seconds=stale_seconds)

    has_key = is_gemini_configured(gemini_api_key) or llm_callable is not None
    if not has_key:
        summary["unconfigured"] = conv_repo.mark_queued_unconfigured(now=now)
        return summary

    model_name = resolve_gemini_model(gemini_model)
    safe_batch = max(1, min(int(batch_size), 32))

    for _ in range(safe_batch):
        job = conv_repo.claim_next_job(worker_id=worker_id, lease_seconds=lease_seconds, now=utc_now())
        if job is None:
            break
        summary["claimed"] += 1
        job_id = int(job["id"])
        claim_token = str(job["claim_token"])
        conv_id = int(job["conversation_id"])
        msg_id = int(job["message_id"])

        snap_now = utc_now()
        conv = conv_repo.get_conversation_by_id(conv_id, now=snap_now)
        msg = conv_repo.get_message_by_id(msg_id, now=snap_now)
        if conv is None or msg is None:
            conv_repo.mark_job_retry_or_failed(
                job_id=job_id,
                claim_token=claim_token,
                message_id=msg_id,
                status=JOB_FAILED,
                error_code="PARENT_MISSING",
                error_summary="Conversation or message expired before processing.",
                retryable=False,
                now=snap_now,
            )
            summary["failed"] += 1
            continue

        allowed_assets = _load_authorized_assets_mysql(pool, conv, snap_now)
        cf_defs = CustomFieldRepository(pool=pool).list_definitions(approved_only=True, now=snap_now)
        conv_msgs = conv_repo.list_messages_for_conversation(conv_id, up_to_message_id=msg_id, now=snap_now)
        turns = build_conversation_turns(conv_msgs, max_turns=16)
        sys_inst = build_system_instruction(
            allowed_assets=allowed_assets,
            custom_field_defs=cf_defs,
            pending_cases=[],
            renewal_claim_note=None,
        )

        # Call Gemini completely OUTSIDE any open DB transaction
        try:
            caller = llm_callable or (
                lambda **kw: call_gemini_interaction(
                    api_key=gemini_api_key,
                    timeout_seconds=timeout_seconds,
                    **kw,
                )
            )
            result = caller(system_instruction=sys_inst, turns=turns, model=model_name)
            reply_text = str((result or {}).get("text") or "").strip()
            used_model = str((result or {}).get("model") or model_name)
            if not reply_text:
                raise GeminiChatError("Gemini API returned an empty response.", error_code="EMPTY_MODEL_RESPONSE", retryable=True)
        except GeminiChatError as exc:
            attempt = int(job.get("attempt_count") or 1)
            max_att = int(job.get("max_attempts") or 3)
            if exc.error_code == "AI_NOT_CONFIGURED":
                status = JOB_AI_NOT_CONFIGURED
                next_retry = None
                summary["unconfigured"] += 1
            elif exc.retryable and attempt < max_att:
                status = JOB_RETRY_PENDING
                delay = compute_chat_retry_backoff_seconds(attempt, base_backoff_seconds, max_backoff_seconds)
                next_retry = utc_now() + timedelta(seconds=delay)
                summary["retried"] += 1
            else:
                status = JOB_FAILED
                next_retry = None
                summary["failed"] += 1
            conv_repo.mark_job_retry_or_failed(
                job_id=job_id,
                claim_token=claim_token,
                message_id=msg_id,
                status=status,
                error_code=exc.error_code,
                error_summary=sanitize_chat_error(str(exc), 450),
                retryable=exc.retryable,
                next_retry_at=next_retry,
            )
            continue
        except Exception as exc:
            attempt = int(job.get("attempt_count") or 1)
            max_att = int(job.get("max_attempts") or 3)
            can_retry = attempt < max_att
            status = JOB_RETRY_PENDING if can_retry else JOB_FAILED
            next_retry = (
                utc_now() + timedelta(seconds=compute_chat_retry_backoff_seconds(attempt, base_backoff_seconds, max_backoff_seconds))
                if can_retry
                else None
            )
            conv_repo.mark_job_retry_or_failed(
                job_id=job_id,
                claim_token=claim_token,
                message_id=msg_id,
                status=status,
                error_code="UNEXPECTED_ERROR",
                error_summary=sanitize_chat_error(str(exc), 450),
                retryable=can_retry,
                next_retry_at=next_retry,
            )
            if can_retry:
                summary["retried"] += 1
            else:
                summary["failed"] += 1
            continue

        done_at = utc_now()
        exp = _cap_expiry(conv.get("expires_at"), msg.get("expires_at"))
        committed = conv_repo.complete_job_with_reply(
            job_id=job_id,
            claim_token=claim_token,
            conversation_id=conv_id,
            message_id=msg_id,
            contact_id=conv.get("contact_id"),
            recipient_identity=str(conv.get("sender_identity") or "user"),
            channel=str(conv.get("channel") or "WEB_DASHBOARD"),
            asset_id=conv.get("asset_id"),
            asset_code=conv.get("asset_code"),
            reply_text=reply_text,
            model_name=used_model,
            renewal_case_code=job.get("renewal_case_code"),
            expires_at=exp,
            now=done_at,
        )
        if committed is not None:
            AuditLogRepository(pool=pool).record_event(
                actor_identity="ai_chat_worker",
                actor_id=None,
                action="CHAT_JOB_COMPLETED",
                target_type="conversation",
                target_id=str(conv.get("conversation_uid")),
                status="SUCCESS",
                summary=f"job={job['job_uid']} model={used_model} attempt={job.get('attempt_count')}",
            )
            summary["completed"] += 1
            if event_publisher is not None and conv.get("owner_user_id") is not None:
                try:
                    event_publisher(
                        user_id=int(conv["owner_user_id"]),
                        event_type="AI_RESPONSE_READY",
                        conversation_uid=str(conv["conversation_uid"]),
                        job_uid=str(job["job_uid"]),
                    )
                except Exception:
                    logger.debug("Optional realtime chat event publish failed.", exc_info=True)
    return summary


def get_chat_monitor_snapshot_mysql(
    *,
    pool: Any,
    gemini_api_key: str = "",
    gemini_model: str = DEFAULT_GEMINI_CHAT_MODEL,
) -> dict[str, Any]:
    now = utc_now()
    snap = ConversationRepository(pool=pool).summarize_queue(now=now)
    lease = MonitoringRepository(pool=pool).get_lease(DEFAULT_CHAT_LEASE_KEY)
    worker_state = (lease or {}).get("worker_state") or "STOPPED"
    lease_exp = ensure_utc((lease or {}).get("lease_expires_at"))
    lease_live = bool(worker_state == "RUNNING" and lease_exp is not None and lease_exp > now)
    snap["ai_configured"] = is_gemini_configured(gemini_api_key)
    snap["model"] = resolve_gemini_model(gemini_model)
    snap["worker"] = {
        "state": worker_state if lease_live else ("STALE" if worker_state == "RUNNING" else worker_state),
        "worker_id": (lease or {}).get("worker_id"),
        "lease_live": lease_live,
    }
    return snap


def retry_chat_job_mysql(
    *,
    pool: Any,
    job_uid: str,
    actor_email: str,
    actor_id: int | None = None,
    gemini_api_key: str = "",
) -> dict[str, Any]:
    target_status = JOB_QUEUED if is_gemini_configured(gemini_api_key) else JOB_AI_NOT_CONFIGURED
    updated = ConversationRepository(pool=pool).manual_retry_job(
        job_uid=job_uid,
        target_status=target_status,
        now=utc_now(),
    )
    if updated is None:
        raise ValueError("Chat processing job not found or expired.")
    AuditLogRepository(pool=pool).record_event(
        actor_identity=actor_email,
        actor_id=actor_id,
        action="CHAT_JOB_MANUAL_RETRY",
        target_type="chat_job",
        target_id=str(updated["job_uid"]),
        status="SUCCESS",
        summary=f"status={target_status}",
    )
    return serialize_chat_job_safe(updated)
