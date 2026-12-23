"""Integration tests for Prompt 7 — Domain Renewal Date Workflow, Approval, Cancellation & History."""

from __future__ import annotations

import datetime as dt
import uuid

import pytest

from app import create_app
from app.extensions import db
from app.models.access import AssetAccessAssignment
from app.models.asset import Asset
from app.models.audit import AuditLog
from app.models.pending import PendingStatus, PendingUpdate
from app.models.renewal import RenewalEvent, RenewalType
from app.models.user import User, UserRole
from app.models.workbook import Workbook, WorkbookState
from app.services.retention_service import purge_expired_data, stamp_retention_fields
from app.utils.time_utils import utc_now


@pytest.fixture
def app_ctx(tmp_path):
    db_file = tmp_path / "domain_renewal_test.sqlite3"
    app = create_app("testing")
    app.config.update(
        SQLALCHEMY_DATABASE_URI=f"sqlite:///{db_file}",
        TESTING=True,
        WTF_CSRF_ENABLED=False,
        SKIP_AUTO_PURGE_BEFORE_REQUEST=True,
    )
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


def _make_user(email: str, role: str) -> User:
    u = User(email=email, full_name=email.split("@")[0], role=role, is_active=True, **stamp_retention_fields())
    u.set_password("StrongTestPass!123")
    db.session.add(u)
    db.session.commit()
    return u


def _make_active_workbook_with_assets():
    wb = Workbook(
        id=str(uuid.uuid4()),
        original_filename="test.xlsx",
        stored_filename="test.xlsx",
        file_sha256="a" * 64,
        state=WorkbookState.ACTIVE_WORKBOOK_READY.value,
        is_active=True,
        **stamp_retention_fields(),
    )
    db.session.add(wb)
    db.session.flush()

    today = utc_now().date()
    root = Asset(
        asset_id="AST-ROOT-1",
        workbook_id=wb.id,
        organisation="Acme Corp",
        domain_or_subdomain="acme.example.test",
        asset_type="Root Domain",
        domain_registrar="ExampleRegistrar",
        original_domain_purchase_date=dt.date(2020, 1, 10),
        domain_purchase_date=dt.date(2020, 1, 10),
        domain_expiry_date=today + dt.timedelta(days=10),
        ssl_expiry_date=today + dt.timedelta(days=45),
        domain_verification_status="Verified",
        **stamp_retention_fields(),
    )
    db.session.add(root)
    db.session.flush()

    sub = Asset(
        asset_id="AST-SUB-1",
        workbook_id=wb.id,
        organisation="Acme Corp",
        domain_or_subdomain="portal.acme.example.test",
        asset_type="Subdomain",
        parent_domain_id=root.id,
        domain_expiry_date=today + dt.timedelta(days=10),
        ssl_expiry_date=today + dt.timedelta(days=20),
        **stamp_retention_fields(),
    )
    db.session.add(sub)
    db.session.commit()
    return wb, root, sub


def _login_as(client, user: User):
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user.id)
        sess["_fresh"] = True


def _grant_asset(user: User, asset_code: str):
    db.session.add(
        AssetAccessAssignment(
            user_id=user.id,
            asset_code=asset_code,
            access_level="SUBMIT",
            **stamp_retention_fields(),
        )
    )
    db.session.commit()


def test_submit_creates_pending_without_modifying_verified_expiry_or_history(app_ctx):
    verifier = _make_user("verifier@example.test", UserRole.VERIFIER.value)
    _, root, _ = _make_active_workbook_with_assets()
    _grant_asset(verifier, root.asset_id)
    orig_expiry = root.domain_expiry_date
    orig_ssl = root.ssl_expiry_date
    proposed = (orig_expiry + dt.timedelta(days=365)).isoformat()

    client = app_ctx.test_client()
    _login_as(client, verifier)
    resp = client.post(
        "/api/domain-renewals",
        json={
            "asset_id": root.asset_id,
            "proposed_expiry_date": proposed,
            "renewal_cost": "1499.50",
            "currency": "INR",
            "transaction_reference": "INV-9001",
            "mark_renewal_in_progress": True,
        },
    )
    assert resp.status_code == 201
    data = resp.get_json()
    assert data["pending"]["processing_status"] == PendingStatus.PENDING.value
    assert data["domain_status"]["status"] == "Renewal Progress"
    assert data["domain_status"]["urgency_warning"] is True

    db.session.refresh(root)
    assert root.domain_expiry_date == orig_expiry
    assert root.ssl_expiry_date == orig_ssl
    assert RenewalEvent.query.filter_by(asset_code=root.asset_id).count() == 0


def test_subdomain_requires_explicit_independent_registration_confirmation(app_ctx):
    admin = _make_user("admin@example.test", UserRole.ADMIN.value)
    _, _, sub = _make_active_workbook_with_assets()
    client = app_ctx.test_client()
    _login_as(client, admin)

    proposed = (sub.domain_expiry_date + dt.timedelta(days=365)).isoformat()
    r1 = client.post("/api/domain-renewals", json={"asset_id": sub.asset_id, "proposed_expiry_date": proposed})
    assert r1.status_code == 400
    assert r1.get_json()["code"] == "SUBDOMAIN_CONFIRMATION_REQUIRED"

    r2 = client.post(
        "/api/domain-renewals",
        json={"asset_id": sub.asset_id, "proposed_expiry_date": proposed, "confirm_independent_registration": True},
    )
    assert r2.status_code == 201


def test_approval_updates_domain_atomically_and_blocks_self_and_duplicate_approval(app_ctx):
    admin1 = _make_user("admin1@example.test", UserRole.ADMIN.value)
    admin2 = _make_user("admin2@example.test", UserRole.ADMIN.value)
    _, root, _ = _make_active_workbook_with_assets()
    orig_purchase = root.original_domain_purchase_date
    orig_expiry = root.domain_expiry_date
    orig_ssl = root.ssl_expiry_date
    proposed = orig_expiry + dt.timedelta(days=365)

    client = app_ctx.test_client()
    _login_as(client, admin1)
    submit_resp = client.post(
        "/api/domain-renewals",
        json={
            "asset_id": root.asset_id,
            "proposed_expiry_date": proposed.isoformat(),
            "domain_registrar": "NewRegistrar Ltd",
            "renewal_cost": "2500.00",
            "currency": "INR",
            "domain_auto_renew": "Enabled",
            "transaction_reference": "TXN-555",
        },
    )
    assert submit_resp.status_code == 201
    pending_id = submit_resp.get_json()["pending"]["id"]

    # Self-approval must fail
    self_resp = client.post(f"/api/domain-renewals/{pending_id}/approve")
    assert self_resp.status_code == 403
    assert self_resp.get_json()["code"] == "SELF_APPROVAL_FORBIDDEN"

    # Distinct reviewer approval succeeds
    _login_as(client, admin2)
    ok_resp = client.post(f"/api/domain-renewals/{pending_id}/approve")
    assert ok_resp.status_code == 200
    body = ok_resp.get_json()
    assert body["pending"]["processing_status"] == PendingStatus.APPROVED.value
    assert body["domain_status"]["status"] == "Active"

    db.session.refresh(root)
    assert root.domain_expiry_date == proposed
    assert root.original_domain_purchase_date == orig_purchase
    assert root.ssl_expiry_date == orig_ssl
    assert root.domain_registrar == "NewRegistrar Ltd"
    assert root.domain_auto_renew == "Enabled"
    assert root.domain_renewal_in_progress is False

    # Immutable domain-only renewal event linked to pending submission
    events = RenewalEvent.query.filter_by(pending_update_id=pending_id).all()
    assert len(events) == 1
    assert events[0].renewal_type == RenewalType.DOMAIN.value
    assert events[0].previous_expiry_date == orig_expiry
    assert events[0].new_expiry_date == proposed
    assert events[0].approved_by_email == admin2.email

    # Duplicate approval blocked
    dup_resp = client.post(f"/api/domain-renewals/{pending_id}/approve")
    assert dup_resp.status_code == 409


def test_stale_expiry_conflict_rejects_approval_without_overwriting(app_ctx):
    verifier = _make_user("v@example.test", UserRole.VERIFIER.value)
    admin = _make_user("a@example.test", UserRole.ADMIN.value)
    _, root, _ = _make_active_workbook_with_assets()
    _grant_asset(verifier, root.asset_id)

    client = app_ctx.test_client()
    _login_as(client, verifier)
    proposed = (root.domain_expiry_date + dt.timedelta(days=365)).isoformat()
    sr = client.post("/api/domain-renewals", json={"asset_id": root.asset_id, "proposed_expiry_date": proposed})
    pid = sr.get_json()["pending"]["id"]

    # Mutate verified expiry behind the scenes before reviewer approves
    newer_expiry = root.domain_expiry_date + dt.timedelta(days=730)
    root.domain_expiry_date = newer_expiry
    db.session.commit()

    _login_as(client, admin)
    resp = client.post(f"/api/domain-renewals/{pid}/approve")
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "STALE_EXPIRY_CONFLICT"

    db.session.refresh(root)
    assert root.domain_expiry_date == newer_expiry
    assert RenewalEvent.query.filter_by(pending_update_id=pid).count() == 0


def test_reject_and_cancel_preserve_expiry_and_block_approval(app_ctx):
    verifier = _make_user("v2@example.test", UserRole.VERIFIER.value)
    admin = _make_user("a2@example.test", UserRole.ADMIN.value)
    viewer = _make_user("vw@example.test", UserRole.VIEWER.value)
    _, root, _ = _make_active_workbook_with_assets()
    _grant_asset(verifier, root.asset_id)
    _grant_asset(viewer, root.asset_id)
    orig_expiry = root.domain_expiry_date
    proposed = (orig_expiry + dt.timedelta(days=365)).isoformat()

    client = app_ctx.test_client()
    # Viewer cannot submit
    _login_as(client, viewer)
    assert client.post("/api/domain-renewals", json={"asset_id": root.asset_id, "proposed_expiry_date": proposed}).status_code == 403

    # Submission 1 -> rejected
    _login_as(client, verifier)
    p1 = client.post("/api/domain-renewals", json={"asset_id": root.asset_id, "proposed_expiry_date": proposed}).get_json()["pending"]["id"]
    p2 = client.post("/api/domain-renewals", json={"asset_id": root.asset_id, "proposed_expiry_date": proposed}).get_json()["pending"]["id"]

    _login_as(client, admin)
    assert client.post(f"/api/domain-renewals/{p1}/reject", json={"reason": ""}).status_code == 400
    assert client.post(f"/api/domain-renewals/{p1}/reject", json={"reason": "Invoice mismatch"}).status_code == 200
    assert client.post(f"/api/domain-renewals/{p1}/approve").status_code == 409

    # Submission 2 -> cancelled by submitter
    _login_as(client, verifier)
    assert client.post(f"/api/domain-renewals/{p2}/cancel", json={"reason": "Superseded"}).status_code == 200
    _login_as(client, admin)
    assert client.post(f"/api/domain-renewals/{p2}/approve").status_code == 409

    db.session.refresh(root)
    assert root.domain_expiry_date == orig_expiry
    assert db.session.get(PendingUpdate, p1).processing_status == PendingStatus.REJECTED.value
    assert db.session.get(PendingUpdate, p2).processing_status == PendingStatus.CANCELLED.value
    assert RenewalEvent.query.filter_by(asset_code=root.asset_id).count() == 0
    assert AuditLog.query.filter(AuditLog.action.in_(["DOMAIN_RENEWAL_REJECTED", "DOMAIN_RENEWAL_CANCELLED"])).count() == 2


def test_ten_day_retention_purges_expired_pending_and_renewal_history(app_ctx):
    verifier = _make_user("v3@example.test", UserRole.VERIFIER.value)
    admin = _make_user("a3@example.test", UserRole.ADMIN.value)
    _, root, _ = _make_active_workbook_with_assets()
    _grant_asset(verifier, root.asset_id)

    client = app_ctx.test_client()
    _login_as(client, verifier)
    proposed = (root.domain_expiry_date + dt.timedelta(days=365)).isoformat()
    pid = client.post("/api/domain-renewals", json={"asset_id": root.asset_id, "proposed_expiry_date": proposed}).get_json()["pending"]["id"]

    _login_as(client, admin)
    assert client.post(f"/api/domain-renewals/{pid}/approve").status_code == 200

    past = utc_now() - dt.timedelta(days=1)
    pending = db.session.get(PendingUpdate, pid)
    event = RenewalEvent.query.filter_by(pending_update_id=pid).first()
    pending.expires_at = past
    event.expires_at = past
    db.session.commit()

    purge_expired_data()
    assert db.session.get(PendingUpdate, pid) is None
    assert RenewalEvent.query.filter_by(related_update_code=pending.update_id).first() is None


def test_rejecting_only_open_renewal_clears_renewal_progress_and_preserves_ssl(app_ctx):
    verifier = _make_user("v_rp1@example.test", UserRole.VERIFIER.value)
    admin = _make_user("a_rp1@example.test", UserRole.ADMIN.value)
    _, root, _ = _make_active_workbook_with_assets()
    _grant_asset(verifier, root.asset_id)
    orig_expiry = root.domain_expiry_date
    orig_ssl = root.ssl_expiry_date
    proposed = (orig_expiry + dt.timedelta(days=365)).isoformat()

    client = app_ctx.test_client()
    _login_as(client, verifier)
    submit_resp = client.post(
        "/api/domain-renewals",
        json={"asset_id": root.asset_id, "proposed_expiry_date": proposed, "mark_renewal_in_progress": True},
    )
    assert submit_resp.status_code == 201
    pid = submit_resp.get_json()["pending"]["id"]

    db.session.refresh(root)
    assert root.domain_renewal_in_progress is True

    _login_as(client, admin)
    rej_resp = client.post(f"/api/domain-renewals/{pid}/reject", json={"reason": "Invalid registrar receipt"})
    assert rej_resp.status_code == 200
    body = rej_resp.get_json()
    assert body["pending"]["processing_status"] == PendingStatus.REJECTED.value
    assert body["domain_status"]["status"] == "Renewal Upcoming"
    assert body["domain_status"]["urgency_warning"] is True

    db.session.refresh(root)
    assert root.domain_renewal_in_progress is False
    assert root.domain_expiry_date == orig_expiry
    assert root.ssl_expiry_date == orig_ssl
    assert RenewalEvent.query.filter_by(asset_code=root.asset_id).count() == 0

    # Rejected submission cannot subsequently be approved
    assert client.post(f"/api/domain-renewals/{pid}/approve").status_code == 409


def test_rejecting_one_of_multiple_open_renewals_retains_progress_until_final_closed(app_ctx):
    verifier = _make_user("v_rp2@example.test", UserRole.VERIFIER.value)
    admin = _make_user("a_rp2@example.test", UserRole.ADMIN.value)
    _, root, _ = _make_active_workbook_with_assets()
    _grant_asset(verifier, root.asset_id)
    proposed = (root.domain_expiry_date + dt.timedelta(days=365)).isoformat()

    client = app_ctx.test_client()
    _login_as(client, verifier)
    p1 = client.post(
        "/api/domain-renewals",
        json={"asset_id": root.asset_id, "proposed_expiry_date": proposed, "mark_renewal_in_progress": True},
    ).get_json()["pending"]["id"]
    p2 = client.post(
        "/api/domain-renewals",
        json={"asset_id": root.asset_id, "proposed_expiry_date": proposed, "mark_renewal_in_progress": True},
    ).get_json()["pending"]["id"]

    # Reject first submission: second is still open -> Renewal Progress MUST remain
    _login_as(client, admin)
    r1 = client.post(f"/api/domain-renewals/{p1}/reject", json={"reason": "Duplicate invoice"})
    assert r1.status_code == 200
    assert r1.get_json()["domain_status"]["status"] == "Renewal Progress"
    db.session.refresh(root)
    assert root.domain_renewal_in_progress is True

    # Cancel final open submission -> Renewal Progress MUST clear
    _login_as(client, verifier)
    c2 = client.post(f"/api/domain-renewals/{p2}/cancel", json={"reason": "Withdrawn"})
    assert c2.status_code == 200
    assert c2.get_json()["domain_status"]["status"] == "Renewal Upcoming"
    db.session.refresh(root)
    assert root.domain_renewal_in_progress is False


def test_reviewer_permission_matrix_and_asset_access_enforced(app_ctx):
    verifier = _make_user("v_perm@example.test", UserRole.VERIFIER.value)
    viewer = _make_user("vw_perm@example.test", UserRole.VIEWER.value)
    admin = _make_user("a_perm@example.test", UserRole.ADMIN.value)
    _, root, _ = _make_active_workbook_with_assets()
    _grant_asset(verifier, root.asset_id)
    proposed = (root.domain_expiry_date + dt.timedelta(days=365)).isoformat()

    client = app_ctx.test_client()
    # Verifier can submit assigned asset
    _login_as(client, verifier)
    pid = client.post(
        "/api/domain-renewals",
        json={"asset_id": root.asset_id, "proposed_expiry_date": proposed},
    ).get_json()["pending"]["id"]

    # Verifier lacks PERM_APPROVE_UPDATES -> 403 on approve, reject, and /api/pending/<id>/action
    assert client.post(f"/api/domain-renewals/{pid}/approve").status_code == 403
    assert client.post(f"/api/domain-renewals/{pid}/reject", json={"reason": "Not allowed"}).status_code == 403
    assert client.post(f"/api/pending/{pid}/action", json={"action": "APPROVE"}).status_code == 403
    assert client.post(f"/api/pending/{pid}/action", json={"action": "REJECT", "reason": "No"}).status_code == 403

    # Viewer lacks PERM_APPROVE_UPDATES -> 403
    _login_as(client, viewer)
    assert client.post(f"/api/domain-renewals/{pid}/approve").status_code == 403
    assert client.post(f"/api/domain-renewals/{pid}/reject", json={"reason": "Not allowed"}).status_code == 403

    # Unassigned verifier cannot submit or cancel another asset's renewal
    other_verifier = _make_user("v_unassigned@example.test", UserRole.VERIFIER.value)
    _login_as(client, other_verifier)
    assert client.post("/api/domain-renewals", json={"asset_id": root.asset_id, "proposed_expiry_date": proposed}).status_code == 403
    assert client.post(f"/api/domain-renewals/{pid}/cancel", json={"reason": "Unauthorized"}).status_code == 403

    # Authorised ADMIN reviewer can approve
    _login_as(client, admin)
    assert client.post(f"/api/domain-renewals/{pid}/approve").status_code == 200


def test_reject_endpoint_blocks_non_domain_pending_update(app_ctx):
    admin = _make_user("a_type@example.test", UserRole.ADMIN.value)
    wb, root, _ = _make_active_workbook_with_assets()
    ssl_pending = PendingUpdate(
        update_id="UPD-SSL-ONLY",
        workbook_id=wb.id,
        asset_id=root.id,
        target_asset_code=root.asset_id,
        update_type=RenewalType.SSL.value,
        field_name="ssl_expiry_date",
        proposed_value=(root.ssl_expiry_date + dt.timedelta(days=90)).isoformat(),
        processing_status=PendingStatus.PENDING.value,
        **stamp_retention_fields(),
    )
    db.session.add(ssl_pending)
    db.session.commit()

    client = app_ctx.test_client()
    _login_as(client, admin)
    resp = client.post(f"/api/domain-renewals/{ssl_pending.id}/reject", json={"reason": "Wrong endpoint"})
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "WRONG_UPDATE_TYPE"
    assert db.session.get(PendingUpdate, ssl_pending.id).processing_status == PendingStatus.PENDING.value


def test_sequential_reject_then_approve_race_keeps_consistent_state(app_ctx):
    verifier = _make_user("v_race@example.test", UserRole.VERIFIER.value)
    admin = _make_user("a_race@example.test", UserRole.ADMIN.value)
    _, root, _ = _make_active_workbook_with_assets()
    _grant_asset(verifier, root.asset_id)
    orig_expiry = root.domain_expiry_date
    proposed = (orig_expiry + dt.timedelta(days=365)).isoformat()

    client = app_ctx.test_client()
    _login_as(client, verifier)
    pid = client.post(
        "/api/domain-renewals",
        json={"asset_id": root.asset_id, "proposed_expiry_date": proposed, "mark_renewal_in_progress": True},
    ).get_json()["pending"]["id"]

    _login_as(client, admin)
    # First terminal transition wins; second is rejected with 409
    r_rej = client.post(f"/api/domain-renewals/{pid}/reject", json={"reason": "Rejected first"})
    r_app = client.post(f"/api/domain-renewals/{pid}/approve")
    assert r_rej.status_code == 200
    assert r_app.status_code == 409
    db.session.refresh(root)
    assert root.domain_expiry_date == orig_expiry
    assert root.domain_renewal_in_progress is False
    assert RenewalEvent.query.filter_by(pending_update_id=pid).count() == 0

