"""Offline unit & static isolation tests for Phase 4.8.2 cutover readiness."""

from __future__ import annotations

import ast
import datetime as dt
import os
import unittest
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.services import contact_mysql_service as cms
from app.services import domain_renewal_mysql_service as drs

NOW = dt.datetime(2026, 12, 23, 6, 0, 0, tzinfo=dt.timezone.utc)
REPO_ROOT = Path(__file__).resolve().parents[2]


@contextmanager
def _fake_tx(*_args, **_kwargs):
    yield MagicMock(name="conn")


def _make_user(uid: int = 1, role: str = "SUPER_ADMIN", email: str = "admin@example.com"):
    return SimpleNamespace(
        id=uid,
        role=role,
        email=email,
        is_active=True,
        retention_status="ACTIVE",
        scheduled_deletion_status="SCHEDULED",
        expires_at=NOW + dt.timedelta(days=10),
    )


def _top_level_imports(py_path: Path) -> list[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    found: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.append(node.module)
    return found


def _all_imports(py_path: Path) -> list[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.append(node.module)
    return found


class TestStaticORMAndRouteIsolation(unittest.TestCase):
    def test_workbook_validation_service_has_zero_orm_imports(self) -> None:
        imports = _all_imports(REPO_ROOT / "app" / "services" / "workbook_validation_service.py")
        forbidden = [
            m
            for m in imports
            if m.startswith(("sqlalchemy", "flask_sqlalchemy", "flask_migrate", "alembic", "app.models"))
        ]
        self.assertEqual(forbidden, [])

    def test_domain_renewal_mysql_service_has_zero_orm_imports(self) -> None:
        imports = _all_imports(REPO_ROOT / "app" / "services" / "domain_renewal_mysql_service.py")
        forbidden = [
            m
            for m in imports
            if m.startswith(("sqlalchemy", "flask_sqlalchemy", "flask_migrate", "alembic", "app.models"))
        ]
        self.assertEqual(forbidden, [])

    def test_isolated_routes_have_no_top_level_orm_or_sqlite_service_imports(self) -> None:
        legacy_modules = (
            "sqlalchemy",
            "flask_sqlalchemy",
            "flask_migrate",
            "alembic",
            "app.models",
            "app.services.domain_renewal_service",
            "app.services.renewal_agent_service",
            "app.services.incoming_gmail_service",
            "app.services.authorization_service",
            "app.services.workbook_service",
            "app.services.retention_service",
        )
        for rel in (
            "app/routes/domain_renewals.py",
            "app/routes/renewal_agent.py",
            "app/routes/workbooks.py",
        ):
            top = _top_level_imports(REPO_ROOT / rel)
            bad = [m for m in top if m.startswith(legacy_modules)]
            self.assertEqual(bad, [], f"Forbidden top-level import(s) in {rel}: {bad}")

    def test_all_seven_cli_commands_have_mysql_branch(self) -> None:
        src = (REPO_ROOT / "app" / "__init__.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        cli_funcs: dict[str, ast.FunctionDef] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                for dec in node.decorator_list:
                    if (
                        isinstance(dec, ast.Call)
                        and isinstance(dec.func, ast.Attribute)
                        and dec.func.attr == "command"
                        and dec.args
                        and isinstance(dec.args[0], ast.Constant)
                    ):
                        cli_funcs[str(dec.args[0].value)] = node

        expected = {
            "init-db",
            "purge-expired",
            "create-admin",
            "monitoring-run",
            "monitoring-status",
            "notifications-run-once",
            "notifications-status",
        }
        self.assertEqual(set(cli_funcs.keys()), expected)
        for cmd_name, fn in cli_funcs.items():
            fn_src = ast.get_source_segment(src, fn) or ""
            self.assertIn("DATABASE_BACKEND", fn_src, f"CLI '{cmd_name}' missing DATABASE_BACKEND check")
            self.assertIn("mysql", fn_src, f"CLI '{cmd_name}' missing mysql branch")


class TestContactHMACVerification(unittest.TestCase):
    def test_hmac_secret_missing_fails_closed(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(cms.ContactMySQLError) as ctx:
                cms.resolve_contact_hmac_secret({})
        self.assertEqual(ctx.exception.status_code, 500)

    def test_hmac_bound_to_context_and_rejects_tampering(self) -> None:
        cfg = {"OTP_HMAC_SECRET": "server-secret-xyz"}
        salt, digest = cms.hash_contact_secret(
            raw_secret="654321",
            contact_id=10,
            channel="PHONE",
            purpose="VERIFY",
            target_identity="+919876543210",
            config=cfg,
        )
        self.assertTrue(digest.startswith("hmac_v2:"))
        # Exact match succeeds
        self.assertTrue(
            cms.verify_contact_secret_hash(
                raw_secret="654321",
                salt=salt,
                expected_hash=digest,
                contact_id=10,
                channel="PHONE",
                purpose="VERIFY",
                target_identity="+919876543210",
                config=cfg,
            )
        )
        # Wrong contact_id fails
        self.assertFalse(
            cms.verify_contact_secret_hash(
                raw_secret="654321",
                salt=salt,
                expected_hash=digest,
                contact_id=11,
                channel="PHONE",
                purpose="VERIFY",
                target_identity="+919876543210",
                config=cfg,
            )
        )
        # Wrong channel fails
        self.assertFalse(
            cms.verify_contact_secret_hash(
                raw_secret="654321",
                salt=salt,
                expected_hash=digest,
                contact_id=10,
                channel="EMAIL",
                purpose="VERIFY",
                target_identity="+919876543210",
                config=cfg,
            )
        )
        # Wrong purpose fails
        self.assertFalse(
            cms.verify_contact_secret_hash(
                raw_secret="654321",
                salt=salt,
                expected_hash=digest,
                contact_id=10,
                channel="PHONE",
                purpose="REPLACE",
                target_identity="+919876543210",
                config=cfg,
            )
        )
        # Wrong target identity fails
        self.assertFalse(
            cms.verify_contact_secret_hash(
                raw_secret="654321",
                salt=salt,
                expected_hash=digest,
                contact_id=10,
                channel="PHONE",
                purpose="VERIFY",
                target_identity="+910000000000",
                config=cfg,
            )
        )
        # Wrong secret key fails
        self.assertFalse(
            cms.verify_contact_secret_hash(
                raw_secret="654321",
                salt=salt,
                expected_hash=digest,
                contact_id=10,
                channel="PHONE",
                purpose="VERIFY",
                target_identity="+919876543210",
                config={"OTP_HMAC_SECRET": "different-secret"},
            )
        )

    def test_legacy_salted_sha256_transition_flag(self) -> None:
        salt, legacy_digest = cms.hash_secret_with_salt("123456")
        self.assertFalse(legacy_digest.startswith("hmac_v2:"))
        # Enabled during transition window
        self.assertTrue(
            cms.verify_contact_secret_hash(
                raw_secret="123456",
                salt=salt,
                expected_hash=legacy_digest,
                contact_id=10,
                channel="PHONE",
                purpose="VERIFY",
                target_identity="+919876543210",
                config={"OTP_HMAC_SECRET": "s", "ALLOW_LEGACY_SHA256_VERIFY": True},
            )
        )
        # Disabled rejects legacy unprefixed SHA-256
        self.assertFalse(
            cms.verify_contact_secret_hash(
                raw_secret="123456",
                salt=salt,
                expected_hash=legacy_digest,
                contact_id=10,
                channel="PHONE",
                purpose="VERIFY",
                target_identity="+919876543210",
                config={"OTP_HMAC_SECRET": "s", "ALLOW_LEGACY_SHA256_VERIFY": False},
            )
        )


class TestDomainRenewalMySQLService(unittest.TestCase):
    def _wb(self):
        return {"id": "wb-1", "expires_at": NOW + dt.timedelta(days=10)}

    def _asset(self, **overrides):
        base = {
            "id": 100,
            "workbook_id": "wb-1",
            "asset_id": "AST-001",
            "organisation": "Acme Corp",
            "domain_or_subdomain": "example.com",
            "asset_type": "Domain",
            "parent_domain_id": None,
            "domain_expiry_date": dt.date(2027, 1, 15),
            "domain_purchase_date": dt.date(2020, 1, 15),
            "original_domain_purchase_date": dt.date(2020, 1, 15),
            "latest_domain_renewal_start_date": None,
            "domain_registrar": "Namecheap",
            "domain_renewal_in_progress": 0,
            "ssl_expiry_date": dt.date(2027, 3, 1),
            "ssl_renewal_in_progress": 0,
            "expires_at": NOW + dt.timedelta(days=10),
        }
        base.update(overrides)
        return base

    def test_submit_rejects_unexpected_fields_and_subdomain_without_confirmation(self) -> None:
        user = _make_user(uid=2, role="VERIFIER", email="verifier@example.com")
        with self.assertRaises(drs.DomainRenewalMySQLError) as ctx:
            drs.submit_domain_renewal_mysql(
                pool=MagicMock(),
                user=user,
                payload={"asset_id": "AST-001", "proposed_expiry_date": "2028-01-15", "ssl_expiry_date": "2029-01-01"},
                now=NOW,
            )
        self.assertEqual(ctx.exception.code, "UNEXPECTED_FIELDS")

        sub_asset = self._asset(domain_or_subdomain="app.example.com", asset_type="Subdomain", parent_domain_id=99)
        with (
            patch.object(drs, "transaction", _fake_tx),
            patch.object(drs.WorkbookRepository, "get_active_workbook", return_value=self._wb()),
            patch.object(drs, "user_can_access_asset", return_value=True),
            patch.object(drs.AssetRepository, "find_by_code", return_value=sub_asset),
            patch.object(drs.AssetRepository, "find_by_id", return_value=self._asset(id=99)),
        ):
            with self.assertRaises(drs.DomainRenewalMySQLError) as sub_ctx:
                drs.submit_domain_renewal_mysql(
                    pool=MagicMock(),
                    user=user,
                    payload={"asset_id": "AST-001", "proposed_expiry_date": "2028-01-15"},
                    now=NOW,
                )
        self.assertEqual(sub_ctx.exception.code, "SUBDOMAIN_CONFIRMATION_REQUIRED")

    def test_submit_creates_pending_without_modifying_verified_expiry(self) -> None:
        user = _make_user(uid=2, role="VERIFIER", email="verifier@example.com")
        created_pending = {
            "id": 55,
            "update_id": "UPD-TEST1",
            "workbook_id": "wb-1",
            "asset_id": 100,
            "target_asset_code": "AST-001",
            "update_type": "DOMAIN",
            "processing_status": "PENDING",
            "proposed_expiry_date": None,
            "parsed_expiry_date": dt.date(2028, 1, 15),
            "previous_expiry_date": dt.date(2027, 1, 15),
            "proposed_renewal_cost": Decimal("1200.50"),
            "proposed_currency": "INR",
        }
        with (
            patch.object(drs, "transaction", _fake_tx),
            patch.object(drs.WorkbookRepository, "get_active_workbook", return_value=self._wb()),
            patch.object(drs.WorkbookRepository, "get_system_setting", return_value="30"),
            patch.object(drs, "user_can_access_asset", return_value=True),
            patch.object(drs.AssetRepository, "find_by_code", return_value=self._asset()),
            patch.object(drs.PendingUpdateRepository, "create_pending_update", return_value=55) as mock_create,
            patch.object(drs.PendingUpdateRepository, "find_by_id", return_value=created_pending),
            patch.object(drs.AssetRepository, "update_approved_fields") as mock_asset_upd,
            patch.object(drs, "record_audit_event_mysql"),
        ):
            res = drs.submit_domain_renewal_mysql(
                pool=MagicMock(),
                user=user,
                payload={
                    "asset_id": "AST-001",
                    "proposed_expiry_date": "2028-01-15",
                    "renewal_cost": "1200.50",
                    "currency": "inr",
                },
                now=NOW,
            )
        self.assertEqual(res["pending"]["processing_status"], "PENDING")
        self.assertFalse(mock_asset_upd.called)
        self.assertEqual(mock_create.call_args.args[0]["proposed_currency"], "INR")

    def test_approve_blocks_self_approval_and_updates_domain_only(self) -> None:
        submitter = _make_user(uid=10, role="ADMIN", email="sub@example.com")
        reviewer = _make_user(uid=20, role="SUPER_ADMIN", email="rev@example.com")
        pending = {
            "id": 77,
            "update_id": "UPD-77",
            "workbook_id": "wb-1",
            "asset_id": 100,
            "target_asset_code": "AST-001",
            "update_type": "DOMAIN",
            "processing_status": "PENDING",
            "submitted_by_user_id": 10,
            "sender_identity": "sub@example.com",
            "previous_expiry_date": dt.date(2027, 1, 15),
            "parsed_expiry_date": dt.date(2028, 1, 15),
            "parsed_renewal_start_date": dt.date(2026, 12, 23),
            "proposed_registrar": "Cloudflare",
            "proposed_renewal_cost": Decimal("1500.00"),
            "proposed_currency": "INR",
            "proposed_auto_renew": "Enabled",
        }
        # Self-approval denied
        with (
            patch.object(drs, "transaction", _fake_tx),
            patch.object(drs.WorkbookRepository, "get_active_workbook", return_value=self._wb()),
            patch.object(drs.PendingUpdateRepository, "find_by_id", return_value=pending),
            patch.object(drs, "user_can_access_asset", return_value=True),
            patch.object(drs, "record_audit_event_mysql"),
        ):
            with self.assertRaises(drs.DomainRenewalMySQLError) as ctx:
                drs.approve_domain_renewal_mysql(pool=MagicMock(), user=submitter, pending_id=77, now=NOW)
        self.assertEqual(ctx.exception.code, "SELF_APPROVAL_FORBIDDEN")

        # Separate reviewer succeeds and touches strictly DOMAIN fields (never SSL or original_domain_purchase_date)
        with (
            patch.object(drs, "transaction", _fake_tx),
            patch.object(drs.WorkbookRepository, "get_active_workbook", return_value=self._wb()),
            patch.object(drs.WorkbookRepository, "get_system_setting", return_value="30"),
            patch.object(drs.PendingUpdateRepository, "find_by_id", return_value=pending),
            patch.object(drs.PendingUpdateRepository, "atomic_claim_status", return_value=1),
            patch.object(drs, "user_can_access_asset", return_value=True),
            patch.object(drs.AssetRepository, "find_by_id", return_value=self._asset()),
            patch.object(drs.VerificationRepository, "list_renewal_events_by_asset", return_value=[]),
            patch.object(drs.AssetRepository, "update_approved_fields") as mock_upd,
            patch.object(drs.AssetRepository, "update_statuses"),
            patch.object(drs.VerificationRepository, "create_renewal_event", return_value=301) as mock_ev,
            patch.object(drs.VerificationRepository, "find_renewal_event_by_event_id", return_value={"id": 301, "event_id": "RNW-1", "renewal_type": "DOMAIN"}),
            patch.object(drs, "record_audit_event_mysql"),
        ):
            res = drs.approve_domain_renewal_mysql(pool=MagicMock(), user=reviewer, pending_id=77, now=NOW)
        self.assertTrue(res["created_renewal_event"])
        updated_cols = set(mock_upd.call_args.args[2].keys())
        self.assertNotIn("ssl_expiry_date", updated_cols)
        self.assertNotIn("ssl_renewal_in_progress", updated_cols)
        self.assertNotIn("original_domain_purchase_date", updated_cols)
        self.assertEqual(mock_ev.call_args.args[0]["renewal_type"], "DOMAIN")
        self.assertEqual(mock_ev.call_args.args[0]["new_expiry_date"], dt.date(2028, 1, 15))

    def test_contact_audit_event_kwargs_match_real_signature(self) -> None:
        # Regression check: ensure contact_mysql_service calls record_audit_event_mysql with valid kwargs
        import inspect
        from app.services.audit_mysql_service import record_audit_event_mysql

        valid_params = set(inspect.signature(record_audit_event_mysql).parameters.keys())
        tree = ast.parse((REPO_ROOT / "app" / "services" / "contact_mysql_service.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "record_audit_event_mysql":
                used = {kw.arg for kw in node.keywords if kw.arg is not None}
                bad = used - valid_params
                self.assertEqual(bad, set(), f"Invalid kwargs passed to record_audit_event_mysql: {bad}")


if __name__ == "__main__":
    unittest.main()
