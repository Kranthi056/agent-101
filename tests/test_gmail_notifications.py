"""Focused tests for Prompt 11 — Gmail API / OAuth 2.0 Email Notification Integration.

Pure-stdlib tests run in every Python 3.11+ environment (including containers without
Flask, SQLAlchemy, cryptography, or Google SDKs). Integration tests requiring the full
app stack skip cleanly when those packages are unavailable.
"""

from __future__ import annotations

import base64
import importlib.util
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_email_core():
    path = ROOT / "app" / "services" / "email_notification_core.py"
    spec = importlib.util.spec_from_file_location("email_notification_core_standalone", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


core = _load_email_core()

CLASS_FAILED = core.CLASS_FAILED
CLASS_OAUTH_REVOKED = core.CLASS_OAUTH_REVOKED
CLASS_RETRY = core.CLASS_RETRY
FORBIDDEN_GMAIL_SCOPES = core.FORBIDDEN_GMAIL_SCOPES
GMAIL_SEND_SCOPE = core.GMAIL_SEND_SCOPE
build_rfc2822_message = core.build_rfc2822_message
classify_gmail_error = core.classify_gmail_error
compute_retry_backoff_seconds = core.compute_retry_backoff_seconds
does_cycle_match_asset_expiry = core.does_cycle_match_asset_expiry
evaluate_recipient_eligibility = core.evaluate_recipient_eligibility
format_date_ist = core.format_date_ist
hash_oauth_state = core.hash_oauth_state
is_reminder_stage_eligible_for_email = core.is_reminder_stage_eligible_for_email
is_valid_email_address = core.is_valid_email_address
redact_secrets = core.redact_secrets
render_renewal_email = core.render_renewal_email
validate_granted_scopes = core.validate_granted_scopes
validate_oauth_state_record = core.validate_oauth_state_record
validate_redirect_uri = core.validate_redirect_uri
validate_safe_app_url = core.validate_safe_app_url
verify_oauth_state_hash = core.verify_oauth_state_hash

HAS_CRYPTO = importlib.util.find_spec("cryptography") is not None
HAS_FULL_STACK = all(
    importlib.util.find_spec(pkg) is not None
    for pkg in ("flask", "sqlalchemy", "flask_sqlalchemy", "cryptography")
)


class TestGmailNotificationCore(unittest.TestCase):
    """Pure-stdlib verification of OAuth validation, templates, safety, and retry rules."""

    def test_oauth_state_hash_and_validation(self) -> None:
        now = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc)
        raw = "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6"
        digest = hash_oauth_state(raw)

        self.assertNotEqual(digest, raw)
        self.assertEqual(len(digest), 64)
        self.assertTrue(verify_oauth_state_hash(raw, digest))
        self.assertFalse(verify_oauth_state_hash("wrong-state-value-123456", digest))
        self.assertFalse(verify_oauth_state_hash("short", digest))

        ok, code = validate_oauth_state_record(
            raw_state=raw,
            stored_hash=digest,
            state_expires_at=now + timedelta(minutes=5),
            used_at=None,
            initiated_by_user_id=7,
            current_user_id=7,
            now_utc=now,
        )
        self.assertTrue(ok)
        self.assertEqual(code, "OK")

        # Expired state rejected
        ok, code = validate_oauth_state_record(
            raw_state=raw,
            stored_hash=digest,
            state_expires_at=now - timedelta(seconds=1),
            used_at=None,
            initiated_by_user_id=7,
            current_user_id=7,
            now_utc=now,
        )
        self.assertFalse(ok)
        self.assertEqual(code, "OAUTH_STATE_EXPIRED")

        # Reused state rejected
        ok, code = validate_oauth_state_record(
            raw_state=raw,
            stored_hash=digest,
            state_expires_at=now + timedelta(minutes=5),
            used_at=now - timedelta(seconds=10),
            initiated_by_user_id=7,
            current_user_id=7,
            now_utc=now,
        )
        self.assertFalse(ok)
        self.assertEqual(code, "OAUTH_STATE_ALREADY_USED")

        # Cross-user state rejected
        ok, code = validate_oauth_state_record(
            raw_state=raw,
            stored_hash=digest,
            state_expires_at=now + timedelta(minutes=5),
            used_at=None,
            initiated_by_user_id=7,
            current_user_id=99,
            now_utc=now,
        )
        self.assertFalse(ok)
        self.assertEqual(code, "OAUTH_STATE_USER_MISMATCH")

        # Invalid state rejected
        ok, code = validate_oauth_state_record(
            raw_state="different-raw-state-value-123456",
            stored_hash=digest,
            state_expires_at=now + timedelta(minutes=5),
            used_at=None,
            initiated_by_user_id=7,
            current_user_id=7,
            now_utc=now,
        )
        self.assertFalse(ok)
        self.assertEqual(code, "INVALID_OAUTH_STATE")

    def test_redirect_uri_validation(self) -> None:
        self.assertEqual(validate_redirect_uri("https://app.example.com/api/gmail/oauth/callback"), (True, "OK"))
        self.assertEqual(validate_redirect_uri("http://127.0.0.1:5000/api/gmail/oauth/callback"), (True, "OK"))
        self.assertEqual(validate_redirect_uri("http://localhost:5000/api/gmail/oauth/callback"), (True, "OK"))

        # Non-local HTTP forbidden
        self.assertFalse(validate_redirect_uri("http://app.example.com/api/gmail/oauth/callback")[0])
        # Fragments forbidden
        self.assertFalse(validate_redirect_uri("https://app.example.com/cb#frag")[0])
        # CRLF / control chars forbidden
        self.assertFalse(validate_redirect_uri("https://app.example.com/cb\r\nX-Test: 1")[0])
        # Exact match check
        self.assertFalse(
            validate_redirect_uri(
                "https://evil.example.com/cb",
                "https://app.example.com/api/gmail/oauth/callback",
            )[0]
        )
        self.assertTrue(
            validate_redirect_uri(
                "https://app.example.com/api/gmail/oauth/callback",
                "https://app.example.com/api/gmail/oauth/callback",
            )[0]
        )

    def test_granted_scopes_minimum_only(self) -> None:
        self.assertEqual(validate_granted_scopes([GMAIL_SEND_SCOPE]), (True, "OK"))
        self.assertEqual(validate_granted_scopes([]), (False, "MISSING_GMAIL_SEND_SCOPE"))
        for bad_scope in FORBIDDEN_GMAIL_SCOPES:
            ok, reason = validate_granted_scopes([GMAIL_SEND_SCOPE, bad_scope])
            self.assertFalse(ok, msg=f"Should reject broad scope: {bad_scope}")
            self.assertEqual(reason, "DISALLOWED_BROAD_GMAIL_SCOPE")

    def test_secret_redaction_and_safe_app_url(self) -> None:
        raw = (
            "HTTP 401 Authorization: Bearer ya29.abcDEF_12345 "
            "refresh_token=1//0gXYZ_secret999 client_secret=GOCSPX-mySecretValue"
        )
        cleaned = redact_secrets(raw)
        self.assertNotIn("ya29.abcDEF_12345", cleaned)
        self.assertNotIn("1//0gXYZ_secret999", cleaned)
        self.assertNotIn("GOCSPX-mySecretValue", cleaned)
        self.assertIn("REDACTED", cleaned)

        self.assertEqual(validate_safe_app_url("https://console.example.com/"), "https://console.example.com")
        self.assertIsNone(validate_safe_app_url("javascript:alert(1)"))
        self.assertIsNone(validate_safe_app_url("https://user:pass@console.example.com"))
        self.assertIsNone(validate_safe_app_url("https://console.example.com\r\nInject: true"))

    def test_retry_backoff_and_error_classification(self) -> None:
        self.assertEqual(compute_retry_backoff_seconds(1, base_seconds=60, max_seconds=600), 60)
        self.assertEqual(compute_retry_backoff_seconds(2, base_seconds=60, max_seconds=600), 120)
        self.assertEqual(compute_retry_backoff_seconds(3, base_seconds=60, max_seconds=600), 240)
        self.assertEqual(compute_retry_backoff_seconds(10, base_seconds=60, max_seconds=600), 600)

        self.assertEqual(classify_gmail_error(429, "rateLimitExceeded"), CLASS_RETRY)
        self.assertEqual(classify_gmail_error(500, "backendError"), CLASS_RETRY)
        self.assertEqual(classify_gmail_error(503, "internalError"), CLASS_RETRY)
        self.assertEqual(classify_gmail_error(403, "quotaExceeded", "Quota exceeded"), CLASS_RETRY)
        self.assertEqual(classify_gmail_error(None, "", "Connection timed out"), CLASS_RETRY)

        self.assertEqual(classify_gmail_error(401, "authError"), CLASS_OAUTH_REVOKED)
        self.assertEqual(classify_gmail_error(400, "invalid_grant", "Token has been expired or revoked"), CLASS_OAUTH_REVOKED)
        self.assertEqual(classify_gmail_error(403, "insufficientPermissions", "Insufficient permission"), CLASS_OAUTH_REVOKED)

        self.assertEqual(classify_gmail_error(400, "invalidArgument", "Malformed recipient"), CLASS_FAILED)
        self.assertEqual(classify_gmail_error(404, "notFound", "Resource not found"), CLASS_FAILED)

    def test_recipient_eligibility_guards(self) -> None:
        now = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc)
        base = {
            "email_address": "ops@demo.example",
            "email_verified": True,
            "email_verified_at": now,
            "is_active": True,
            "retention_status": "ACTIVE",
            "is_expired": False,
            "email_notifications_enabled": True,
            "has_asset_access": True,
            "recipient_snapshot": "ops@demo.example",
        }
        self.assertEqual(evaluate_recipient_eligibility(**base), (True, "ELIGIBLE"))

        cases = [
            ({"email_verified": False}, "UNVERIFIED_EMAIL"),
            ({"email_verified_at": None}, "UNVERIFIED_EMAIL"),
            ({"is_active": False}, "DISABLED_CONTACT"),
            ({"is_expired": True}, "EXPIRED_CONTACT"),
            ({"retention_status": "PURGED"}, "EXPIRED_CONTACT"),
            ({"email_notifications_enabled": False}, "EMAIL_NOTIFICATIONS_DISABLED"),
            ({"has_asset_access": False}, "ASSET_ACCESS_DENIED"),
            ({"recipient_snapshot": "old@demo.example"}, "RECIPIENT_CHANGED_OR_PENDING_REPLACEMENT"),
            ({"email_address": "bad-address\r\nbcc:x@y.com"}, "INVALID_RECIPIENT_EMAIL"),
        ]
        for override, expected in cases:
            params = dict(base)
            params.update(override)
            ok, reason = evaluate_recipient_eligibility(**params)
            self.assertFalse(ok, msg=f"Expected failure for {override}")
            self.assertEqual(reason, expected)

    def test_renewal_email_rendering_and_rfc2822_safety(self) -> None:
        ref = date(2026, 12, 21)
        # Upcoming SSL reminder with HTML escaping check
        rendered = render_renewal_email(
            notification_type="SSL_EXPIRY",
            notification_stage="10D",
            organisation="Northwind <script>alert(1)</script>",
            hostname="app.demo.example",
            asset_code="AST-1001",
            expiry_date=date(2026, 12, 31),
            reference_date_ist=ref,
            app_base_url="https://console.demo.example",
        )
        self.assertIn("SSL Certificate", rendered["subject"])
        self.assertIn("10 day(s) remaining", rendered["subject"])
        self.assertIn("https://console.demo.example/ssl", rendered["text_body"])
        self.assertIn("does not confirm or complete a renewal automatically", rendered["text_body"])
        self.assertNotIn("<script>", rendered["html_body"])
        self.assertIn("&lt;script&gt;", rendered["html_body"])

        # Due today domain reminder
        due = render_renewal_email(
            notification_type="DOMAIN_EXPIRY",
            notification_stage="0D_EXPIRY",
            organisation="Northwind",
            hostname="demo.example",
            asset_code="AST-1002",
            expiry_date=ref,
            reference_date_ist=ref,
        )
        self.assertIn("[EXPIRES TODAY] Domain Registration", due["subject"])
        self.assertIn("0 days remaining", due["text_body"])

        # Overdue domain reminder
        overdue = render_renewal_email(
            notification_type="DOMAIN_EXPIRY",
            notification_stage="OVERDUE_DAILY:2026-12-21",
            organisation="Northwind",
            hostname="demo.example",
            asset_code="AST-1002",
            expiry_date=ref - timedelta(days=3),
            reference_date_ist=ref,
        )
        self.assertIn("[OVERDUE] Domain Registration", overdue["subject"])
        self.assertIn("3 day(s) overdue", overdue["text_body"])

        # IST date formatting sanity
        self.assertEqual(format_date_ist(date(2026, 12, 31)), "31 Dec 2026")
        self.assertEqual(format_date_ist(datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)), "2026-12-21 15:30 IST")

        # RFC-2822 encoding & header injection rejection
        self.assertTrue(is_valid_email_address("ops@demo.example"))
        self.assertFalse(is_valid_email_address("ops@demo.example\r\nBcc: evil@x.com"))

        raw_b64 = build_rfc2822_message(
            recipient_email="ops@demo.example",
            subject=rendered["subject"],
            text_body=rendered["text_body"],
            html_body=rendered["html_body"],
            sender_email="alerts@demo.example",
        )
        decoded = base64.urlsafe_b64decode(raw_b64.encode("ascii")).decode("utf-8")
        self.assertIn("To: ops@demo.example", decoded)
        self.assertIn("From: alerts@demo.example", decoded)

        with self.assertRaises(ValueError):
            build_rfc2822_message(
                recipient_email="ops@demo.example\r\nBcc: evil@x.com",
                subject="Test",
                text_body="Hi",
                html_body="<p>Hi</p>",
            )
        with self.assertRaises(ValueError):
            build_rfc2822_message(
                recipient_email="ops@demo.example",
                subject="Test\r\nBcc: evil@x.com",
                text_body="Hi",
                html_body="<p>Hi</p>",
            )


    def test_historical_overdue_replay_and_cycle_matching_guards(self) -> None:
        ref = date(2026, 12, 21)
        # Exact stages and today's overdue stage remain eligible
        for stage in ("15D", "10D", "5D", "2D", "0D_EXPIRY", "OVERDUE_DAILY:2026-12-21"):
            ok, reason = is_reminder_stage_eligible_for_email(stage, ref)
            self.assertTrue(ok, msg=f"Expected {stage} eligible, got {reason}")

        # Stale prior-day overdue reminders are blocked from replay
        ok, reason = is_reminder_stage_eligible_for_email("OVERDUE_DAILY:2026-12-20", ref)
        self.assertFalse(ok)
        self.assertEqual(reason, "STALE_HISTORICAL_OVERDUE_STAGE")

        # Domain and SSL expiry cycles are strictly isolated and must match live asset dates
        dom_exp = date(2026, 12, 31)
        ssl_exp = date(2027, 1, 15)
        self.assertTrue(does_cycle_match_asset_expiry("DOMAIN_EXPIRY", "DOMAIN:2026-12-31", dom_exp, ssl_exp))
        self.assertFalse(does_cycle_match_asset_expiry("DOMAIN_EXPIRY", "DOMAIN:2026-12-25", dom_exp, ssl_exp))
        self.assertFalse(does_cycle_match_asset_expiry("DOMAIN_EXPIRY", "SSL:2027-01-15", dom_exp, ssl_exp))
        self.assertTrue(does_cycle_match_asset_expiry("SSL_EXPIRY", "SSL:2027-01-15", dom_exp, ssl_exp))
        self.assertFalse(does_cycle_match_asset_expiry("SSL_EXPIRY", "SSL:2027-01-01", dom_exp, ssl_exp))

    def test_monitoring_route_imports_and_notification_model_kwargs_ast(self) -> None:
        import ast

        # 1. Verify app/routes/monitoring.py imports VIEW_ROLES & require_roles from canonical modules
        mon_path = ROOT / "app" / "routes" / "monitoring.py"
        mon_tree = ast.parse(mon_path.read_text(encoding="utf-8"), filename=str(mon_path))
        imports: dict[str, str] = {}
        for node in ast.walk(mon_tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                for alias in node.names:
                    imports[alias.name] = node.module
        self.assertEqual(imports.get("VIEW_ROLES"), "app.models.user")
        self.assertEqual(imports.get("require_roles"), "app.utils.security")

        # Verify all monitoring route handlers keep @require_roles(*VIEW_ROLES)
        route_funcs = [
            n for n in mon_tree.body if isinstance(n, ast.FunctionDef) and n.name.startswith("api_monitoring_")
        ]
        self.assertGreaterEqual(len(route_funcs), 4)
        for fn in route_funcs:
            dec_names = [
                d.func.id
                for d in fn.decorator_list
                if isinstance(d, ast.Call) and isinstance(d.func, ast.Name)
            ]
            self.assertIn("require_roles", dec_names, msg=f"{fn.name} missing @require_roles")

        # 2. Verify NotificationLog constructor calls do not pass unsupported retry_count kwarg
        notif_model_path = ROOT / "app" / "models" / "notification.py"
        notif_tree = ast.parse(notif_model_path.read_text(encoding="utf-8"))
        notif_cols = {
            stmt.targets[0].id
            for cls in notif_tree.body
            if isinstance(cls, ast.ClassDef) and cls.name == "NotificationLog"
            for stmt in cls.body
            if isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
        }
        self.assertNotIn("retry_count", notif_cols)

        mon_svc_path = ROOT / "app" / "services" / "monitoring_service.py"
        mon_svc_tree = ast.parse(mon_svc_path.read_text(encoding="utf-8"))
        for node in ast.walk(mon_svc_tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "NotificationLog"
            ):
                kw_names = {kw.arg for kw in node.keywords if kw.arg}
                self.assertNotIn("retry_count", kw_names)


@unittest.skipUnless(HAS_FULL_STACK, "Requires Flask, SQLAlchemy, and cryptography")
class TestGmailIntegrationStack(unittest.TestCase):
    """Integration tests executed when full Flask/SQLAlchemy/cryptography stack is installed."""

    def _make_app(self, **overrides):
        from app import create_app
        from app.extensions import db

        app = create_app("testing")
        app.config.update(
            {
                "TESTING": True,
                "WTF_CSRF_ENABLED": False,
                "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                "SKIP_AUTO_PURGE_BEFORE_REQUEST": True,
            }
        )
        app.config.update(overrides)
        with app.app_context():
            db.create_all()
        return app

    def _seed_base_entities(self, today: date):
        from app.extensions import db
        from app.models.access import AssetAccessAssignment
        from app.models.asset import Asset
        from app.models.contact import AuthorisedContact
        from app.models.user import User, UserRole
        from app.models.workbook import Workbook, WorkbookState
        from app.services.retention_service import stamp_retention_fields
        from app.utils.time_utils import utc_now

        now = utc_now()
        meta = stamp_retention_fields(now)

        admin = User(email="admin@demo.example", full_name="Admin", role=UserRole.ADMIN.value, is_active=True, **meta)
        admin.set_password("StrongPass!123")
        viewer = User(email="viewer@demo.example", full_name="Viewer", role=UserRole.VIEWER.value, is_active=True, **meta)
        viewer.set_password("StrongPass!123")
        db.session.add_all([admin, viewer])

        wb = Workbook(
            id="wb-audit-1",
            original_filename="audit.xlsx",
            stored_filename="audit.xlsx",
            checksum_sha256="a" * 64,
            state=WorkbookState.ACTIVE.value,
            is_active=True,
            **meta,
        )
        db.session.add(wb)
        db.session.flush()

        asset_a = Asset(
            workbook_id=wb.id,
            asset_id="AST-1",
            organisation="Demo Org",
            domain_or_subdomain="alpha.demo.example",
            asset_type="Root Domain",
            domain_expiry_date=today + timedelta(days=10),
            ssl_expiry_date=today + timedelta(days=5),
            **meta,
        )
        asset_b = Asset(
            workbook_id=wb.id,
            asset_id="AST-2",
            organisation="Demo Org",
            domain_or_subdomain="beta.demo.example",
            asset_type="Root Domain",
            domain_expiry_date=today + timedelta(days=10),
            ssl_expiry_date=today + timedelta(days=5),
            **meta,
        )
        db.session.add_all([asset_a, asset_b])
        db.session.flush()

        c_all = AuthorisedContact(
            contact_name="All Scope",
            email_address="all@demo.example",
            email_verified=True,
            email_verified_at=now,
            asset_scope_mode="ALL",
            email_notifications_enabled=True,
            is_active=True,
            **meta,
        )
        c_assigned = AuthorisedContact(
            contact_name="Assigned Only",
            email_address="assigned@demo.example",
            email_verified=True,
            email_verified_at=now,
            asset_scope_mode="ASSIGNED_ONLY",
            email_notifications_enabled=True,
            is_active=True,
            **meta,
        )
        c_unverified = AuthorisedContact(
            contact_name="Unverified",
            email_address="unverified@demo.example",
            email_verified=False,
            email_verified_at=None,
            asset_scope_mode="ALL",
            email_notifications_enabled=True,
            is_active=True,
            **meta,
        )
        c_optout = AuthorisedContact(
            contact_name="Opted Out",
            email_address="optout@demo.example",
            email_verified=True,
            email_verified_at=now,
            asset_scope_mode="ALL",
            email_notifications_enabled=False,
            is_active=True,
            **meta,
        )
        db.session.add_all([c_all, c_assigned, c_unverified, c_optout])
        db.session.flush()

        db.session.add(
            AssetAccessAssignment(contact_id=c_assigned.id, asset_code="AST-1", **meta)
        )
        db.session.commit()
        return admin, viewer, wb, asset_a, asset_b, c_all, c_assigned, c_unverified, c_optout

    def test_encryption_fail_closed_and_roundtrip(self) -> None:
        from cryptography.fernet import Fernet
        from app.services.gmail_oauth_service import (
            GmailOAuthError,
            decrypt_credentials_payload,
            encrypt_credentials_payload,
        )

        key = Fernet.generate_key().decode("ascii")
        app = self._make_app(GMAIL_TOKEN_ENCRYPTION_KEY=key)
        with app.app_context():
            payload = {"token": "ya29.test-only", "refresh_token": "1//test-only"}
            blob = encrypt_credentials_payload(payload)
            self.assertNotIn("ya29.test-only", blob)
            self.assertNotIn("1//test-only", blob)
            self.assertEqual(decrypt_credentials_payload(blob), payload)

        app_no_key = self._make_app(GMAIL_TOKEN_ENCRYPTION_KEY="")
        with app_no_key.app_context():
            with self.assertRaises(GmailOAuthError):
                encrypt_credentials_payload({"token": "x"})

    def test_pipeline_fanout_exclusions_dedup_scope_and_restart(self) -> None:
        from app.models.email_notification import EmailDeliveryRecord
        from app.models.notification import NotificationLog
        from app.services.email_delivery_service import (
            enqueue_email_deliveries_for_active_reminders,
            process_email_delivery_cycle,
        )
        from app.services.monitoring_service import prepare_expiry_reminders
        from app.utils.time_utils import get_today_ist

        today = get_today_ist()
        app = self._make_app()
        with app.app_context():
            _admin, _viewer, wb, asset_a, asset_b, *_ = self._seed_base_entities(today)
            self.assertTrue(
                prepare_expiry_reminders(
                    wb, asset_a, "DOMAIN", {"expiry_date": asset_a.domain_expiry_date.isoformat(), "days_remaining": 10}, today
                )
            )
            self.assertTrue(
                prepare_expiry_reminders(
                    wb, asset_b, "DOMAIN", {"expiry_date": asset_b.domain_expiry_date.isoformat(), "days_remaining": 10}, today
                )
            )
            self.assertEqual(NotificationLog.query.count(), 2)

            # Asset A -> all@ + assigned@ (2); Asset B -> all@ only (1); unverified & optout excluded
            first = enqueue_email_deliveries_for_active_reminders(wb, reference_date_ist=today)
            self.assertEqual(first, 3)
            self.assertEqual(EmailDeliveryRecord.query.count(), 3)
            recipients_a = sorted(
                r.recipient_email for r in EmailDeliveryRecord.query.filter_by(asset_id=asset_a.id).all()
            )
            recipients_b = sorted(
                r.recipient_email for r in EmailDeliveryRecord.query.filter_by(asset_id=asset_b.id).all()
            )
            self.assertEqual(recipients_a, ["all@demo.example", "assigned@demo.example"])
            self.assertEqual(recipients_b, ["all@demo.example"])

            # Re-enqueue / simulated worker restart creates ZERO duplicates
            self.assertEqual(enqueue_email_deliveries_for_active_reminders(wb, reference_date_ist=today), 0)
            self.assertEqual(EmailDeliveryRecord.query.count(), 3)

            # Gmail disconnected blocks sending while leaving dashboard reminders intact
            summary = process_email_delivery_cycle(worker_id="restart-worker", reference_date_ist=today)
            self.assertEqual(summary["skipped_reason"], "GMAIL_NOT_CONNECTED_OR_DISABLED")
            self.assertEqual(summary["sent"], 0)
            self.assertEqual(NotificationLog.query.filter_by(delivery_status="PENDING").count(), 2)

    def test_expired_workbook_and_independent_domain_ssl_cancellation(self) -> None:
        from app.extensions import db
        from app.models.email_notification import EmailDeliveryRecord
        from app.services.email_delivery_service import (
            cancel_old_cycle_email_deliveries,
            enqueue_email_deliveries_for_active_reminders,
        )
        from app.services.monitoring_service import prepare_expiry_reminders
        from app.utils.time_utils import get_today_ist, utc_now

        today = get_today_ist()
        app = self._make_app()
        with app.app_context():
            _admin, _viewer, wb, asset_a, *_ = self._seed_base_entities(today)
            prepare_expiry_reminders(
                wb, asset_a, "DOMAIN", {"expiry_date": asset_a.domain_expiry_date.isoformat(), "days_remaining": 10}, today
            )
            prepare_expiry_reminders(
                wb, asset_a, "SSL", {"expiry_date": asset_a.ssl_expiry_date.isoformat(), "days_remaining": 5}, today
            )
            db.session.commit()
            enqueue_email_deliveries_for_active_reminders(wb, reference_date_ist=today)

            # Cancel old DOMAIN cycle only -> SSL rows MUST remain PENDING
            cancelled = cancel_old_cycle_email_deliveries(asset_a.id, "DOMAIN", today + timedelta(days=365))
            db.session.commit()
            self.assertEqual(cancelled, 2)
            self.assertEqual(
                EmailDeliveryRecord.query.filter_by(
                    asset_id=asset_a.id, notification_type="DOMAIN_EXPIRY", delivery_status="CANCELLED"
                ).count(),
                2,
            )
            self.assertEqual(
                EmailDeliveryRecord.query.filter_by(
                    asset_id=asset_a.id, notification_type="SSL_EXPIRY", delivery_status="PENDING"
                ).count(),
                2,
            )

            # Expired workbook produces zero newly queued records
            wb.expires_at = utc_now() - timedelta(minutes=5)
            db.session.commit()
            self.assertEqual(enqueue_email_deliveries_for_active_reminders(wb, reference_date_ist=today), 0)

    def test_rbac_monitoring_and_gmail_routes(self) -> None:
        app = self._make_app()
        with app.app_context():
            client = app.test_client()
            # Unauthenticated access rejected on both Gmail and Monitoring endpoints
            self.assertIn(client.get("/api/gmail/status").status_code, (302, 401, 403))
            self.assertIn(client.get("/api/gmail/deliveries").status_code, (302, 401, 403))
            self.assertIn(client.get("/api/monitoring/status").status_code, (302, 401, 403))
            self.assertIn(client.get("/api/monitoring/runs").status_code, (302, 401, 403))


if __name__ == "__main__":
    unittest.main()
