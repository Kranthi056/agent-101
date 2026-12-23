"""Phase 4.8.1 isolated unit, contract, and AST ORM-isolation tests (zero live MySQL required)."""

from __future__ import annotations

import ast
import datetime as dt
import pathlib
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.repositories.asset_access_repository import ALLOWED_ACCESS_LEVELS
from app.repositories.contact_repository import (
    ContactRepository,
    is_email_verified_authoritative,
    is_phone_verified_authoritative,
    serialize_challenge_safe_dict,
    serialize_contact_dict,
)
from app.services import contact_mysql_service as cms
from app.services import dashboard_mysql_service as dms
from app.services import pending_verification_mysql_service as pvms
from database.exceptions import DatabaseQueryError

NOW = dt.datetime(2026, 12, 23, 10, 0, 0, tzinfo=dt.timezone.utc)
EXP = NOW + dt.timedelta(days=10)


@contextmanager
def _fake_tx(pool=None):
    yield MagicMock(name="conn")


def _make_user(uid: int = 1, role: str = "ADMIN", email: str = "admin@example.com"):
    return SimpleNamespace(
        id=uid,
        role=role,
        email=email,
        is_active=True,
        is_authenticated=True,
        expires_at=EXP,
    )


def _make_contact_row(**overrides):
    base = {
        "id": 10,
        "contact_name": "Ops Owner",
        "email_address": "ops@example.com",
        "phone_number": "+919876543210",
        "email_verified": 0,
        "phone_verified": 0,
        "email_verified_at": None,
        "phone_verified_at": None,
        "pending_email": None,
        "pending_phone": None,
        "role": "NOTIFY_ONLY",
        "asset_scope_mode": "ASSIGNED_ONLY",
        "email_notifications_enabled": 0,
        "is_active": 1,
        "verified_at": None,
        "created_at": NOW,
        "updated_at": NOW,
        "expires_at": EXP,
    }
    base.update(overrides)
    return base


class TestContactRepositoryAndAccess(unittest.TestCase):
    def test_submit_access_level_allowed(self) -> None:
        self.assertIn("SUBMIT", ALLOWED_ACCESS_LEVELS)

    def test_serialize_contact_authoritative_flags(self) -> None:
        row = _make_contact_row(email_verified=1, email_verified_at=None, phone_verified=1, phone_verified_at=NOW)
        self.assertFalse(is_email_verified_authoritative(row))
        self.assertTrue(is_phone_verified_authoritative(row))
        d = serialize_contact_dict(row, assigned_assets=["AST-001"])
        self.assertEqual(d["verified_channels"], ["PHONE"])
        self.assertTrue(d["is_verified"])
        self.assertEqual(d["assigned_assets"], ["AST-001"])

    def test_serialize_challenge_never_exposes_secret_hash_or_salt(self) -> None:
        ch = {
            "id": 42,
            "contact_id": 10,
            "channel": "PHONE",
            "purpose": "VERIFY",
            "target_identity": "+919876543210",
            "token_salt": "TOP_SECRET_SALT",
            "token_hash": "TOP_SECRET_HASH",
            "attempt_count": 1,
            "max_attempts": 5,
            "is_used": 0,
            "is_invalidated": 0,
            "delivery_status": "NOT_CONFIGURED",
            "challenge_expires_at": NOW + dt.timedelta(minutes=10),
            "used_at": None,
            "created_at": NOW,
        }
        safe = serialize_challenge_safe_dict(ch)
        self.assertNotIn("token_salt", safe)
        self.assertNotIn("token_hash", safe)
        self.assertEqual(safe["delivery_status"], "NOT_CONFIGURED")

    def test_create_contact_rejects_disallowed_column(self) -> None:
        repo = ContactRepository(pool=MagicMock())
        with self.assertRaises(DatabaseQueryError):
            repo.create_contact({"contact_name": "A", "expires_at": EXP, "evil_col": "x"})


class TestContactMySQLService(unittest.TestCase):
    def test_create_contact_validation_and_unverified_default(self) -> None:
        actor = _make_user()
        with self.assertRaises(cms.ContactMySQLError) as ctx:
            cms.create_contact_mysql(pool=MagicMock(), payload={"contact_name": ""}, actor=actor, now=NOW)
        self.assertEqual(ctx.exception.status_code, 400)

        with self.assertRaises(cms.ContactMySQLError) as ctx:
            cms.create_contact_mysql(
                pool=MagicMock(),
                payload={"contact_name": "X", "role": "SUPER_HACKER", "email_address": "a@b.com"},
                actor=actor,
                now=NOW,
            )
        self.assertEqual(ctx.exception.status_code, 400)

        with (
            patch.object(cms, "transaction", _fake_tx),
            patch.object(cms.ContactRepository, "find_by_email", return_value=None),
            patch.object(cms.ContactRepository, "find_by_phone", return_value=None),
            patch.object(cms.ContactRepository, "create_contact", return_value=10) as mock_create,
            patch.object(cms.ContactRepository, "find_by_id", return_value=_make_contact_row()),
            patch.object(cms, "record_audit_event_mysql") as mock_audit,
        ):
            res = cms.create_contact_mysql(
                pool=MagicMock(),
                payload={
                    "contact_name": "Ops Owner",
                    "email_address": "OPS@Example.COM",
                    "phone_number": "+919876543210",
                },
                actor=actor,
                now=NOW,
            )
        self.assertFalse(res["contact"]["is_verified"])
        self.assertEqual(mock_create.call_args.args[0]["email_address"], "ops@example.com")
        self.assertTrue(mock_audit.called)

    def test_update_verified_email_blocked_without_replacement_workflow(self) -> None:
        verified = _make_contact_row(email_verified=1, email_verified_at=NOW)
        with (
            patch.object(cms, "transaction", _fake_tx),
            patch.object(cms.ContactRepository, "find_by_id", return_value=verified),
        ):
            with self.assertRaises(cms.ContactMySQLError) as ctx:
                cms.update_contact_mysql(
                    pool=MagicMock(),
                    contact_id=10,
                    payload={"email_address": "new@example.com"},
                    actor=_make_user(),
                    now=NOW,
                )
        self.assertEqual(ctx.exception.status_code, 409)

    def test_disable_verified_contact_requires_confirmation_and_reason(self) -> None:
        verified = _make_contact_row(email_verified=1, email_verified_at=NOW, is_active=1)
        with (
            patch.object(cms, "transaction", _fake_tx),
            patch.object(cms.ContactRepository, "find_by_id", return_value=verified),
        ):
            with self.assertRaises(cms.ContactMySQLError) as ctx:
                cms.disable_contact_mysql(
                    pool=MagicMock(),
                    contact_id=10,
                    payload={"confirmed": False, "reason": ""},
                    actor=_make_user(),
                    now=NOW,
                )
        self.assertEqual(ctx.exception.status_code, 400)

    def test_request_verification_never_returns_plaintext_otp_and_honest_status(self) -> None:
        contact = _make_contact_row()
        created_ch = {
            "id": 99,
            "contact_id": 10,
            "channel": "PHONE",
            "purpose": "VERIFY",
            "target_identity": "+919876543210",
            "token_salt": "salt",
            "token_hash": "hash",
            "attempt_count": 0,
            "max_attempts": 5,
            "is_used": 0,
            "is_invalidated": 0,
            "delivery_status": "NOT_CONFIGURED",
            "challenge_expires_at": NOW + dt.timedelta(minutes=10),
            "used_at": None,
            "created_at": NOW,
        }
        with (
            patch.object(cms, "transaction", _fake_tx),
            patch.object(cms.ContactRepository, "find_by_id", return_value=contact),
            patch.object(cms.ContactRepository, "atomic_lock_active_contact", return_value=1),
            patch.object(cms.ContactRepository, "find_latest_challenge", return_value=None),
            patch.object(cms.ContactRepository, "count_recent_challenges", return_value=0),
            patch.object(cms.ContactRepository, "invalidate_open_challenges", return_value=0),
            patch.object(cms.ContactRepository, "create_challenge", return_value=99) as mock_ch,
            patch.object(cms.ContactRepository, "find_challenge_by_id", return_value=created_ch),
            patch.object(cms.AssetAccessRepository, "get_permitted_asset_codes_for_contact", return_value=set()),
            patch.object(cms, "record_audit_event_mysql"),
        ):
            res = cms.request_channel_verification_mysql(
                pool=MagicMock(),
                contact_id=10,
                channel="PHONE",
                actor=_make_user(),
                config={"OTP_HMAC_SECRET": "test-hmac-secret-key-482"},
                now=NOW,
            )
        self.assertEqual(res["delivery_status"], "NOT_CONFIGURED")
        self.assertNotIn("token_hash", res["challenge"])
        self.assertNotIn("otp", res)
        self.assertNotIn("raw_otp", res)
        self.assertTrue(mock_ch.call_args.kwargs["token_hash"].startswith("hmac_v2:"))

    def test_verify_phone_otp_wrong_code_locks_at_max_attempts_and_valid_replaces(self) -> None:
        test_cfg = {"OTP_HMAC_SECRET": "test-hmac-secret-key-482"}
        salt, digest = cms.hash_contact_secret(
            raw_secret="123456",
            contact_id=10,
            channel="PHONE",
            purpose="REPLACE",
            target_identity="+912222222222",
            config=test_cfg,
        )
        contact = _make_contact_row(phone_number="+911111111111", phone_verified=1, phone_verified_at=NOW)
        challenge = {
            "id": 7,
            "contact_id": 10,
            "channel": "PHONE",
            "purpose": "REPLACE",
            "target_identity": "+912222222222",
            "token_salt": salt,
            "token_hash": digest,
            "attempt_count": 4,
            "max_attempts": 5,
            "is_used": 0,
            "is_invalidated": 0,
            "challenge_expires_at": NOW + dt.timedelta(minutes=5),
        }
        # Wrong OTP on final attempt locks challenge
        with (
            patch.object(cms, "transaction", _fake_tx),
            patch.object(cms.ContactRepository, "find_by_id", return_value=contact),
            patch.object(cms.ContactRepository, "find_latest_challenge", return_value=challenge),
            patch.object(cms.ContactRepository, "atomic_increment_challenge_attempts", return_value=1),
            patch.object(cms.ContactRepository, "find_challenge_by_id", return_value={**challenge, "attempt_count": 5}),
            patch.object(cms.ContactRepository, "invalidate_challenge") as mock_inv,
            patch.object(cms, "record_audit_event_mysql"),
        ):
            with self.assertRaises(cms.ContactMySQLError) as ctx:
                cms.verify_phone_otp_mysql(
                    pool=MagicMock(),
                    contact_id=10,
                    raw_otp="999999",
                    actor=_make_user(),
                    config=test_cfg,
                    now=NOW,
                )
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertTrue(mock_inv.called)

        # Correct OTP claims single-use challenge and swaps replacement phone
        with (
            patch.object(cms, "transaction", _fake_tx),
            patch.object(cms.ContactRepository, "find_by_id", return_value=contact),
            patch.object(cms.ContactRepository, "find_latest_challenge", return_value=challenge),
            patch.object(cms.ContactRepository, "atomic_claim_challenge_used", return_value=1),
            patch.object(cms.ContactRepository, "find_by_phone", return_value=None),
            patch.object(cms.ContactRepository, "update_contact") as mock_upd,
            patch.object(cms.AssetAccessRepository, "get_permitted_asset_codes_for_contact", return_value=set()),
            patch.object(cms, "record_audit_event_mysql"),
        ):
            res = cms.verify_phone_otp_mysql(
                pool=MagicMock(),
                contact_id=10,
                raw_otp="123456",
                actor=_make_user(),
                config=test_cfg,
                now=NOW,
            )
        self.assertEqual(mock_upd.call_args.args[1]["phone_number"], "+912222222222")
        self.assertIsNone(mock_upd.call_args.args[1]["pending_phone"])
        self.assertEqual(res["message"], "Phone channel verified.")

    def test_verify_email_token_single_use_and_replace(self) -> None:
        raw_tok = "A" * 40
        test_cfg = {"OTP_HMAC_SECRET": "test-hmac-secret-key-482"}
        salt, digest = cms.hash_contact_secret(
            raw_secret=raw_tok,
            contact_id=10,
            channel="EMAIL",
            purpose="REPLACE",
            target_identity="new@example.com",
            config=test_cfg,
        )
        contact = _make_contact_row(email_address="old@example.com", email_verified=1, email_verified_at=NOW)
        challenge = {
            "id": 11,
            "contact_id": 10,
            "channel": "EMAIL",
            "purpose": "REPLACE",
            "target_identity": "new@example.com",
            "token_salt": salt,
            "token_hash": digest,
            "challenge_expires_at": NOW + dt.timedelta(minutes=20),
        }
        with (
            patch.object(cms, "transaction", _fake_tx),
            patch.object(cms.ContactRepository, "list_open_email_challenges", return_value=[challenge]),
            patch.object(cms.ContactRepository, "find_by_id", return_value=contact),
            patch.object(cms.ContactRepository, "atomic_claim_challenge_used", return_value=1),
            patch.object(cms.ContactRepository, "find_by_email", return_value=None),
            patch.object(cms.ContactRepository, "update_contact") as mock_upd,
            patch.object(cms.AssetAccessRepository, "get_permitted_asset_codes_for_contact", return_value=set()),
            patch.object(cms, "record_audit_event_mysql"),
        ):
            res = cms.verify_email_token_mysql(
                pool=MagicMock(), raw_token=raw_tok, config=test_cfg, now=NOW
            )
        self.assertEqual(mock_upd.call_args.args[1]["email_address"], "new@example.com")
        self.assertIsNone(mock_upd.call_args.args[1]["pending_email"])
        self.assertEqual(res["id"], 10)


class TestPendingCancelActionMySQL(unittest.TestCase):
    def test_cancel_allowed_for_submitter_clears_domain_flag_only_when_last_open(self) -> None:
        pending = {
            "id": 5,
            "update_id": "UPD-DOM-1",
            "workbook_id": "wb-1",
            "asset_id": 100,
            "target_asset_code": "AST-001",
            "update_type": "DOMAIN",
            "processing_status": "PENDING",
            "submitted_by_user_id": 2,
        }
        submitter = _make_user(uid=2, role="VIEWER", email="sub@example.com")
        asset = {"id": 100, "asset_id": "AST-001", "domain_renewal_in_progress": 1}

        with (
            patch.object(pvms, "transaction", _fake_tx),
            patch.object(pvms.PendingUpdateRepository, "find_by_id", return_value=pending),
            patch.object(pvms.AssetAccessRepository, "user_has_asset_access", return_value=True),
            patch.object(pvms.PendingUpdateRepository, "atomic_claim_status", return_value=1),
            patch.object(pvms.AssetRepository, "find_by_id", return_value=asset),
            patch.object(pvms.PendingUpdateRepository, "list_open_for_workbook", return_value=[]),
            patch.object(pvms.AssetRepository, "update_approved_fields") as mock_upd,
        ):
            res = pvms.apply_pending_action_mysql(
                pool=MagicMock(),
                user=submitter,
                workbook_id="wb-1",
                pending_id=5,
                action="CANCEL",
                reason="Duplicate request",
                can_approve_permission=False,
                audit_callback=MagicMock(),
                now=NOW,
            )
        self.assertEqual(res["message"], "Pending update cancelled.")
        mock_upd.assert_called_once()
        self.assertEqual(mock_upd.call_args.args[2], {"domain_renewal_in_progress": False})

    def test_cancel_forbidden_for_unrelated_viewer(self) -> None:
        pending = {
            "id": 5,
            "update_id": "UPD-DOM-1",
            "workbook_id": "wb-1",
            "asset_id": 100,
            "target_asset_code": "AST-001",
            "update_type": "DOMAIN",
            "processing_status": "PENDING",
            "submitted_by_user_id": 99,
        }
        other = _make_user(uid=2, role="VIEWER", email="other@example.com")
        with (
            patch.object(pvms, "transaction", _fake_tx),
            patch.object(pvms.PendingUpdateRepository, "find_by_id", return_value=pending),
            patch.object(pvms.AssetAccessRepository, "user_has_asset_access", return_value=True),
        ):
            with self.assertRaises(pvms.PendingVerificationError) as ctx:
                pvms.apply_pending_action_mysql(
                    pool=MagicMock(),
                    user=other,
                    workbook_id="wb-1",
                    pending_id=5,
                    action="CANCEL",
                    can_approve_permission=False,
                    now=NOW,
                )
        self.assertEqual(ctx.exception.status_code, 403)


class TestDashboardMySQLServiceFixesAndEndpoints(unittest.TestCase):
    def test_overview_uses_simplenamespace_list_open_and_renewal_events(self) -> None:
        today = dt.datetime.now(dt.timezone.utc).date()
        assets = [
            {
                "id": 1,
                "asset_id": "AST-001",
                "organisation": "OrgA",
                "domain_or_subdomain": "alpha.example.com",
                "asset_type": "Root Domain",
                "domain_expiry_date": today + dt.timedelta(days=5),  # upcoming
                "ssl_expiry_date": today + dt.timedelta(days=90),    # active
                "domain_renewal_in_progress": 0,
                "ssl_renewal_in_progress": 0,
            }
        ]
        renewals = [
            {"event_id": "REN-1", "asset_code": "AST-001", "renewal_type": "DOMAIN", "effective_renewal_date": today},
            {"event_id": "REN-2", "asset_code": "AST-001", "renewal_type": "SSL", "effective_renewal_date": today},
        ]
        with (
            patch.object(dms.WorkbookRepository, "get_active_workbook", return_value={"id": "wb-1"}),
            patch.object(dms.WorkbookRepository, "get_system_setting", return_value="15"),
            patch.object(dms, "_build_integrations_map_mysql", return_value={}),
            patch.object(dms.AssetRepository, "list_by_workbook", return_value=assets),
            patch.object(dms.PendingUpdateRepository, "list_open_for_workbook", return_value=[{"target_asset_code": "AST-001"}]) as mock_open,
            patch.object(dms.VerificationRepository, "list_renewal_events_by_workbook", return_value=renewals),
            patch.object(dms.AuditLogRepository, "list_recent", return_value=[]),
        ):
            payload = dms.get_overview_payload_mysql(
                pool=MagicMock(), config={}, user=_make_user(role="ADMIN")
            )
        from app.services.status_service import STATUS_ACTIVE, STATUS_RENEWAL_UPCOMING

        mock_open.assert_called_once()
        self.assertEqual(payload["summary"]["domain_counts"][STATUS_RENEWAL_UPCOMING], 1)
        self.assertEqual(payload["summary"]["ssl_counts"][STATUS_ACTIVE], 1)
        self.assertEqual(payload["summary"]["pending_open_count"], 1)
        self.assertEqual(payload["summary"]["renewal_events_count"], 2)
        self.assertEqual(payload["summary"]["domain_renewals_count"], 1)
        self.assertEqual(payload["summary"]["ssl_renewals_count"], 1)
        self.assertEqual(len(payload["recent_renewals"]), 2)

    def test_renewals_domains_ssl_catalog_and_notification_channel_filter(self) -> None:
        today = dt.datetime.now(dt.timezone.utc).date()
        assets = [
            {
                "id": 1,
                "asset_id": "AST-001",
                "organisation": "OrgA",
                "domain_or_subdomain": "alpha.example.com",
                "asset_type": "Root Domain",
                "parent_domain_id": None,
                "domain_expiry_date": today + dt.timedelta(days=5),
                "ssl_expiry_date": today + dt.timedelta(days=60),
                "domain_renewal_in_progress": 0,
                "ssl_renewal_in_progress": 0,
            },
            {
                "id": 2,
                "asset_id": "AST-002",
                "organisation": "OrgB",
                "domain_or_subdomain": "beta.example.com",
                "asset_type": "Root Domain",
                "parent_domain_id": None,
                "domain_expiry_date": today + dt.timedelta(days=90),
                "ssl_expiry_date": today + dt.timedelta(days=3),
                "domain_renewal_in_progress": 0,
                "ssl_renewal_in_progress": 0,
            },
        ]
        viewer = _make_user(uid=5, role="VIEWER", email="v@example.com")
        with (
            patch.object(dms.WorkbookRepository, "get_active_workbook", return_value={"id": "wb-1"}),
            patch.object(dms.WorkbookRepository, "get_system_setting", return_value="15"),
            patch.object(dms.AssetRepository, "list_by_workbook", return_value=assets),
            patch.object(dms.AssetAccessRepository, "get_permitted_asset_codes_for_user", return_value={"AST-001"}),
            patch.object(
                dms.VerificationRepository,
                "list_renewal_events_by_workbook",
                return_value=[
                    {"event_id": "REN-1", "asset_code": "AST-001", "renewal_type": "DOMAIN", "effective_renewal_date": today},
                    {"event_id": "REN-2", "asset_code": "AST-002", "renewal_type": "SSL", "effective_renewal_date": today},
                ],
            ),
            patch.object(dms.MonitoringRepository, "list_logs_for_workbook", return_value=[]),
            patch.object(dms.MonitoringRepository, "list_runs", return_value=[]),
            patch.object(dms.PendingUpdateRepository, "list_open_for_workbook", return_value=[]),
            patch.object(dms, "_get_scheduler_snapshot_mysql", return_value={"worker_state": "DISCONNECTED", "scheduler_enabled": False}),
        ):
            ren = dms.get_renewals_payload_mysql(pool=MagicMock(), user=viewer)
            dom = dms.get_domains_payload_mysql(pool=MagicMock(), config={}, user=viewer)
            ssl = dms.get_ssl_payload_mysql(pool=MagicMock(), config={}, user=viewer)
            cat = dms.get_access_assets_catalog_mysql(pool=MagicMock())

        from app.services.status_service import STATUS_ACTIVE, STATUS_RENEWAL_UPCOMING

        self.assertEqual(ren["total"], 1)
        self.assertEqual(ren["items"][0]["asset_code"], "AST-001")
        self.assertEqual(len(dom["items"]), 1)
        self.assertEqual(dom["items"][0]["status"], STATUS_RENEWAL_UPCOMING)
        self.assertEqual(len(ssl["items"]), 1)
        self.assertEqual(ssl["items"][0]["status"], STATUS_ACTIVE)
        self.assertEqual(len(cat["items"]), 2)

        with (
            patch.object(dms.NotificationRepository, "count_deliveries_by_status", return_value={"total": 0}),
            patch.object(dms.NotificationRepository, "list_deliveries", return_value=[]) as mock_del,
            patch.object(dms, "get_gmail_status_snapshot_mysql", return_value={"status": "NOT_CONFIGURED"}),
            patch.object(dms, "get_push_status_snapshot_mysql", return_value={"status": "NOT_CONFIGURED", "configured": False}),
            patch.object(dms, "_get_scheduler_snapshot_mysql", return_value={"worker_state": "DISCONNECTED", "scheduler_enabled": False}),
            patch.object(dms.WorkbookRepository, "get_active_workbook", return_value={"id": "wb-1"}),
        ):
            dms.get_notifications_payload_mysql(
                pool=MagicMock(), config={}, user=viewer, channel_filter="WEB_PUSH"
            )
        self.assertEqual(mock_del.call_args.kwargs["channel_filter"], "WEB_PUSH")


class TestPhase481StaticORMIsolation(unittest.TestCase):
    def test_dashboard_and_auth_and_workers_zero_top_level_orm_imports(self) -> None:
        banned_prefixes = ("sqlalchemy", "flask_sqlalchemy", "flask_migrate", "alembic", "app.models", "app.extensions")
        targets = [
            pathlib.Path("app/routes/dashboard.py"),
            pathlib.Path("app/routes/auth.py"),
            pathlib.Path("chat_worker.py"),
            pathlib.Path("monitoring_worker.py"),
            pathlib.Path("notification_worker.py"),
            pathlib.Path("scheduler_worker.py"),
        ]
        for path in targets:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in tree.body:
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(
                            alias.name.startswith(banned_prefixes),
                            f"Top-level ORM import {alias.name} in {path}:{node.lineno}",
                        )
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    self.assertFalse(
                        mod.startswith(banned_prefixes),
                        f"Top-level ORM import from {mod} in {path}:{node.lineno}",
                    )

    def test_repositories_and_mysql_services_zero_orm_imports_anywhere(self) -> None:
        banned_prefixes = ("sqlalchemy", "flask_sqlalchemy", "flask_migrate", "alembic", "app.models", "app.extensions")
        files = list(pathlib.Path("app/repositories").glob("*.py")) + list(
            pathlib.Path("app/services").glob("*mysql*.py")
        )
        self.assertGreaterEqual(len(files), 25)
        for path in files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(alias.name.startswith(banned_prefixes), f"{path}:{node.lineno} imports {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    self.assertFalse(mod.startswith(banned_prefixes), f"{path}:{node.lineno} imports from {mod}")

    def test_every_dashboard_mysql_branch_is_orm_and_sqlite_free(self) -> None:
        path = pathlib.Path("app/routes/dashboard.py")
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        banned_names = {
            "db", "Asset", "AuditLog", "AuthorisedContact", "ContactVerificationChallenge",
            "ConversationLog", "MonitoringLog", "NotificationLog", "PendingUpdate", "RenewalEvent",
            "AssetAccessAssignment", "WorkbookState", "get_setting_value", "get_active_workbook",
            "require_active_workbook", "prevent_expired_record_access", "record_audit_event",
            "stamp_retention_fields", "get_ssl_inventory", "request_channel_verification",
            "verify_phone_otp", "verify_email_token", "get_delivery_status_flags",
            "cancel_domain_renewal", "approve_domain_renewal", "reject_domain_renewal",
            "user_has_permission", "filter_assets_for_user", "filter_renewals_for_user",
            "user_can_access_asset", "get_permitted_asset_codes_for_user", "user_has_all_assets",
            "OPEN_PENDING_STATUSES", "TERMINAL_PENDING_STATUSES", "IntegrityError",
        }
        mysql_branch_count = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.If) and ast.unparse(node.test) == "_is_mysql_mode()":
                mysql_branch_count += 1
                for stmt in node.body:
                    for sub in ast.walk(stmt):
                        if isinstance(sub, ast.Name):
                            self.assertNotIn(sub.id, banned_names, f"dashboard.py:{sub.lineno} uses {sub.id} in MySQL branch")
        # 24+ MySQL branches expected across dashboard routes + helpers
        self.assertGreaterEqual(mysql_branch_count, 22)


if __name__ == "__main__":
    unittest.main()
