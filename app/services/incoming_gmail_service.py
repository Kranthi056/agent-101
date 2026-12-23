"""Incoming Gmail reply parsing, sender authorization, and case intake service (Prompt 12.3).

Strict rules:
- Never modifies ``Current`` assets directly from an incoming email.
- Always creates/updates a ``PendingUpdate`` + ``RenewalVerificationCase`` first.
- Never trusts email display names or unverified/expired/inactive contacts.
- Never downloads attachments or executes email-supplied URLs/commands.
- Deduplicates strictly on ``(connection_key, gmail_message_id)``.
- Never lets incoming polling failures block outgoing Gmail reminders or Web Push.
"""

from __future__ import annotations

import base64
import logging
import uuid
from datetime import date, datetime, timedelta
from typing import Any

from flask import current_app
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.asset import Asset
from app.models.contact import AuthorisedContact
from app.models.pending import PendingStatus, PendingUpdate
from app.models.renewal_agent import IncomingRenewalMessage, RenewalVerificationCase
from app.services.authorization_service import contact_has_asset_access
from app.services.email_notification_core import DEFAULT_GMAIL_CONNECTION_KEY, redact_secrets
from app.services.gmail_oauth_service import GmailOAuthError, fetch_incoming_gmail_messages
from app.services.renewal_agent_core import (
    AUTH_ASSET_ACCESS_DENIED,
    AUTH_AUTHORISED,
    CAT_AMBIGUOUS,
    CAT_CLAIM_CORRECTION,
    CAT_REJECTED,
    CAT_RENEWAL_COMPLETED,
    CAT_RENEWAL_NOT_COMPLETED,
    CONFIRM_CLARIFICATION_REQUEST,
    CONFIRM_NOT_COMPLETED_ACK,
    OUTCOME_CANCELLATION_CONFIRMED,
    OUTCOME_CLAIM_CORRECTED,
    OUTCOME_CLAIM_REJECTED,
    OUTCOME_DUPLICATE_CLAIM,
    OUTCOME_NOT_COMPLETED_CONFIRMED,
    SUB_CANCELLED,
    VS_AWAITING_VERIFICATION,
    VS_CANCELLATION_CONFIRMED,
    VS_CLAIM_CORRECTED,
    VS_RENEWAL_NOT_COMPLETED,
    evaluate_incoming_sender_eligibility,
    evaluate_sender_auth_headers,
    extract_root_domain,
    extract_sender_email,
    parse_renewal_reply,
    strip_quoted_reply_and_sanitize,
)
from app.services.retention_service import is_record_accessible, record_audit_event, stamp_retention_fields
from app.services.workbook_service import get_active_workbook
from app.utils.time_utils import ensure_utc, utc_now

logger = logging.getLogger(__name__)


def _decode_gmail_body(payload: dict[str, Any] | None, max_bytes: int = 65536) -> str:
    """Extract sanitized plain-text body from a Gmail API message payload (no attachments)."""
    if not isinstance(payload, dict):
        return ""

    def _walk(part: dict[str, Any]) -> str:
        mime = str(part.get("mimeType") or "").lower()
        filename = str(part.get("filename") or "").strip()
        if filename:
            return ""  # Never download or parse attachments
        body_obj = part.get("body") or {}
        data_b64 = body_obj.get("data")
        if mime == "text/plain" and data_b64:
            try:
                raw = base64.urlsafe_b64decode(str(data_b64).encode("ascii"))[:max_bytes]
                return raw.decode("utf-8", errors="ignore")
            except Exception:
                return ""
        parts = part.get("parts") or []
        if isinstance(parts, list):
            for child in parts:
                if isinstance(child, dict):
                    found = _walk(child)
                    if found:
                        return found
        return ""

    return _walk(payload)


def _header_value(headers: list[dict[str, Any]], name: str) -> str:
    target = name.strip().lower()
    for item in headers:
        if isinstance(item, dict) and str(item.get("name") or "").strip().lower() == target:
            return str(item.get("value") or "").strip()
    return ""


def _contact_has_asset_access(contact: AuthorisedContact, asset: Asset) -> bool:
    """Delegate asset-level scope enforcement to the canonical authorization service."""
    return bool(contact_has_asset_access(contact, asset.asset_id))


def _match_asset_in_active_workbook(
    workbook_id: str,
    *,
    hostnames: list[str],
    asset_codes: list[str],
    thread_asset_id: int | None = None,
) -> Asset | None:
    if thread_asset_id is not None:
        asset = Asset.query.filter_by(id=thread_asset_id, workbook_id=workbook_id).first()
        if asset is not None and is_record_accessible(asset):
            return asset

    for code in asset_codes:
        asset = Asset.query.filter_by(workbook_id=workbook_id, asset_id=code).first()
        if asset is not None and is_record_accessible(asset):
            return asset

    assets = Asset.query.filter_by(workbook_id=workbook_id, retention_status="ACTIVE").all()
    host_set = {h.strip().lower().rstrip(".") for h in hostnames if h}
    if host_set:
        for asset in assets:
            ah = (asset.domain_or_subdomain or "").strip().lower().rstrip(".")
            if ah in host_set:
                return asset
        # Conservative root-domain fallback only if unambiguous (single match)
        root_set = {extract_root_domain(h) for h in host_set if extract_root_domain(h)}
        root_matches = [
            a for a in assets if extract_root_domain(a.domain_or_subdomain or "") in root_set
        ]
        if len(root_matches) == 1:
            return root_matches[0]
    return None


def _find_thread_context(gmail_thread_id: str | None) -> tuple[int | None, str | None, str | None]:
    if not gmail_thread_id:
        return None, None, None
    prev = (
        IncomingRenewalMessage.query.filter_by(gmail_thread_id=gmail_thread_id)
        .order_by(IncomingRenewalMessage.received_at.desc())
        .first()
    )
    if prev is not None and prev.matched_asset_id:
        return prev.matched_asset_id, prev.renewal_type, prev.expiry_cycle
    return None, None, None


def _parse_iso_date_safe(val: str | None) -> date | None:
    if not val:
        return None
    try:
        return date.fromisoformat(str(val)[:10])
    except ValueError:
        return None


def _cap_expiry(base_exp: datetime, *candidates: datetime | None) -> datetime:
    valid = [ensure_utc(c) for c in candidates if c is not None]
    if not valid:
        return base_exp
    return min([base_exp, *valid])


def _ensure_pending_update_for_case(
    *,
    workbook,
    asset: Asset,
    contact: AuthorisedContact,
    renewal_type: str,
    claimed_new_expiry: date | None,
    claimed_renewal_date: date | None,
    explanation: str | None,
    source_channel: str,
    evidence_refs: list[str] | None,
    now: datetime,
    retention_exp: datetime,
) -> PendingUpdate:
    update_code = f"EMV-{uuid.uuid4().hex[:10].upper()}"
    prev_exp = asset.ssl_expiry_date if renewal_type == "SSL" else asset.domain_expiry_date
    pending = PendingUpdate(
        update_id=update_code,
        workbook_id=workbook.id,
        asset_id=asset.id,
        target_asset_code=asset.asset_id,
        organisation=asset.organisation,
        hostname_or_domain=asset.domain_or_subdomain,
        received_at=now,
        source_channel=source_channel,
        sender_identity=contact.email_address,
        update_type=renewal_type,
        asset_type=asset.asset_type,
        field_name="ssl_expiry_date" if renewal_type == "SSL" else "domain_expiry_date",
        previous_value=prev_exp.isoformat() if prev_exp else None,
        proposed_value=claimed_new_expiry.isoformat() if claimed_new_expiry else None,
        previous_expiry_date=prev_exp,
        parsed_renewal_start_date=claimed_renewal_date,
        parsed_expiry_date=claimed_new_expiry,
        evidence_reference=", ".join(evidence_refs or [])[:500] or None,
        processing_status=PendingStatus.PENDING.value,
        notes=(explanation or "")[:500] or None,
        extra_fields_json={
            "intake_source": source_channel,
            "requires_independent_verification": True,
            "verification_state": "PENDING",
        },
        created_at=now,
        expires_at=retention_exp,
        retention_status="ACTIVE",
        scheduled_deletion_status="SCHEDULED",
    )
    db.session.add(pending)
    db.session.flush()
    return pending


def process_incoming_renewal_message(
    *,
    gmail_message_id: str,
    gmail_thread_id: str | None,
    from_header: str | None,
    to_header: str | None = None,
    subject: str | None = None,
    body_text: str | None = None,
    auth_results_header: str | None = None,
    in_reply_to: str | None = None,
    configured_mailbox_email: str | None = None,
    connection_key: str = DEFAULT_GMAIL_CONNECTION_KEY,
    source_channel: str = "GMAIL_REPLY",
    received_at: datetime | None = None,
    forced_contact: AuthorisedContact | None = None,
    skip_header_auth: bool = False,
) -> dict[str, Any]:
    """Process one incoming reply safely, idempotently, and without modifying Current."""
    now = ensure_utc(received_at) or utc_now()
    existing = IncomingRenewalMessage.query.filter_by(
        connection_key=connection_key,
        gmail_message_id=str(gmail_message_id).strip()[:128],
    ).first()
    if existing is not None:
        return {"status": "DUPLICATE", "message_id": existing.id, "outcome_code": OUTCOME_DUPLICATE_CLAIM}

    active_wb = get_active_workbook()
    meta = stamp_retention_fields(now)
    wb_exp = ensure_utc(getattr(active_wb, "expires_at", None)) if active_wb else None
    base_exp = _cap_expiry(meta["expires_at"], wb_exp)

    sender_email, _is_ambig = extract_sender_email(from_header)
    auth_headers = evaluate_sender_auth_headers(auth_results_header) if auth_results_header else {"overall": "UNKNOWN"}

    # Lookup contact strictly by parsed RFC-5322 addr-spec
    contact = forced_contact
    if contact is None and sender_email:
        contact = AuthorisedContact.query.filter(
            db.func.lower(AuthorisedContact.email_address) == sender_email
        ).first()

    # Thread context lookup
    thread_asset_id, thread_rtype, thread_cycle = _find_thread_context(gmail_thread_id)
    clean_subject = strip_quoted_reply_and_sanitize(subject, max_chars=240)
    clean_body = strip_quoted_reply_and_sanitize(body_text, max_chars=4000)

    # First-pass deterministic parse before final asset-scope check
    thread_asset = Asset.query.get(thread_asset_id) if thread_asset_id else None
    parsed = parse_renewal_reply(
        subject=clean_subject,
        body=clean_body,
        thread_asset_hostname=thread_asset.domain_or_subdomain if thread_asset else None,
        thread_renewal_type=thread_rtype,
        thread_organisation=thread_asset.organisation if thread_asset else None,
        thread_expiry_cycle=thread_cycle,
    )

    matched_asset: Asset | None = None
    if active_wb is not None:
        matched_asset = _match_asset_in_active_workbook(
            active_wb.id,
            hostnames=parsed.get("hostnames_found") or [],
            asset_codes=parsed.get("asset_codes_found") or [],
            thread_asset_id=thread_asset_id,
        )

    contact_is_expired = False
    if contact is not None:
        cexp = ensure_utc(getattr(contact, "expires_at", None))
        contact_is_expired = bool(cexp is None or cexp <= now)
    has_asset_access = (
        True
        if (contact is not None and matched_asset is None)
        else bool(contact is not None and matched_asset is not None and _contact_has_asset_access(contact, matched_asset))
    )

    allowed, auth_code, auth_reason = evaluate_incoming_sender_eligibility(
        from_header=from_header,
        auth_results_header=None if skip_header_auth else auth_results_header,
        require_header_auth_if_present=not skip_header_auth,
        configured_mailbox_email=configured_mailbox_email,
        recipient_to_header=to_header,
        contact_exists=contact is not None,
        contact_is_active=bool(getattr(contact, "is_active", False)),
        contact_retention_status=getattr(contact, "retention_status", None),
        contact_is_expired=contact_is_expired,
        contact_email_verified=bool(getattr(contact, "email_verified", False)),
        contact_email_verified_at=getattr(contact, "email_verified_at", None),
        has_asset_access=has_asset_access,
    )

    msg_exp = _cap_expiry(
        base_exp,
        ensure_utc(getattr(contact, "expires_at", None)) if contact else None,
        ensure_utc(getattr(matched_asset, "expires_at", None)) if matched_asset else None,
    )

    msg_row = IncomingRenewalMessage(
        connection_key=connection_key,
        source_channel=source_channel,
        gmail_message_id=str(gmail_message_id).strip()[:128],
        gmail_thread_id=(gmail_thread_id or "")[:128] or None,
        in_reply_to=(in_reply_to or "")[:255] or None,
        sender_email=sender_email,
        sender_auth_header_status=auth_headers.get("overall", "UNKNOWN"),
        contact_id=contact.id if contact else None,
        auth_result=auth_code,
        rejection_reason=None if allowed else auth_reason,
        raw_subject=clean_subject[:255] if clean_subject else None,
        sanitized_body_preview=clean_body[:2000] if clean_body else None,
        extracted_payload_json=parsed,
        response_category=parsed.get("response_category") if allowed else CAT_REJECTED,
        injection_flags_json=parsed.get("injection_flags") or [],
        matched_workbook_id=active_wb.id if active_wb else None,
        matched_asset_id=matched_asset.id if matched_asset else None,
        renewal_type=parsed.get("renewal_type"),
        expiry_cycle=thread_cycle,
        processing_status="REJECTED" if not allowed else "PROCESSED",
        received_at=now,
        processed_at=now,
        created_at=now,
        expires_at=msg_exp,
        retention_status="ACTIVE",
        scheduled_deletion_status="SCHEDULED",
    )
    db.session.add(msg_row)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        return {"status": "DUPLICATE", "outcome_code": OUTCOME_DUPLICATE_CLAIM}

    if not allowed:
        record_audit_event(
            actor_email=sender_email or "unauthorised",
            actor_id=None,
            action="INCOMING_RENEWAL_REPLY_REJECTED",
            entity_type="incoming_renewal_message",
            entity_id=str(msg_row.id),
            status="DENIED",
            summary=f"Rejected incoming reply ({auth_code}): {auth_reason}"[:400],
        )
        db.session.commit()
        return {
            "status": "REJECTED",
            "message_id": msg_row.id,
            "auth_result": auth_code,
            "outcome_code": OUTCOME_CLAIM_REJECTED,
            "reason": auth_reason,
        }

    # No active workbook or unmatched asset / ambiguous type → keep message & request clarification
    if active_wb is None or matched_asset is None or parsed.get("renewal_type") not in {"DOMAIN", "SSL"}:
        reason = (
            "No active workbook is loaded."
            if active_wb is None
            else (
                "Could not uniquely match a Current asset in the active workbook."
                if matched_asset is None
                else (parsed.get("clarification_reason") or "Please confirm whether this renewal is DOMAIN or SSL.")
            )
        )
        msg_row.processing_status = "CLARIFICATION_NEEDED"
        record_audit_event(
            actor_email=contact.email_address,
            actor_id=None,
            action="INCOMING_RENEWAL_CLARIFICATION_NEEDED",
            entity_type="incoming_renewal_message",
            entity_id=str(msg_row.id),
            status="INFO",
            summary=reason[:400],
        )
        db.session.commit()
        return {
            "status": "CLARIFICATION_NEEDED",
            "message_id": msg_row.id,
            "outcome_code": "CLARIFICATION_NEEDED",
            "reason": reason,
        }

    # Re-verify asset-level permission now that matched_asset is resolved
    if not _contact_has_asset_access(contact, matched_asset):
        msg_row.auth_result = AUTH_ASSET_ACCESS_DENIED
        msg_row.rejection_reason = "Sender does not have permission for the referenced asset."
        msg_row.processing_status = "REJECTED"
        msg_row.response_category = CAT_REJECTED
        db.session.commit()
        return {
            "status": "REJECTED",
            "message_id": msg_row.id,
            "auth_result": AUTH_ASSET_ACCESS_DENIED,
            "outcome_code": OUTCOME_CLAIM_REJECTED,
            "reason": msg_row.rejection_reason,
        }

    rtype = str(parsed["renewal_type"]).upper()
    orig_expiry = matched_asset.ssl_expiry_date if rtype == "SSL" else matched_asset.domain_expiry_date
    claimed_new_exp = _parse_iso_date_safe(parsed.get("claimed_new_expiry_date"))
    claimed_renewal_dt = _parse_iso_date_safe(parsed.get("claimed_renewal_date"))
    expected_dt = _parse_iso_date_safe(parsed.get("expected_completion_date"))
    category = parsed.get("response_category")
    max_attempts = int(current_app.config.get("VERIFICATION_MAX_ATTEMPTS", 5))

    # Ambiguous / vague reply — record without mutating Current
    if category == CAT_AMBIGUOUS:
        msg_row.processing_status = "CLARIFICATION_NEEDED"
        db.session.commit()
        return {
            "status": "CLARIFICATION_NEEDED",
            "message_id": msg_row.id,
            "asset_id": matched_asset.id,
            "hostname": matched_asset.domain_or_subdomain,
            "renewal_type": rtype,
            "outcome_code": "CLARIFICATION_NEEDED",
            "reason": parsed.get("clarification_reason"),
            "notification_kind": CONFIRM_CLARIFICATION_REQUEST,
        }

    # Handle explicit claim correction on an existing open case for same asset+type
    if category == CAT_CLAIM_CORRECTION:
        existing_case = (
            RenewalVerificationCase.query.filter(
                RenewalVerificationCase.workbook_id == active_wb.id,
                RenewalVerificationCase.asset_id == matched_asset.id,
                RenewalVerificationCase.renewal_type == rtype,
                RenewalVerificationCase.verification_status.in_(
                    [
                        "AWAITING_VERIFICATION",
                        "VERIFICATION_PENDING",
                        "VERIFICATION_INCONCLUSIVE",
                        "VERIFICATION_UNAVAILABLE",
                    ]
                ),
            )
            .order_by(RenewalVerificationCase.created_at.desc())
            .first()
        )
        if existing_case is not None:
            existing_case.latest_message_id = msg_row.id
            if claimed_new_exp is not None:
                existing_case.claimed_new_expiry_date = claimed_new_exp
            if claimed_renewal_dt is not None:
                existing_case.claimed_renewal_date = claimed_renewal_dt
            existing_case.explanation = (parsed.get("explanation") or "")[:1000]
            existing_case.evidence_references_json = parsed.get("evidence_references") or []
            existing_case.verification_status = VS_AWAITING_VERIFICATION
            existing_case.outcome_code = OUTCOME_CLAIM_CORRECTED
            existing_case.outcome_reason = "Claim updated with sender correction; awaiting independent verification."
            existing_case.next_verification_at = now
            existing_case.updated_at = now
            msg_row.matched_pending_update_id = existing_case.pending_update_id
            db.session.commit()
            return {
                "status": "CORRECTED",
                "message_id": msg_row.id,
                "case_id": existing_case.id,
                "case_code": existing_case.case_code,
                "outcome_code": OUTCOME_CLAIM_CORRECTED,
                "hostname": matched_asset.domain_or_subdomain,
                "renewal_type": rtype,
            }

    # Create PendingUpdate + RenewalVerificationCase (NEVER modifies Current!)
    pending = _ensure_pending_update_for_case(
        workbook=active_wb,
        asset=matched_asset,
        contact=contact,
        renewal_type=rtype,
        claimed_new_expiry=claimed_new_exp,
        claimed_renewal_date=claimed_renewal_dt,
        explanation=parsed.get("explanation"),
        source_channel=source_channel,
        evidence_refs=parsed.get("evidence_references") or [],
        now=now,
        retention_exp=msg_exp,
    )
    msg_row.matched_pending_update_id = pending.id

    case_code = f"VER-{uuid.uuid4().hex[:10].upper()}"
    if category == CAT_RENEWAL_NOT_COMPLETED:
        sub = str(parsed.get("extracted_status") or "NOT_COMPLETED").upper()
        if sub == SUB_CANCELLED:
            ver_status = VS_CANCELLATION_CONFIRMED
            outcome_code = OUTCOME_CANCELLATION_CONFIRMED
            reason = "Cancellation reported via reply; Current asset preserved pending administrator review."
        else:
            ver_status = VS_RENEWAL_NOT_COMPLETED
            outcome_code = OUTCOME_NOT_COMPLETED_CONFIRMED
            reason = f"Renewal reported as {sub.replace('_', ' ').lower()}; reminders remain active."
        next_ver_at = None
        pending.extra_fields_json = {
            **(pending.extra_fields_json or {}),
            "verification_state": "NOT_COMPLETED",
            "reported_sub_status": sub,
        }
    elif category == CAT_CLAIM_CORRECTION:
        ver_status = VS_CLAIM_CORRECTED
        outcome_code = OUTCOME_CLAIM_CORRECTED
        reason = "Correction recorded; awaiting independent verification."
        next_ver_at = now
    else:
        # CAT_RENEWAL_COMPLETED → must undergo independent verification
        ver_status = VS_AWAITING_VERIFICATION
        outcome_code = None
        reason = "Claimed renewal received; queued for independent verification."
        next_ver_at = now

    case = RenewalVerificationCase(
        case_code=case_code,
        workbook_id=active_wb.id,
        asset_id=matched_asset.id,
        pending_update_id=pending.id,
        latest_message_id=msg_row.id,
        contact_id=contact.id,
        renewal_type=rtype,
        original_expiry_date=orig_expiry,
        claimed_renewal_date=claimed_renewal_dt,
        claimed_new_expiry_date=claimed_new_exp,
        expected_completion_date=expected_dt,
        extracted_status=parsed.get("extracted_status"),
        explanation=(parsed.get("explanation") or "")[:1000],
        evidence_references_json=parsed.get("evidence_references") or [],
        verification_status=ver_status,
        outcome_code=outcome_code,
        outcome_reason=reason,
        attempt_count=0,
        max_attempts=max_attempts,
        next_verification_at=next_ver_at,
        confirmation_status="NOT_QUEUED",
        created_at=now,
        updated_at=now,
        expires_at=msg_exp,
        retention_status="ACTIVE",
        scheduled_deletion_status="SCHEDULED",
    )
    db.session.add(case)
    db.session.flush()

    record_audit_event(
        actor_email=contact.email_address,
        actor_id=None,
        action="INCOMING_RENEWAL_CASE_CREATED",
        entity_type="renewal_verification_case",
        entity_id=case.case_code,
        status="SUCCESS",
        summary=f"Created {rtype} verification case for {matched_asset.domain_or_subdomain} ({ver_status}).",
    )
    db.session.commit()

    # Queue non-completed acknowledgement email post-commit if opted in
    if category == CAT_RENEWAL_NOT_COMPLETED:
        try:
            from app.services.renewal_agent_service import queue_confirmation_deliveries_for_case

            queue_confirmation_deliveries_for_case(case.id, notification_kind=CONFIRM_NOT_COMPLETED_ACK)
        except Exception:
            logger.exception("Failed to queue non-completed acknowledgement email for case %s", case.case_code)

    return {
        "status": "CREATED",
        "message_id": msg_row.id,
        "case_id": case.id,
        "case_code": case.case_code,
        "asset_id": matched_asset.id,
        "hostname": matched_asset.domain_or_subdomain,
        "renewal_type": rtype,
        "verification_status": ver_status,
        "outcome_code": outcome_code,
        "reason": reason,
    }


def poll_incoming_gmail_replies(*, max_results: int | None = None) -> dict[str, Any]:
    """Poll Gmail read-only API and ingest new renewal replies without affecting outgoing send."""
    batch = int(max_results or current_app.config.get("GMAIL_INCOMING_POLL_BATCH_SIZE", 25))
    max_body = int(current_app.config.get("GMAIL_INCOMING_MAX_BODY_BYTES", 65536))
    summary = {"polled": 0, "created": 0, "duplicates": 0, "rejected": 0, "clarification": 0, "status": "OK"}

    try:
        raw_messages = fetch_incoming_gmail_messages(max_results=batch)
    except GmailOAuthError as exc:
        summary["status"] = exc.code
        summary["error"] = redact_secrets(str(exc), 200)
        return summary

    for msg in raw_messages:
        summary["polled"] += 1
        msg_id = str(msg.get("id") or "").strip()
        if not msg_id:
            continue
        payload = msg.get("payload") or {}
        headers = payload.get("headers") or []
        from_hdr = _header_value(headers, "From")
        to_hdr = _header_value(headers, "To")
        subject = _header_value(headers, "Subject")
        in_reply_to = _header_value(headers, "In-Reply-To")
        auth_results = _header_value(headers, "Authentication-Results")
        body_text = _decode_gmail_body(payload, max_bytes=max_body)
        internal_ms = msg.get("internalDate")
        rec_at = utc_now()
        if internal_ms:
            try:
                rec_at = datetime.fromtimestamp(int(internal_ms) / 1000.0, tz=rec_at.tzinfo)
            except (TypeError, ValueError):
                rec_at = utc_now()

        res = process_incoming_renewal_message(
            gmail_message_id=msg_id,
            gmail_thread_id=msg.get("threadId"),
            from_header=from_hdr,
            to_header=to_hdr,
            subject=subject,
            body_text=body_text,
            auth_results_header=auth_results,
            in_reply_to=in_reply_to,
            configured_mailbox_email=msg.get("_configured_mailbox_email"),
            source_channel="GMAIL_REPLY",
            received_at=rec_at,
        )
        st = res.get("status")
        if st == "CREATED":
            summary["created"] += 1
        elif st == "DUPLICATE":
            summary["duplicates"] += 1
        elif st == "REJECTED":
            summary["rejected"] += 1
        elif st == "CLARIFICATION_NEEDED":
            summary["clarification"] += 1
    return summary
