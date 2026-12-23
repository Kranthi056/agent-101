"""Prompt 5 tests: Authorised Contacts, Identity Verification, RBAC, Asset Scope, and Retention.

NOTE: These tests inject in-memory capture providers strictly inside test execution to assert
token/OTP lifecycle semantics; production defaults remain UnconfiguredEmailProvider and
UnconfiguredPhoneProvider returning NOT_CONFIGURED.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from app import create_app
from app.extensions import db
from app.models.access import AssetAccessAssignment
from app.models.asset import Asset
from app.models.contact import AuthorisedContact, ContactVerificationChallenge
from app.models.pending import PendingUpdate
from app.models.setting import ensure_default_settings
from app.models.user import User, UserRole
from app.models.workbook import Workbook, WorkbookState
from app.services.auth_service import authenticate_user, bootstrap_first_admin, is_setup_mode
from app.services.authorization_service import (
    AUTH_ASSET_ACCESS_DENIED,
    AUTH_AUTHORIZED,
    AUTH_CHANNEL_NOT_VERIFIED,
    AUTH_DISABLED_CONTACT,
    AUTH_EXPIRED_CONTACT,
    AUTH_INSUFFICIENT_ROLE,
    AUTH_UNKNOWN_SENDER,
    AUTH_UNVERIFIED_IDENTITY,
    PERM_APPROVE_UPDATES,
    PERM_SUBMIT_UPDATE,
    PERM_VIEW_ASSETS,
    authorize_agent_message,
)
from app.services.retention_service import purge_expired_data, stamp_retention_fields
from app.services.verification_service import (
    UnconfiguredEmailProvider,
    UnconfiguredPhoneProvider,
    VerificationError,
    request_channel_verification,
    set_email_provider,
    set_phone_provider,
    verify_email_token,
    verify_phone_otp,
)
from app.utils.time_utils import utc_now


class _CaptureEmailProvider:
    is_configured = True

    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    def send_email_token(self, recipient_email: str, raw_token: str, expires_minutes: int) -> str:
        self.sent.append((recipient_email, raw_token))
        return "SENT_TEST"


class _CapturePhoneProvider:
    is_configured = True

    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    def send_phone_otp(self, recipient_phone: str, raw_otp: str, expires_minutes: int) -> str:
        self.sent.append((recipient_phone, raw_otp))
        return "SENT_TEST"


@pytest.fixture()
def capture_providers(app):
    email_p = _CaptureEmailProvider()
    phone_p = _CapturePhoneProvider()
    app.config["EMAIL_PROVIDER_CONFIGURED"] = True
    app.config["SMS_PROVIDER_CONFIGURED"] = True
    set_email_provider(email_p)
    set_phone_provider(phone_p)
    try:
        yield email_p, phone_p
    finally:
        set_email_provider(UnconfiguredEmailProvider())
        set_phone_provider(UnconfiguredPhoneProvider())
        app.config["EMAIL_PROVIDER_CONFIGURED"] = False
        app.config["SMS_PROVIDER_CONFIGURED"] = False


def _seed_workbook_with_assets():
    meta = stamp_retention_fields()
    wb = Workbook(
        original_filename="test.xlsx",
        stored_filename="test_stored.xlsx",
        state=WorkbookState.ACTIVE.value,
        is_active=True,
        **meta,
    )
    db.session.add(wb)
    db.session.flush()
    a1 = Asset(
        workbook_id=wb.id,
        asset_id="AST-001",
        domain_or_subdomain="alpha.example.test",
        organisation="Alpha Org",
        asset_type="DOMAIN",
        **meta,
    )
    a2 = Asset(
        workbook_id=wb.id,
        asset_id="AST-002",
        domain_or_subdomain="beta.example.test",
        organisation="Beta Org",
        asset_type="DOMAIN",
        **meta,
    )
    db.session.add_all([a1, a2])
    db.session.flush()
    pending_a1 = PendingUpdate(
        update_id="UPD-1",
        workbook_id=wb.id,
        asset_id=a1.id,
        target_asset_code="AST-001",
        update_type="DOMAIN",
        field_name="domain_expiry_date",
        proposed_value="2027-01-01",
        processing_status="RECEIVED",
        **meta,
    )
    pending_a2 = PendingUpdate(
        update_id="UPD-2",
        workbook_id=wb.id,
        asset_id=a2.id,
        target_asset_code="AST-002",
        update_type="DOMAIN",
        field_name="domain_expiry_date",
        proposed_value="2027-02-01",
        processing_status="RECEIVED",
        **meta,
    )
    db.session.add_all([pending_a1, pending_a2])
    db.session.commit()
    return wb, a1, a2


def _make_contact(email=None, phone=None, role="APPROVER", scope="ASSIGNED_ONLY"):
    c = AuthorisedContact(
        contact_name="Contact Test",
        email_address=email,
        phone_number=phone,
        email_verified=False,
        phone_verified=False,
        role=role,
        asset_scope_mode=scope,
        is_active=True,
        **stamp_retention_fields(),
    )
    db.session.add(c)
    db.session.commit()
    return c


def test_contact_creation_starts_unverified_and_prevents_duplicates(auth_client):
    r = auth_client.post(
        "/api/contacts",
        json={
            "contact_name": "Alice Ops",
            "email_address": "Alice@Example.Test",
            "phone_number": "+91 9876543210",
            "role": "APPROVER",
        },
    )
    assert r.status_code == 201
    contact = r.get_json()["contact"]
    assert contact["email_address"] == "alice@example.test"
    assert contact["email_verified"] is False
    assert contact["phone_verified"] is False
    assert contact["asset_scope_mode"] == "ASSIGNED_ONLY"
    assert contact["overall_auth_status"] == "PENDING_VERIFICATION"

    dup_email = auth_client.post(
        "/api/contacts",
        json={"contact_name": "Alice 2", "email_address": "alice@example.test", "role": "READ_ONLY"},
    )
    assert dup_email.status_code == 409

    dup_phone = auth_client.post(
        "/api/contacts",
        json={"contact_name": "Bob", "phone_number": "+91 9876543210", "role": "READ_ONLY"},
    )
    assert dup_phone.status_code == 409


def test_default_delivery_providers_are_honestly_not_configured(auth_client):
    r = auth_client.post(
        "/api/contacts",
        json={"contact_name": "NoProv", "email_address": "noprov@example.test", "role": "READ_ONLY"},
    )
    cid = r.get_json()["contact"]["id"]
    req = auth_client.post(f"/api/contacts/{cid}/verify/request", json={"channel": "EMAIL"})
    assert req.status_code == 201
    body = req.get_json()
    assert body["delivery_status"] == "NOT_CONFIGURED"
    assert body["delivery_configured"] is False
    assert "token" not in body and "otp" not in body
    assert "token_hash" not in body["challenge"] and "token_salt" not in body["challenge"]


def test_email_verification_success_invalid_expired_and_reused(app, auth_client, capture_providers):
    email_p, _ = capture_providers
    contact = _make_contact(email="em@example.test", role="APPROVER")
    res = request_channel_verification(contact, "EMAIL", "admin@example.test", bypass_rate_limit=True)
    assert res["delivery_status"] == "SENT_TEST"
    raw_token = email_p.sent[-1][1]

    # GET confirmation page MUST NOT consume token
    get_resp = auth_client.get(f"/verify/email/{raw_token}")
    assert get_resp.status_code == 200
    assert not db.session.get(AuthorisedContact, contact.id).email_verified

    # Invalid token rejected
    with pytest.raises(VerificationError):
        verify_email_token("invalid-token-value-123456")

    # Valid token verifies email only (single-use)
    updated = verify_email_token(raw_token)
    assert updated.email_verified is True
    assert updated.phone_verified is False

    # Reused token rejected
    with pytest.raises(VerificationError):
        verify_email_token(raw_token)

    # Expired token rejected
    c2 = _make_contact(email="exp@example.test", role="READ_ONLY")
    request_channel_verification(c2, "EMAIL", "admin@example.test", bypass_rate_limit=True)
    expired_tok = email_p.sent[-1][1]
    ch = ContactVerificationChallenge.query.filter_by(contact_id=c2.id).first()
    ch.challenge_expires_at = utc_now() - timedelta(minutes=1)
    db.session.commit()
    with pytest.raises(VerificationError):
        verify_email_token(expired_tok)


def test_phone_otp_success_invalid_expired_and_attempt_lockout(app, capture_providers):
    _, phone_p = capture_providers
    c1 = _make_contact(phone="+919999900001", role="APPROVER")
    request_channel_verification(c1, "PHONE", "admin@example.test", bypass_rate_limit=True)
    otp = phone_p.sent[-1][1]
    assert len(otp) == 6 and otp.isdigit()
    verify_phone_otp(c1, otp, "admin@example.test")
    assert db.session.get(AuthorisedContact, c1.id).phone_verified is True

    # Invalid OTP attempts lock out challenge
    c2 = _make_contact(phone="+919999900002", role="APPROVER")
    request_channel_verification(c2, "PHONE", "admin@example.test", bypass_rate_limit=True)
    max_attempts = app.config["VERIFICATION_MAX_ATTEMPTS"]
    for i in range(max_attempts):
        with pytest.raises(VerificationError) as exc_info:
            verify_phone_otp(c2, "000000", "admin@example.test")
        if i == max_attempts - 1:
            assert exc_info.value.status_code == 429

    # Expired OTP rejected
    c3 = _make_contact(phone="+919999900003", role="APPROVER")
    request_channel_verification(c3, "PHONE", "admin@example.test", bypass_rate_limit=True)
    exp_otp = phone_p.sent[-1][1]
    ch = ContactVerificationChallenge.query.filter_by(contact_id=c3.id).first()
    ch.challenge_expires_at = utc_now() - timedelta(seconds=5)
    db.session.commit()
    with pytest.raises(VerificationError):
        verify_phone_otp(c3, exp_otp, "admin@example.test")


def test_agent_message_authorization_outcomes(app, capture_providers):
    email_p, phone_p = capture_providers
    _seed_workbook_with_assets()

    assert authorize_agent_message("nobody@example.test", "EMAIL", PERM_VIEW_ASSETS).outcome == AUTH_UNKNOWN_SENDER

    unverified = _make_contact(email="u@example.test", phone="+919000000001", role="APPROVER")
    assert authorize_agent_message("u@example.test", "EMAIL", PERM_SUBMIT_UPDATE).outcome == AUTH_UNVERIFIED_IDENTITY

    # Verify email ONLY -> phone must return CHANNEL_NOT_VERIFIED
    request_channel_verification(unverified, "EMAIL", "admin@example.test", bypass_rate_limit=True)
    verify_email_token(email_p.sent[-1][1])
    assert authorize_agent_message("u@example.test", "EMAIL", PERM_VIEW_ASSETS, "AST-001").outcome == AUTH_ASSET_ACCESS_DENIED
    assert authorize_agent_message("+919000000001", "WHATSAPP", PERM_VIEW_ASSETS, "AST-001").outcome == AUTH_CHANNEL_NOT_VERIFIED

    # Assign AST-001 -> AST-001 authorised, AST-002 denied
    db.session.add(AssetAccessAssignment(contact_id=unverified.id, asset_code="AST-001", **stamp_retention_fields()))
    db.session.commit()
    assert authorize_agent_message("u@example.test", "EMAIL", PERM_APPROVE_UPDATES, "AST-001").outcome == AUTH_AUTHORIZED
    assert authorize_agent_message("u@example.test", "EMAIL", PERM_APPROVE_UPDATES, "AST-002").outcome == AUTH_ASSET_ACCESS_DENIED

    # Insufficient role
    ro = _make_contact(email="ro@example.test", role="READ_ONLY", scope="ALL")
    request_channel_verification(ro, "EMAIL", "admin@example.test", bypass_rate_limit=True)
    verify_email_token(email_p.sent[-1][1])
    assert authorize_agent_message("ro@example.test", "EMAIL", PERM_SUBMIT_UPDATE, "AST-001").outcome == AUTH_INSUFFICIENT_ROLE

    # Disabled contact
    ro.is_active = False
    db.session.commit()
    assert authorize_agent_message("ro@example.test", "EMAIL", PERM_VIEW_ASSETS, "AST-001").outcome == AUTH_DISABLED_CONTACT

    # Expired contact (with authoritative verification timestamp so expiry itself triggers rejection)
    exp_c = _make_contact(email="old@example.test", role="ADMIN", scope="ALL")
    exp_c.email_verified = True
    exp_c.email_verified_at = utc_now() - timedelta(days=2)
    exp_c.expires_at = utc_now() - timedelta(days=1)
    db.session.commit()
    assert authorize_agent_message("old@example.test", "EMAIL", PERM_VIEW_ASSETS, "AST-001").outcome == AUTH_EXPIRED_CONTACT

    # Phone-only verified contact cannot authorise EMAIL
    ph_c = _make_contact(email="p2@example.test", phone="+919000000002", role="APPROVER", scope="ALL")
    request_channel_verification(ph_c, "PHONE", "admin@example.test", bypass_rate_limit=True)
    verify_phone_otp(ph_c, phone_p.sent[-1][1], "admin@example.test")
    assert authorize_agent_message("p2@example.test", "EMAIL", PERM_VIEW_ASSETS, "AST-001").outcome == AUTH_CHANNEL_NOT_VERIFIED


def test_replacement_identity_workflow_preserves_old_verified_channel(app, auth_client, capture_providers):
    email_p, _ = capture_providers
    contact = _make_contact(email="oldmail@example.test", role="APPROVER", scope="ALL")
    request_channel_verification(contact, "EMAIL", "admin@example.test", bypass_rate_limit=True)
    verify_email_token(email_p.sent[-1][1])

    # Direct overwrite of verified email blocked
    patch_r = auth_client.patch(f"/api/contacts/{contact.id}", json={"email_address": "newmail@example.test"})
    assert patch_r.status_code == 409

    # Start replacement workflow -> old email stays active
    request_channel_verification(
        contact, "EMAIL", "admin@example.test", replacement_value="newmail@example.test", bypass_rate_limit=True
    )
    rep_tok = email_p.sent[-1][1]
    assert authorize_agent_message("oldmail@example.test", "EMAIL", PERM_VIEW_ASSETS).allowed is True
    assert authorize_agent_message("newmail@example.test", "EMAIL", PERM_VIEW_ASSETS).outcome == AUTH_UNKNOWN_SENDER

    # After verification, replacement promotes and old email no longer matches
    verify_email_token(rep_tok)
    assert authorize_agent_message("newmail@example.test", "EMAIL", PERM_VIEW_ASSETS).allowed is True
    assert authorize_agent_message("oldmail@example.test", "EMAIL", PERM_VIEW_ASSETS).outcome == AUTH_UNKNOWN_SENDER


def test_viewer_asset_filtering_and_admin_only_contact_routes(app):
    _seed_workbook_with_assets()
    viewer = User(
        username="viewer1",
        email="viewer1@example.test",
        full_name="Scoped Viewer",
        role=UserRole.VIEWER.value,
        is_active=True,
        **stamp_retention_fields(),
    )
    viewer.set_password("ViewerPass!2026")
    db.session.add(viewer)
    db.session.flush()
    db.session.add(AssetAccessAssignment(user_id=viewer.id, asset_code="AST-001", **stamp_retention_fields()))
    db.session.commit()

    client = app.test_client()
    assert client.post("/login", data={"email": "viewer1@example.test", "password": "ViewerPass!2026"}).status_code == 302

    assets_res = client.get("/api/assets")
    assert assets_res.status_code == 200
    assert [i["asset_id"] for i in assets_res.get_json()["items"]] == ["AST-001"]
    assert client.get("/api/assets/AST-001").status_code == 200
    assert client.get("/api/assets/AST-002").status_code == 403

    pending_res = client.get("/api/pending")
    assert [i["target_asset_code"] for i in pending_res.get_json()["items"]] == ["AST-001"]

    # Non-admin denied on contact mutations
    assert client.post("/api/contacts", json={"contact_name": "X", "email_address": "x@example.test"}).status_code == 403


def test_emergency_disable_requires_confirmation_and_reason(auth_client, capture_providers):
    email_p, _ = capture_providers
    contact = _make_contact(email="vip@example.test", role="ADMIN", scope="ALL")
    request_channel_verification(contact, "EMAIL", "admin@example.test", bypass_rate_limit=True)
    verify_email_token(email_p.sent[-1][1])

    missing = auth_client.post(f"/api/contacts/{contact.id}/disable", json={})
    assert missing.status_code == 400

    ok = auth_client.post(
        f"/api/contacts/{contact.id}/disable",
        json={"confirmed": True, "reason": "Compromised mailbox reported"},
    )
    assert ok.status_code == 200
    assert ok.get_json()["contact"]["is_active"] is False


def test_csrf_protection_enforced_on_contact_and_email_verify(tmp_path: Path):
    application = create_app("testing")
    application.config.update(
        WTF_CSRF_ENABLED=True,
        SQLALCHEMY_DATABASE_URI=f"sqlite:///{(tmp_path / 'csrf.db').as_posix()}",
    )
    with application.app_context():
        db.create_all()
        ensure_default_settings()
        client = application.test_client()
        assert client.post("/api/verify/email", json={"token": "abcdef1234567890"}).status_code == 400
        db.drop_all()


def test_retention_purge_deletes_contacts_challenges_assignments_and_expired_users(app):
    past = utc_now() - timedelta(days=11)
    contact = _make_contact(email="purge@example.test", role="READ_ONLY")
    db.session.add(
        ContactVerificationChallenge(
            contact_id=contact.id,
            channel="EMAIL",
            purpose="VERIFY",
            target_identity="purge@example.test",
            token_salt="salt",
            token_hash="hash",
            challenge_expires_at=past,
            created_at=past,
            expires_at=past,
        )
    )
    db.session.add(
        AssetAccessAssignment(
            contact_id=contact.id,
            asset_code="AST-001",
            created_at=past,
            expires_at=past,
        )
    )
    contact.created_at = past
    contact.expires_at = past

    admin = User.query.filter_by(email="admin@example.test").first()
    admin.created_at = past
    admin.expires_at = past
    db.session.commit()

    assert authenticate_user("admin@example.test", "StrongTestPass!2026") is None
    counts = purge_expired_data(compact_db=False)
    assert counts["challenges_purged"] >= 1
    assert counts["asset_access_purged"] >= 1
    assert counts["contacts_purged"] >= 1
    assert counts["users_purged"] >= 1
    assert is_setup_mode() is True

    app.config["SETUP_TOKEN"] = "secure-bootstrap-token-xyz"
    _, err = bootstrap_first_admin("newadmin@example.test", "New Admin", "NewStrongPass!2026", setup_token="wrong")
    assert err is not None
    created, err = bootstrap_first_admin(
        "newadmin@example.test", "New Admin", "NewStrongPass!2026", setup_token="secure-bootstrap-token-xyz"
    )
    assert err is None and created is not None
    assert is_setup_mode() is False


def test_legacy_unverified_flags_without_timestamp_are_rejected(app):
    legacy = _make_contact(email="legacy@example.test", phone="+919800000001", role="ADMIN", scope="ALL")
    # Simulate a legacy row flagged True without authoritative email_verified_at/phone_verified_at
    legacy.email_verified = True
    legacy.phone_verified = True
    db.session.commit()

    assert legacy.is_email_verified_authoritative is False
    assert legacy.is_phone_verified_authoritative is False
    assert legacy.verified_channels == []
    assert legacy.overall_auth_status == "PENDING_VERIFICATION"
    assert legacy.to_dict()["email_verified"] is False
    assert legacy.to_dict()["phone_verified"] is False
    assert authorize_agent_message("legacy@example.test", "EMAIL", PERM_VIEW_ASSETS, "AST-001").outcome == AUTH_UNVERIFIED_IDENTITY
    assert authorize_agent_message("+919800000001", "PHONE", PERM_VIEW_ASSETS, "AST-001").outcome == AUTH_UNVERIFIED_IDENTITY


def test_contact_status_transitions_and_revoked_asset_access(auth_client, capture_providers):
    email_p, phone_p = capture_providers
    contact = _make_contact(email="dual@example.test", phone="+919800000010", role="APPROVER", scope="ASSIGNED_ONLY")
    assert contact.overall_auth_status == "PENDING_VERIFICATION"

    # Partial verification (email only)
    request_channel_verification(contact, "EMAIL", "admin@example.test", bypass_rate_limit=True)
    verify_email_token(email_p.sent[-1][1])
    db.session.refresh(contact)
    assert contact.overall_auth_status == "PARTIALLY_VERIFIED"
    assert contact.verified_channels == ["EMAIL"]

    # ASSIGNED_ONLY cannot approve without specifying an assigned asset code
    assert authorize_agent_message("dual@example.test", "EMAIL", PERM_APPROVE_UPDATES, None).outcome == AUTH_ASSET_ACCESS_DENIED

    # Grant then revoke asset assignment -> takes effect immediately
    auth_client.post(f"/api/contacts/{contact.id}/assets", json={"asset_scope_mode": "ASSIGNED_ONLY", "assigned_assets": ["AST-001"]})
    assert authorize_agent_message("dual@example.test", "EMAIL", PERM_APPROVE_UPDATES, "AST-001").outcome == AUTH_AUTHORIZED
    auth_client.post(f"/api/contacts/{contact.id}/assets", json={"asset_scope_mode": "ASSIGNED_ONLY", "assigned_assets": []})
    assert authorize_agent_message("dual@example.test", "EMAIL", PERM_APPROVE_UPDATES, "AST-001").outcome == AUTH_ASSET_ACCESS_DENIED

    # Full verification (add phone)
    request_channel_verification(contact, "PHONE", "admin@example.test", bypass_rate_limit=True)
    verify_phone_otp(contact, phone_p.sent[-1][1], "admin@example.test")
    db.session.refresh(contact)
    assert contact.overall_auth_status == "AUTHORIZED"
    assert set(contact.verified_channels) == {"EMAIL", "PHONE"}

    # Disable and reactivate recalculates status cleanly
    auth_client.post(f"/api/contacts/{contact.id}/disable", json={"confirmed": True, "reason": "Audit test"})
    db.session.refresh(contact)
    assert contact.overall_auth_status == "DISABLED"
    assert authorize_agent_message("dual@example.test", "EMAIL", PERM_VIEW_ASSETS).outcome == AUTH_DISABLED_CONTACT
    assert authorize_agent_message("+919800000010", "PHONE", PERM_VIEW_ASSETS).outcome == AUTH_DISABLED_CONTACT

    auth_client.post(f"/api/contacts/{contact.id}/enable", json={})
    db.session.refresh(contact)
    assert contact.overall_auth_status == "AUTHORIZED"


def test_patch_disable_invalidates_open_challenges_and_viewer_cannot_export_workbook(app, auth_client, capture_providers):
    wb, _, _ = _seed_workbook_with_assets()
    contact = _make_contact(email="patchdis@example.test", role="READ_ONLY")
    request_channel_verification(contact, "EMAIL", "admin@example.test", bypass_rate_limit=True)
    r = auth_client.patch(f"/api/contacts/{contact.id}", json={"is_active": False})
    assert r.status_code == 200
    ch = ContactVerificationChallenge.query.filter_by(contact_id=contact.id).first()
    assert ch.is_invalidated is True

    viewer = User(
        username="viewer_wb",
        email="viewer_wb@example.test",
        full_name="Scoped Viewer",
        role=UserRole.VIEWER.value,
        is_active=True,
        **stamp_retention_fields(),
    )
    viewer.set_password("ViewerPass!2026")
    db.session.add(viewer)
    db.session.commit()

    client = app.test_client()
    assert client.post("/login", data={"email": "viewer_wb@example.test", "password": "ViewerPass!2026"}).status_code == 302
    assert client.get("/api/workbooks/active/export").status_code == 403
    assert client.get(f"/api/workbooks/{wb.id}/preview").status_code == 403


def test_resend_cooldown_enforced(app, capture_providers):
    contact = _make_contact(phone="+919800000099", role="APPROVER")
    request_channel_verification(contact, "PHONE", "admin@example.test")
    with pytest.raises(VerificationError) as exc_info:
        request_channel_verification(contact, "PHONE", "admin@example.test")
    assert exc_info.value.status_code == 429


def test_prompt52_least_privilege_and_expiry_caps(app, auth_client, capture_providers):
    wb, _, _ = _seed_workbook_with_assets()

    # Duplicate phone differing only by spaces must be rejected
    r1 = auth_client.post(
        "/api/contacts",
        json={"contact_name": "Phone A", "phone_number": "+91 90000 11223", "role": "READ_ONLY"},
    )
    assert r1.status_code == 201
    cid = r1.get_json()["contact"]["id"]
    r2 = auth_client.post(
        "/api/contacts",
        json={"contact_name": "Phone B", "phone_number": "+919000011223", "role": "READ_ONLY"},
    )
    assert r2.status_code == 409

    # Invalid access_level must be rejected with HTTP 400 (never silently coerced)
    bad_lvl = auth_client.post(
        f"/api/contacts/{cid}/assets",
        json={"asset_scope_mode": "ASSIGNED_ONLY", "assigned_assets": ["AST-001"], "access_level": "SUPER"},
    )
    assert bad_lvl.status_code == 400

    # Child challenge and asset assignment expires_at must never exceed parent contact expires_at
    soon_expiry = utc_now() + timedelta(hours=2)
    contact = db.session.get(AuthorisedContact, cid)
    contact.expires_at = soon_expiry
    db.session.commit()

    auth_client.post(
        f"/api/contacts/{cid}/assets",
        json={"asset_scope_mode": "ASSIGNED_ONLY", "assigned_assets": ["AST-001"], "access_level": "READ"},
    )
    assign_row = AssetAccessAssignment.query.filter_by(contact_id=cid).first()
    assert assign_row.expires_at <= soon_expiry

    request_channel_verification(contact, "PHONE", "admin@example.test", bypass_rate_limit=True)
    ch_row = ContactVerificationChallenge.query.filter_by(contact_id=cid).first()
    assert ch_row.expires_at <= soon_expiry
    assert ch_row.challenge_expires_at <= soon_expiry

    # VIEWER cannot access contacts directory, workbook validation summary, or global retention counts
    viewer = User(
        username="viewer_p52",
        email="viewer_p52@example.test",
        full_name="Viewer P52",
        role=UserRole.VIEWER.value,
        is_active=True,
        **stamp_retention_fields(),
    )
    viewer.set_password("ViewerPass!2026")
    db.session.add(viewer)
    db.session.commit()

    client = app.test_client()
    assert client.post("/login", data={"email": "viewer_p52@example.test", "password": "ViewerPass!2026"}).status_code == 302
    assert client.get("/contacts").status_code == 403
    assert client.get("/api/contacts").status_code == 403
    assert client.get(f"/api/workbooks/{wb.id}/validation").status_code == 403

    wb_status = client.get("/api/workbooks/status").get_json()
    assert wb_status["retention"]["retained_counts"] == {}
    assert wb_status["upload_history"] == []
    assert "validation_summary" not in wb_status["active_workbook"]

    ov = client.get("/api/dashboard/overview").get_json()
    assert ov["retention"]["retained_counts"] == {}
    assert "validation_summary" not in ov["active_workbook"]

