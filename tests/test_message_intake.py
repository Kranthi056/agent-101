"""Prompt 6 tests: Message intake, conversation management, authorization, and 10-day retention.

Uses an isolated temporary SQLite database via pytest fixtures (no external DB server).
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from app.extensions import db
from app.models.access import AssetAccessAssignment
from app.models.asset import Asset
from app.models.audit import AuditLog
from app.models.contact import AuthorisedContact
from app.models.conversation import Conversation, ConversationLog, MessageAttachment
from app.models.user import User, UserRole
from app.models.workbook import Workbook, WorkbookState
from app.services.message_service import (
    MessageError,
    get_authorized_context_messages,
    intake_contact_message,
)
from app.services.retention_service import purge_expired_data, stamp_retention_fields
from app.utils.time_utils import utc_now


def _seed_assets():
    meta = stamp_retention_fields()
    wb = Workbook(
        original_filename="msg_test.xlsx",
        stored_filename="msg_test.xlsx",
        state=WorkbookState.ACTIVE.value,
        is_active=True,
        **meta,
    )
    db.session.add(wb)
    db.session.flush()
    a1 = Asset(workbook_id=wb.id, asset_id="AST-001", domain_or_subdomain="alpha.test", asset_type="DOMAIN", **meta)
    a2 = Asset(workbook_id=wb.id, asset_id="AST-002", domain_or_subdomain="beta.test", asset_type="DOMAIN", **meta)
    db.session.add_all([a1, a2])
    db.session.commit()
    return wb, a1, a2


def _make_user(email: str, role: str, password: str = "StrongTestPass!2026"):
    u = User(
        username=email.split("@")[0],
        email=email,
        full_name=f"User {email}",
        role=role,
        is_active=True,
        **stamp_retention_fields(),
    )
    u.set_password(password)
    db.session.add(u)
    db.session.commit()
    return u


def _make_contact(email=None, phone=None, role="APPROVER", scope="ASSIGNED_ONLY", email_verified=False, active=True):
    now = utc_now()
    c = AuthorisedContact(
        contact_name="Test Contact",
        email_address=email,
        phone_number=phone,
        email_verified=email_verified,
        email_verified_at=now if email_verified else None,
        phone_verified=False,
        role=role,
        asset_scope_mode=scope,
        is_active=active,
        **stamp_retention_fields(now),
    )
    db.session.add(c)
    db.session.commit()
    return c


def test_authorized_user_create_continue_and_non_secret_audit(auth_client):
    _seed_assets()
    secret_phrase = "CONFIDENTIAL_RENEWAL_TEXT_12345"
    r = auth_client.post(
        "/api/conversations",
        json={"message": secret_phrase, "subject": "SSL Check", "asset_code": "AST-001"},
    )
    assert r.status_code == 201
    data = r.get_json()
    assert data["ai_configured"] is False
    assert data["processing_status"] == "AWAITING_PROCESSING"
    uid = data["conversation"]["conversation_uid"]

    # Continue thread
    r2 = auth_client.post(f"/api/conversations/{uid}/messages", json={"message": "Follow up details"})
    assert r2.status_code == 201
    detail = auth_client.get(f"/api/conversations/{uid}").get_json()
    assert len(detail["messages"]) == 2

    # Audit trail must NOT contain raw message contents
    logs = AuditLog.query.filter_by(target_id=uid).all()
    assert len(logs) >= 2
    assert all(secret_phrase not in log.action_summary for log in logs)


def test_validation_mass_assignment_and_xss_stored_as_plain_text(auth_client, app):
    assert auth_client.post("/api/conversations", json={"message": "   "}).status_code == 400
    assert auth_client.post("/api/conversations", json={"message": "x" * 2500}).status_code == 400
    assert auth_client.post("/api/conversations", json={"message": "hi", "sender_identity": "spoof@evil.test"}).status_code == 400
    assert auth_client.post("/api/conversations", json={"message": "hi", "channel": "TELEGRAM"}).status_code == 400
    assert auth_client.get("/api/conversations/not-a-uuid").status_code == 400

    xss_payload = "<script>alert(1)</script><img src=x onerror=alert(2)>"
    r = auth_client.post("/api/conversations", json={"message": xss_payload})
    assert r.status_code == 201
    assert r.get_json()["message"]["message_content"] == xss_payload


def test_role_asset_scope_and_cross_user_isolation(app):
    _seed_assets()
    verifier1 = _make_user("v1@example.test", UserRole.VERIFIER.value)
    verifier2 = _make_user("v2@example.test", UserRole.VERIFIER.value)
    viewer = _make_user("viewer@example.test", UserRole.VIEWER.value)
    db.session.add(AssetAccessAssignment(user_id=verifier1.id, asset_code="AST-001", **stamp_retention_fields()))
    db.session.commit()

    c1 = app.test_client()
    c1.post("/login", data={"email": "v1@example.test", "password": "StrongTestPass!2026"})
    assert c1.post("/api/conversations", json={"message": "ok", "asset_code": "AST-001"}).status_code == 201
    assert c1.post("/api/conversations", json={"message": "denied", "asset_code": "AST-002"}).status_code == 403
    uid = c1.get("/api/conversations").get_json()["items"][0]["conversation_uid"]

    # Cross-user access blocked
    c2 = app.test_client()
    c2.post("/login", data={"email": "v2@example.test", "password": "StrongTestPass!2026"})
    assert c2.get(f"/api/conversations/{uid}").status_code == 403
    assert c2.post(f"/api/conversations/{uid}/messages", json={"message": "hijack"}).status_code == 403
    assert c2.delete(f"/api/conversations/{uid}").status_code == 403

    # VIEWER cannot send operational agent instructions
    cv = app.test_client()
    cv.post("/login", data={"email": "viewer@example.test", "password": "StrongTestPass!2026"})
    assert cv.post("/api/conversations", json={"message": "unauthorized"}).status_code == 403


def test_contact_intake_authorization_outcomes(app):
    _seed_assets()
    # Unverified transport adapter rejected
    with pytest.raises(MessageError) as exc:
        intake_contact_message("nobody@example.test", "EMAIL", {"message": "hi"}, channel_verified_by_adapter=False)
    assert exc.value.status_code == 403

    # Unknown sender
    with pytest.raises(MessageError) as exc:
        intake_contact_message("nobody@example.test", "EMAIL", {"message": "hi"}, channel_verified_by_adapter=True)
    assert exc.value.status_code == 401

    # Unverified channel
    _make_contact(email="unv@example.test", email_verified=False)
    with pytest.raises(MessageError):
        intake_contact_message("unv@example.test", "EMAIL", {"message": "hi"}, channel_verified_by_adapter=True)

    # Disabled contact
    _make_contact(email="dis@example.test", email_verified=True, active=False)
    with pytest.raises(MessageError):
        intake_contact_message("dis@example.test", "EMAIL", {"message": "hi"}, channel_verified_by_adapter=True)

    # Expired contact
    exp_c = _make_contact(email="exp@example.test", email_verified=True)
    exp_c.expires_at = utc_now() - timedelta(minutes=5)
    db.session.commit()
    with pytest.raises(MessageError):
        intake_contact_message("exp@example.test", "EMAIL", {"message": "hi"}, channel_verified_by_adapter=True)

    # Verified contact scoped to AST-001 only
    ok_c = _make_contact(email="ok@example.test", email_verified=True, scope="ASSIGNED_ONLY")
    db.session.add(AssetAccessAssignment(contact_id=ok_c.id, asset_code="AST-001", **stamp_retention_fields()))
    db.session.commit()
    res = intake_contact_message(
        "ok@example.test", "EMAIL", {"message": "AST-001 renewed", "asset_code": "AST-001"}, channel_verified_by_adapter=True
    )
    assert res["processing_status"] == "AWAITING_PROCESSING"
    with pytest.raises(MessageError) as exc_asset:
        intake_contact_message(
            "ok@example.test", "EMAIL", {"message": "AST-002", "asset_code": "AST-002"}, channel_verified_by_adapter=True
        )
    assert exc_asset.value.status_code == 403


def test_ten_day_retention_purges_conversations_messages_and_attachments(auth_client, app):
    r = auth_client.post("/api/conversations", json={"message": "Will expire after 10 days"})
    uid = r.get_json()["conversation"]["conversation_uid"]
    conv = Conversation.query.filter_by(conversation_uid=uid).first()
    msg = ConversationLog.query.filter_by(conversation_id=conv.id).first()

    att_dir = Path(app.config["ATTACHMENTS_DIR"])
    att_dir.mkdir(parents=True, exist_ok=True)
    att_file = att_dir / "test-expired-attachment.txt"
    att_file.write_text("temp attachment", encoding="utf-8")
    past = utc_now() - timedelta(days=11)
    db.session.add(
        MessageAttachment(
            conversation_id=conv.id,
            message_id=msg.id,
            original_filename="receipt.txt",
            stored_filename="test-expired-attachment.txt",
            content_type="text/plain",
            file_size_bytes=15,
            created_at=past,
            expires_at=past + timedelta(days=10),
        )
    )
    conv.created_at = past
    conv.expires_at = past + timedelta(days=10)
    msg.created_at = past
    msg.expires_at = past + timedelta(days=10)
    db.session.commit()

    # Expired conversation cannot be retrieved or used as AI context
    assert auth_client.get(f"/api/conversations/{uid}").status_code == 404
    admin = User.query.filter_by(email="admin@example.test").first()
    with pytest.raises(MessageError):
        get_authorized_context_messages(admin, uid)

    counts = purge_expired_data(compact_db=False)
    assert counts["conversation_threads_purged"] >= 1
    assert counts["conversations_purged"] >= 1
    assert counts["attachments_purged"] >= 1
    assert not att_file.exists()
    assert Conversation.query.count() == 0
    assert ConversationLog.query.count() == 0
    assert MessageAttachment.query.count() == 0
