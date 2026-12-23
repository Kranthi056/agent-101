"""Message intake, validation, conversation management, and 10-day retention service (Prompt 6).

Security & architecture guarantees:
- Reuses Prompt 5 canonical authorization (`authorize_agent_message` & `authorize_user_message`).
- Never trusts sender identity supplied inside a request body.
- Strict payload allowlist blocks mass-assignment of protected fields.
- All message text is treated as untrusted plain input (never executed as code/SQL/HTML).
- Conversation ownership and asset-level scope enforced on every read, write, and delete.
- All records expire strictly within 10 days (Option B) and cap inside parent contact/user expiry.
- Audit events record non-secret metadata only (NEVER raw message contents).
- Honest processing boundary: AI processing is NOT configured; messages are marked AWAITING_PROCESSING.
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Any

from flask import current_app
from sqlalchemy import desc, or_

from app.extensions import db
from app.models.asset import Asset
from app.models.chat_job import MessageProcessingJob
from app.models.contact import AuthorisedContact
from app.models.conversation import (
    CONVERSATION_STATUS_AWAITING,
    Conversation,
    ConversationLog,
    MessageAttachment,
)
from app.models.user import ADMIN_ROLES
from app.services.authorization_service import (
    AUTH_ASSET_ACCESS_DENIED,
    AUTH_DISABLED_CONTACT,
    AUTH_EXPIRED_CONTACT,
    AUTH_EXPIRED_USER,
    AUTH_INSUFFICIENT_ROLE,
    AUTH_UNKNOWN_SENDER,
    PERM_USE_AGENT,
    authorize_agent_message,
    authorize_user_message,
    contact_has_asset_access,
    get_permitted_asset_codes_for_user,
    user_can_access_asset,
    user_has_all_assets,
)
from app.services.chat_job_service import enqueue_chat_job
from app.services.chat_processing_core import (
    DEFAULT_GEMINI_CHAT_MODEL,
    build_message_idempotency_key,
    resolve_gemini_model,
)
from app.services.gemini_chat_service import is_gemini_configured
from app.services.retention_service import (
    is_record_accessible,
    prevent_expired_record_access,
    record_audit_event,
    stamp_retention_fields,
)
from app.services.workbook_service import get_active_workbook
from app.utils.security import UnsafeFileError, resolve_confined_path
from app.utils.time_utils import ensure_utc, utc_now

ALLOWED_USER_CHANNELS: frozenset[str] = frozenset({"WEB_DASHBOARD"})
ALLOWED_CONTACT_CHANNELS: frozenset[str] = frozenset({"EMAIL", "SMS", "WHATSAPP"})
ALLOWED_PAYLOAD_FIELDS: frozenset[str] = frozenset(
    {"message", "subject", "asset_code", "channel", "conversation_uid", "client_request_id"}
)

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)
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


def _ai_status_flags() -> tuple[bool, str]:
    api_key = current_app.config.get("GEMINI_API_KEY", "")
    model = resolve_gemini_model(current_app.config.get("GEMINI_CHAT_MODEL", DEFAULT_GEMINI_CHAT_MODEL))
    return is_gemini_configured(api_key), model


def _validate_client_request_id(raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise MessageError("client_request_id must be a string.", 400)
    cleaned = raw.strip()
    if not cleaned:
        return None
    if not _CLIENT_REQ_ID_RE.fullmatch(cleaned):
        raise MessageError("Invalid client_request_id format.", 400)
    return cleaned


class MessageError(ValueError):
    def __init__(self, message: str, status_code: int = 400, outcome: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.outcome = outcome


def _outcome_to_http_status(outcome: str) -> int:
    if outcome in (AUTH_UNKNOWN_SENDER,):
        return 401
    if outcome in (
        AUTH_INSUFFICIENT_ROLE,
        AUTH_ASSET_ACCESS_DENIED,
        AUTH_DISABLED_CONTACT,
        AUTH_EXPIRED_CONTACT,
        AUTH_EXPIRED_USER,
    ):
        return 403
    return 403


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def validate_request_size(content_length: int | None) -> None:
    max_bytes = int(current_app.config.get("MESSAGE_REQUEST_MAX_BYTES", 32768))
    if content_length is not None and content_length > max_bytes:
        raise MessageError(
            f"Request payload exceeds the maximum allowed size ({max_bytes} bytes).", 413
        )


def _reject_unexpected_fields(payload: dict[str, Any]) -> None:
    extra = sorted(k for k in payload.keys() if k not in ALLOWED_PAYLOAD_FIELDS)
    if extra:
        raise MessageError(
            f"Unexpected or protected field(s) rejected: {', '.join(extra[:5])}.", 400
        )


def validate_message_text(raw: Any) -> str:
    if not isinstance(raw, str):
        raise MessageError("Message content must be a text string.", 400)
    if "\x00" in raw:
        raise MessageError("Message content contains invalid null characters.", 400)
    cleaned = _CONTROL_CHARS_RE.sub("", raw).strip()
    if not cleaned:
        raise MessageError("Message content cannot be empty.", 400)
    max_len = int(current_app.config.get("MESSAGE_MAX_LENGTH", 2000))
    if len(cleaned) > max_len:
        raise MessageError(f"Message exceeds the maximum length of {max_len} characters.", 400)
    return cleaned


def validate_subject(raw: Any, fallback_message: str) -> str:
    max_len = int(current_app.config.get("MESSAGE_SUBJECT_MAX_LENGTH", 160))
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        snippet = " ".join(fallback_message.split())
        return snippet[:72] + ("…" if len(snippet) > 72 else "")
    if not isinstance(raw, str):
        raise MessageError("Conversation subject must be a text string.", 400)
    cleaned = _CONTROL_CHARS_RE.sub("", raw).strip()
    if len(cleaned) > max_len:
        raise MessageError(f"Subject exceeds the maximum length of {max_len} characters.", 400)
    return cleaned


def validate_conversation_uid(raw: Any) -> str:
    if not isinstance(raw, str):
        raise MessageError("Invalid conversation identifier.", 400)
    cleaned = raw.strip().lower()
    if not _UUID_RE.fullmatch(cleaned):
        raise MessageError("Invalid conversation identifier format.", 400)
    return cleaned


def validate_asset_code(raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise MessageError("Asset code must be a string.", 400)
    cleaned = raw.strip()
    if not cleaned:
        return None
    if not _ASSET_CODE_RE.fullmatch(cleaned):
        raise MessageError("Invalid asset code format.", 400)
    return cleaned


def validate_channel(raw: Any, allowed: frozenset[str], default: str) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    if not isinstance(raw, str):
        raise MessageError("Channel must be a string.", 400)
    chan = raw.strip().upper()
    if chan not in allowed:
        raise MessageError(f"Unsupported communication channel '{chan}'.", 400)
    return chan


def _resolve_active_asset(asset_code: str | None) -> Asset | None:
    if not asset_code:
        return None
    active_wb = get_active_workbook()
    if active_wb is None:
        return None
    return prevent_expired_record_access(
        Asset.query.filter_by(workbook_id=active_wb.id, asset_id=asset_code), Asset
    ).first()


def _cap_retention(ret_meta: dict, parent_expires_at) -> dict:
    capped = dict(ret_meta)
    parent_utc = ensure_utc(parent_expires_at)
    if parent_utc is not None:
        capped["expires_at"] = min(capped["expires_at"], parent_utc)
    return capped


def _remove_attachment_files(attachments: list[MessageAttachment]) -> int:
    if not attachments:
        return 0
    base_dir = Path(current_app.config["ATTACHMENTS_DIR"])
    removed = 0
    for att in attachments:
        if not att.stored_filename:
            continue
        try:
            target = resolve_confined_path(base_dir, att.stored_filename)
        except UnsafeFileError:
            continue
        if target.exists() and target.is_file():
            target.unlink()
            removed += 1
    return removed


def _can_user_access_conversation(user, conv: Conversation) -> bool:
    if user is None or not is_record_accessible(conv):
        return False
    if user.role in ADMIN_ROLES:
        return True
    if conv.owner_user_id != user.id:
        return False
    if conv.asset_code and not user_can_access_asset(user, conv.asset_code):
        return False
    return True


def intake_user_message(
    user,
    payload: Any,
    conversation_uid: str | None = None,
) -> dict[str, Any]:
    """Full 11-step intake workflow for an authenticated dashboard User.

    Sender identity is ALWAYS derived from the authenticated `user` session — never from payload.
    """
    if not isinstance(payload, dict):
        raise MessageError("Request body must be a JSON object.", 400)
    _reject_unexpected_fields(payload)

    channel = validate_channel(payload.get("channel"), ALLOWED_USER_CHANNELS, "WEB_DASHBOARD")
    asset_code = validate_asset_code(payload.get("asset_code"))
    body_text = validate_message_text(payload.get("message"))
    client_request_id = _validate_client_request_id(payload.get("client_request_id"))

    conv_uid_raw = conversation_uid or payload.get("conversation_uid")
    target_uid = validate_conversation_uid(conv_uid_raw) if conv_uid_raw is not None else None

    # Reuse canonical Prompt 5 RBAC + asset-scope check
    decision = authorize_user_message(
        user, channel=channel, operation=PERM_USE_AGENT, asset_code=asset_code, audit=True
    )
    if not decision.allowed:
        db.session.commit()
        raise MessageError(decision.reason, _outcome_to_http_status(decision.outcome), decision.outcome)

    now = utc_now()
    ret_meta = _cap_retention(stamp_retention_fields(now), getattr(user, "expires_at", None))
    created_new = False

    if target_uid is not None:
        conv = prevent_expired_record_access(
            Conversation.query.filter_by(conversation_uid=target_uid), Conversation
        ).first()
        if conv is None:
            raise MessageError("Conversation not found or has expired under the 10-day retention policy.", 404)
        if not _can_user_access_conversation(user, conv):
            record_audit_event(
                user.email,
                "CONVERSATION_ACCESS_DENIED",
                "conversation",
                conv.conversation_uid,
                "DENIED",
                "Object-level or asset-level authorization denied on message post",
                actor_id=user.id,
            )
            db.session.commit()
            raise MessageError("You do not have permission to post to this conversation.", 403, AUTH_ASSET_ACCESS_DENIED)
        if asset_code and conv.asset_code and asset_code != conv.asset_code:
            raise MessageError("Asset code does not match the selected conversation.", 400)
        effective_asset_code = conv.asset_code or asset_code
        effective_asset_id = conv.asset_id
        if effective_asset_code and effective_asset_id is None:
            resolved = _resolve_active_asset(effective_asset_code)
            effective_asset_id = resolved.id if resolved else None
        msg_ret_meta = _cap_retention(ret_meta, conv.expires_at)

        # Idempotent replay check when client_request_id is supplied
        if client_request_id:
            idem_key = build_message_idempotency_key(
                owner_scope=f"u:{user.id}",
                conversation_uid=conv.conversation_uid,
                client_request_id=client_request_id,
                message_text=body_text,
            )
            dup_job = MessageProcessingJob.query.filter_by(
                idempotency_key=idem_key, owner_user_id=user.id, conversation_id=conv.id
            ).first()
            if dup_job is not None:
                dup_msg = db.session.get(ConversationLog, dup_job.message_id)
                ai_cfg, chat_model = _ai_status_flags()
                return {
                    "conversation": conv.to_dict(
                        message_count=ConversationLog.query.filter_by(conversation_id=conv.id).count()
                    ),
                    "message": dup_msg.to_dict() if dup_msg else None,
                    "job": dup_job.to_safe_dict(),
                    "processing_status": dup_job.status,
                    "ai_configured": ai_cfg,
                    "chat_model": chat_model,
                    "deduplicated": True,
                    "acknowledgement": QUEUED_AI_ACK if ai_cfg else AWAITING_AI_ACK,
                }
    else:
        resolved_asset = _resolve_active_asset(asset_code)
        effective_asset_code = asset_code
        effective_asset_id = resolved_asset.id if resolved_asset else None
        subject = validate_subject(payload.get("subject"), body_text)
        conv = Conversation(
            conversation_uid=str(uuid.uuid4()),
            owner_user_id=user.id,
            contact_id=None,
            sender_identity=user.email,
            recipient_identity="agent",
            channel=channel,
            subject=subject,
            status=CONVERSATION_STATUS_AWAITING,
            asset_id=effective_asset_id,
            asset_code=effective_asset_code,
            updated_at=now,
            **ret_meta,
        )
        db.session.add(conv)
        db.session.flush()
        created_new = True
        msg_ret_meta = ret_meta

    msg = ConversationLog(
        message_uid=str(uuid.uuid4()),
        conversation_id=conv.id,
        user_id=user.id,
        contact_id=None,
        sender_identity=user.email,
        recipient_identity="agent",
        channel=channel,
        asset_id=effective_asset_id,
        asset_code=effective_asset_code,
        message_direction="INBOUND",
        message_content=body_text,
        message_timestamp=now,
        processing_status=CONVERSATION_STATUS_AWAITING,
        **msg_ret_meta,
    )
    db.session.add(msg)
    db.session.flush()

    job, job_created = enqueue_chat_job(
        conversation=conv, message=msg, client_request_id=client_request_id
    )
    msg.processing_status = job.status
    conv.status = job.status
    conv.updated_at = now

    # Non-secret audit metadata only (NEVER store message_content inside AuditLog)
    record_audit_event(
        user.email,
        "CONVERSATION_CREATED" if created_new else "MESSAGE_RECEIVED",
        "conversation",
        conv.conversation_uid,
        "SUCCESS",
        f"ch={channel} len={len(body_text)} status={job.status} job={job.job_uid}"
        + (f" asset={effective_asset_code}" if effective_asset_code else ""),
        actor_id=user.id,
    )
    db.session.commit()

    ai_cfg, chat_model = _ai_status_flags()
    return {
        "conversation": conv.to_dict(
            message_count=ConversationLog.query.filter_by(conversation_id=conv.id).count()
        ),
        "message": msg.to_dict(),
        "job": job.to_safe_dict(),
        "processing_status": job.status,
        "ai_configured": ai_cfg,
        "chat_model": chat_model,
        "deduplicated": not job_created,
        "acknowledgement": QUEUED_AI_ACK if ai_cfg else AWAITING_AI_ACK,
    }


def intake_contact_message(
    verified_sender_identity: str | None,
    channel: str | None,
    payload: Any,
    *,
    operation: str = PERM_USE_AGENT,
    channel_verified_by_adapter: bool = False,
) -> dict[str, Any]:
    """Reusable server-side message intake for future verified EMAIL/SMS/WHATSAPP adapters.

    NOT exposed as a public unauthenticated HTTP route. Adapters must authenticate transport
    webhooks/OAuth before calling with `channel_verified_by_adapter=True`.
    """
    if not channel_verified_by_adapter:
        raise MessageError(
            "External contact intake requires a verified transport adapter.", 403, AUTH_UNKNOWN_SENDER
        )
    if not isinstance(payload, dict):
        raise MessageError("Request body must be a JSON object.", 400)
    _reject_unexpected_fields(payload)

    norm_channel = validate_channel(channel, ALLOWED_CONTACT_CHANNELS, "")
    asset_code = validate_asset_code(payload.get("asset_code"))
    body_text = validate_message_text(payload.get("message"))
    client_request_id = _validate_client_request_id(payload.get("client_request_id"))
    conv_uid_raw = payload.get("conversation_uid")
    target_uid = validate_conversation_uid(conv_uid_raw) if conv_uid_raw is not None else None

    decision = authorize_agent_message(
        sender_identity=verified_sender_identity,
        channel=norm_channel,
        operation=operation,
        asset_code=asset_code,
        audit=True,
    )
    if not decision.allowed or decision.contact_id is None:
        db.session.commit()
        raise MessageError(decision.reason, _outcome_to_http_status(decision.outcome), decision.outcome)

    contact = db.session.get(AuthorisedContact, decision.contact_id)
    if not is_record_accessible(contact) or not contact.is_active:
        raise MessageError("Contact is disabled or expired.", 403, AUTH_DISABLED_CONTACT)

    now = utc_now()
    ret_meta = _cap_retention(stamp_retention_fields(now), contact.expires_at)
    created_new = False

    if target_uid is not None:
        conv = prevent_expired_record_access(
            Conversation.query.filter_by(conversation_uid=target_uid), Conversation
        ).first()
        if conv is None:
            raise MessageError("Conversation not found or expired.", 404)
        if conv.contact_id != contact.id:
            record_audit_event(
                (verified_sender_identity or "unknown")[:255],
                "CONVERSATION_ACCESS_DENIED",
                "conversation",
                conv.conversation_uid,
                "DENIED",
                "Cross-contact conversation continuation blocked",
            )
            db.session.commit()
            raise MessageError("Access denied for this conversation.", 403, AUTH_ASSET_ACCESS_DENIED)
        if conv.asset_code and not contact_has_asset_access(contact, conv.asset_code):
            raise MessageError("Asset access denied for this conversation.", 403, AUTH_ASSET_ACCESS_DENIED)
        effective_asset_code = conv.asset_code or asset_code
        effective_asset_id = conv.asset_id
        msg_ret_meta = _cap_retention(ret_meta, conv.expires_at)
    else:
        resolved_asset = _resolve_active_asset(asset_code)
        effective_asset_code = asset_code
        effective_asset_id = resolved_asset.id if resolved_asset else None
        subject = validate_subject(payload.get("subject"), body_text)
        conv = Conversation(
            conversation_uid=str(uuid.uuid4()),
            owner_user_id=None,
            contact_id=contact.id,
            sender_identity=(verified_sender_identity or "").strip()[:255],
            recipient_identity="agent",
            channel=norm_channel,
            subject=subject,
            status=CONVERSATION_STATUS_AWAITING,
            asset_id=effective_asset_id,
            asset_code=effective_asset_code,
            updated_at=now,
            **ret_meta,
        )
        db.session.add(conv)
        db.session.flush()
        created_new = True
        msg_ret_meta = ret_meta

    msg = ConversationLog(
        message_uid=str(uuid.uuid4()),
        conversation_id=conv.id,
        user_id=None,
        contact_id=contact.id,
        sender_identity=(verified_sender_identity or "").strip()[:255],
        recipient_identity="agent",
        channel=norm_channel,
        asset_id=effective_asset_id,
        asset_code=effective_asset_code,
        message_direction="INBOUND",
        message_content=body_text,
        message_timestamp=now,
        processing_status=CONVERSATION_STATUS_AWAITING,
        **msg_ret_meta,
    )
    db.session.add(msg)
    db.session.flush()
    job, job_created = enqueue_chat_job(
        conversation=conv, message=msg, client_request_id=client_request_id
    )
    msg.processing_status = job.status
    conv.status = job.status
    conv.updated_at = now
    record_audit_event(
        (verified_sender_identity or "unknown")[:255],
        "CONVERSATION_CREATED" if created_new else "MESSAGE_RECEIVED",
        "conversation",
        conv.conversation_uid,
        "SUCCESS",
        f"ch={norm_channel} len={len(body_text)} status={job.status} job={job.job_uid}"
        + (f" asset={effective_asset_code}" if effective_asset_code else ""),
    )
    db.session.commit()

    ai_cfg, chat_model = _ai_status_flags()
    return {
        "conversation": conv.to_dict(
            message_count=ConversationLog.query.filter_by(conversation_id=conv.id).count()
        ),
        "message": msg.to_dict(),
        "job": job.to_safe_dict(),
        "processing_status": job.status,
        "ai_configured": ai_cfg,
        "chat_model": chat_model,
        "deduplicated": not job_created,
        "acknowledgement": QUEUED_AI_ACK if ai_cfg else AWAITING_AI_ACK,
    }


def list_conversations_for_user(
    user,
    q: str | None = None,
    asset_code: str | None = None,
) -> list[dict[str, Any]]:
    query = prevent_expired_record_access(Conversation.query, Conversation)
    if not user_has_all_assets(user):
        permitted = get_permitted_asset_codes_for_user(user)
        if permitted:
            query = query.filter(
                Conversation.owner_user_id == user.id,
                or_(Conversation.asset_code.is_(None), Conversation.asset_code.in_(permitted)),
            )
        else:
            query = query.filter(
                Conversation.owner_user_id == user.id,
                Conversation.asset_code.is_(None),
            )

    if asset_code:
        clean_asset = validate_asset_code(asset_code)
        if clean_asset and not user_can_access_asset(user, clean_asset):
            raise MessageError("Access denied for this asset.", 403, AUTH_ASSET_ACCESS_DENIED)
        if clean_asset:
            query = query.filter(Conversation.asset_code == clean_asset)

    if q and q.strip():
        pattern = f"%{_escape_like(q.strip()[:120])}%"
        query = query.filter(
            or_(
                Conversation.subject.ilike(pattern, escape="\\"),
                Conversation.asset_code.ilike(pattern, escape="\\"),
                Conversation.conversation_uid.ilike(pattern, escape="\\"),
            )
        )

    rows = query.order_by(desc(Conversation.updated_at), desc(Conversation.id)).limit(100).all()
    items = []
    for conv in rows:
        active_msgs = (
            prevent_expired_record_access(
                ConversationLog.query.filter_by(conversation_id=conv.id), ConversationLog
            )
            .order_by(desc(ConversationLog.message_timestamp), desc(ConversationLog.id))
            .all()
        )
        preview = active_msgs[0].message_content[:120] if active_msgs else ""
        items.append(conv.to_dict(message_count=len(active_msgs), last_preview=preview))
    return items


def get_conversation_detail_for_user(user, conversation_uid: str) -> dict[str, Any]:
    uid = validate_conversation_uid(conversation_uid)
    conv = prevent_expired_record_access(
        Conversation.query.filter_by(conversation_uid=uid), Conversation
    ).first()
    if conv is None:
        raise MessageError("Conversation not found or has expired under the 10-day retention policy.", 404)
    if not _can_user_access_conversation(user, conv):
        record_audit_event(
            user.email,
            "CONVERSATION_ACCESS_DENIED",
            "conversation",
            conv.conversation_uid,
            "DENIED",
            "Unauthorized conversation read attempt blocked",
            actor_id=user.id,
        )
        db.session.commit()
        raise MessageError("Access denied for this conversation.", 403, AUTH_ASSET_ACCESS_DENIED)

    msgs = (
        prevent_expired_record_access(
            ConversationLog.query.filter_by(conversation_id=conv.id), ConversationLog
        )
        .order_by(ConversationLog.message_timestamp.asc(), ConversationLog.id.asc())
        .all()
    )
    jobs = prevent_expired_record_access(
        MessageProcessingJob.query.filter_by(conversation_id=conv.id), MessageProcessingJob
    ).all()
    job_by_msg = {j.message_id: j.to_safe_dict() for j in jobs}
    serialized_msgs = []
    for m in msgs:
        d = m.to_dict()
        d["job"] = job_by_msg.get(m.id)
        serialized_msgs.append(d)
    ai_cfg, chat_model = _ai_status_flags()
    return {
        "conversation": conv.to_dict(message_count=len(msgs)),
        "messages": serialized_msgs,
        "ai_configured": ai_cfg,
        "chat_model": chat_model,
    }


def get_authorized_context_messages(user, conversation_uid: str) -> list[dict[str, Any]]:
    """Future AI processing boundary (Prompt 7+): returns ONLY retained, non-expired, authorized messages."""
    detail = get_conversation_detail_for_user(user, conversation_uid)
    return detail["messages"]


def delete_conversation_for_user(user, conversation_uid: str) -> dict[str, Any]:
    uid = validate_conversation_uid(conversation_uid)
    conv = prevent_expired_record_access(
        Conversation.query.filter_by(conversation_uid=uid), Conversation
    ).first()
    if conv is None:
        raise MessageError("Conversation not found or has already expired.", 404)
    if not _can_user_access_conversation(user, conv):
        raise MessageError("You do not have permission to delete this conversation.", 403)

    attachments = MessageAttachment.query.filter_by(conversation_id=conv.id).all()
    files_removed = _remove_attachment_files(attachments)
    conv_uid_val = conv.conversation_uid
    db.session.delete(conv)
    record_audit_event(
        user.email,
        "CONVERSATION_DELETED",
        "conversation",
        conv_uid_val,
        "SUCCESS",
        f"Conversation deleted permanently (attachments_removed={files_removed})",
        actor_id=user.id,
    )
    db.session.commit()
    return {"deleted": True, "conversation_uid": conv_uid_val, "attachments_removed": files_removed}
