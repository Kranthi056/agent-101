"""Tests for Prompt 12 — Browser & Mobile Web Push notifications.

All push delivery tests use mocked senders — zero real push notifications or
network requests are ever performed.

Pure-stdlib tests run in any Python 3.11+ environment.
Integration tests require Flask, SQLAlchemy, cryptography, etc.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_push_core():
    path = REPO_ROOT / "app" / "services" / "push_notification_core.py"
    spec = importlib.util.spec_from_file_location("push_notification_core_standalone", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


core = _load_push_core()

PERM_DENIED = core.PERM_DENIED
PERM_GRANTED = core.PERM_GRANTED
PUSH_STATUS_EXPIRED = core.PUSH_STATUS_EXPIRED
PUSH_STATUS_FAILED = core.PUSH_STATUS_FAILED
PUSH_STATUS_RETRY = core.PUSH_STATUS_RETRY
SUB_STATUS_ACTIVE = core.SUB_STATUS_ACTIVE
SUB_STATUS_DISABLED = core.SUB_STATUS_DISABLED
SUB_STATUS_EXPIRED = core.SUB_STATUS_EXPIRED
classify_push_error = core.classify_push_error
compute_push_retry_backoff_seconds = core.compute_push_retry_backoff_seconds
does_push_cycle_match_asset = core.does_push_cycle_match_asset
evaluate_push_recipient_eligibility = core.evaluate_push_recipient_eligibility
hash_endpoint = core.hash_endpoint
is_https_url = core.is_https_url
is_push_stage_eligible = core.is_push_stage_eligible
redact_push_secrets = core.redact_push_secrets
render_push_payload = core.render_push_payload
resolve_and_validate_push_endpoint = core.resolve_and_validate_push_endpoint
validate_push_endpoint = core.validate_push_endpoint
validate_safe_relative_url = core.validate_safe_relative_url
validate_subscription_payload = core.validate_subscription_payload
validate_vapid_subject = core.validate_vapid_subject

HAS_FULL_STACK = all(
    importlib.util.find_spec(mod) is not None
    for mod in ("flask", "flask_sqlalchemy", "flask_migrate", "flask_login", "flask_wtf", "sqlalchemy", "dotenv", "cryptography")
)


def _valid_b64url(n_bytes: int, fill: int = 7) -> str:
    return base64.urlsafe_b64encode(bytes([fill]) * n_bytes).rstrip(b"=").decode("ascii")


def _sample_sub_payload(endpoint: str = "https://fcm.googleapis.com/fcm/send/demo-token-1234567890", **overrides):
    data = {
        "endpoint": endpoint,
        "expirationTime": None,
        "keys": {
            "p256dh": _valid_b64url(65, 4),
            "auth": _valid_b64url(16, 9),
        },
        "device_label": "Chrome on Linux",
        "browser_name": "Chrome",
        "platform_label": "Linux",
        "permission_state": "GRANTED",
        "is_enabled": True,
    }
    data.update(overrides)
    return data


class TestPushCorePureStdlib(unittest.TestCase):
    """Pure-stdlib validation, SSRF protection, error classification, and eligibility tests."""

    def test_validate_push_endpoint_accepts_https_provider(self):
        ok, err = validate_push_endpoint("https://fcm.googleapis.com/fcm/send/abc123")
        self.assertTrue(ok)
        self.assertIsNone(err)

    def test_validate_push_endpoint_blocks_http_ssrf_and_fragments(self):
        for bad in (
            "http://fcm.googleapis.com/fcm/send/abc",
            "https://localhost/push/123",
            "https://127.0.0.1/push/123",
            "https://169.254.169.254/latest/meta-data/",
            "https://10.0.0.5/internal-push",
            "https://service.internal/push",
            "https://user:pass@fcm.googleapis.com/send/abc",
            "https://fcm.googleapis.com/send/abc#frag",
            "https://fcm.googleapis.com/send/abc\r\nX-Test: 1",
            "https://fcm.googleapis.com:8443/send/abc",
            "https://fcm.googleapis.com:notaport/send/abc",
            "https://fcm.googleapis.com\\evil/send/abc",
            "https://[::ffff:127.0.0.1]/push/123",
            "https://[::ffff:169.254.169.254]/latest/meta-data/",
            "https://bad..host.example/push/123",
            "https://fcm.googleapis.com /send/abc",
        ):
            ok, err = validate_push_endpoint(bad)
            self.assertFalse(ok, f"Expected endpoint to be rejected: {bad}")
            self.assertTrue(err)

    def test_resolve_and_validate_push_endpoint_blocks_ssrf_and_rebinding(self):
        import socket

        def _make_resolver(ips):
            def _resolve(_host, _port=443, type=socket.SOCK_STREAM):  # noqa: A002
                out = []
                for ip in ips:
                    fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
                    out.append((fam, type, 6, "", (ip, _port)))
                return out
            return _resolve

        ok_pub, ips_pub, err_pub = resolve_and_validate_push_endpoint(
            "https://fcm.googleapis.com/fcm/send/abc123",
            resolver=_make_resolver(["142.250.190.46"]),
        )
        self.assertTrue(ok_pub, err_pub)
        self.assertEqual(ips_pub, ["142.250.190.46"])

        for bad_ips in (
            ["127.0.0.1"],
            ["10.0.0.15"],
            ["169.254.169.254"],
            ["::ffff:127.0.0.1"],
            ["142.250.190.46", "10.0.0.1"],  # mixed DNS rebinding answer
        ):
            ok, _ips, err = resolve_and_validate_push_endpoint(
                "https://fcm.googleapis.com/fcm/send/abc123",
                resolver=_make_resolver(bad_ips),
            )
            self.assertFalse(ok, f"Expected DNS answer {bad_ips} to be blocked")
            self.assertTrue(err)

        def _dns_fail(_host, _port=443, type=socket.SOCK_STREAM):  # noqa: A002
            raise OSError("temporary failure in name resolution")

        ok_fail, _ips_fail, err_fail = resolve_and_validate_push_endpoint(
            "https://fcm.googleapis.com/fcm/send/abc123",
            resolver=_dns_fail,
        )
        self.assertFalse(ok_fail)
        self.assertTrue(err_fail)

    def test_classify_push_error_blocks_redirects_terminally(self):
        for code in (301, 302, 303, 307, 308):
            res = classify_push_error(code, "Redirect", attempt_count=1, max_attempts=4)
            self.assertEqual(res["delivery_status"], PUSH_STATUS_FAILED)
            self.assertEqual(res["error_code"], f"HTTP_{code}_REDIRECT_BLOCKED")
            self.assertFalse(res["retryable"])

    def test_validate_subscription_payload_rejects_owner_override(self):
        payload = _sample_sub_payload(user_id=999, contact_id=5)
        parsed, err = validate_subscription_payload(payload)
        self.assertIsNone(parsed)
        self.assertIn("user_id", err)
        self.assertIn("contact_id", err)

    def test_validate_subscription_payload_rejects_bad_keys(self):
        payload = _sample_sub_payload(keys={"p256dh": "short", "auth": "bad"})
        parsed, err = validate_subscription_payload(payload)
        self.assertIsNone(parsed)
        self.assertIn("p256dh", err)

    def test_validate_subscription_payload_valid(self):
        payload = _sample_sub_payload()
        parsed, err = validate_subscription_payload(payload)
        self.assertIsNone(err)
        self.assertEqual(parsed["endpoint_hash"], hash_endpoint(payload["endpoint"]))
        self.assertEqual(parsed["permission_state"], PERM_GRANTED)

    def test_validate_vapid_subject_and_https_helper(self):
        self.assertTrue(validate_vapid_subject("mailto:ops@example.com")[0])
        self.assertTrue(validate_vapid_subject("https://alerts.example.com")[0])
        self.assertFalse(validate_vapid_subject("http://alerts.example.com")[0])
        self.assertFalse(validate_vapid_subject("mailto:not-an-email")[0])
        self.assertTrue(is_https_url("http://127.0.0.1:5000/settings", allow_localhost_http=True))
        self.assertFalse(is_https_url("http://example.com/settings", allow_localhost_http=True))

    def test_classify_push_error_handles_expired_retry_and_terminal(self):
        exp = classify_push_error(410, "Gone", attempt_count=1, max_attempts=4)
        self.assertEqual(exp["delivery_status"], PUSH_STATUS_EXPIRED)
        self.assertTrue(exp["expire_subscription"])
        self.assertFalse(exp["retryable"])

        exp_404 = classify_push_error(404, "Not Found", attempt_count=1, max_attempts=4)
        self.assertEqual(exp_404["delivery_status"], PUSH_STATUS_EXPIRED)
        self.assertTrue(exp_404["expire_subscription"])

        retry = classify_push_error(503, "Temp unavailable", attempt_count=1, max_attempts=4)
        self.assertEqual(retry["delivery_status"], PUSH_STATUS_RETRY)
        self.assertTrue(retry["retryable"])

        exhausted = classify_push_error(503, "Still down", attempt_count=4, max_attempts=4)
        self.assertEqual(exhausted["delivery_status"], PUSH_STATUS_FAILED)
        self.assertFalse(exhausted["retryable"])

        auth_err = classify_push_error(401, "Bad VAPID", attempt_count=1, max_attempts=4)
        self.assertEqual(auth_err["delivery_status"], PUSH_STATUS_FAILED)
        self.assertFalse(auth_err["retryable"])

    def test_retry_backoff_exponential_and_capped(self):
        self.assertEqual(compute_push_retry_backoff_seconds(1, base_seconds=60, max_seconds=600), 60)
        self.assertEqual(compute_push_retry_backoff_seconds(2, base_seconds=60, max_seconds=600), 120)
        self.assertEqual(compute_push_retry_backoff_seconds(5, base_seconds=60, max_seconds=600), 600)

    def test_stage_and_cycle_guards_block_stale_replay(self):
        today = date(2026, 12, 22)
        self.assertTrue(is_push_stage_eligible("10D", today))
        self.assertTrue(is_push_stage_eligible("OVERDUE_DAILY:2026-12-22", today))
        self.assertFalse(is_push_stage_eligible("OVERDUE_DAILY:2026-12-21", today))

        self.assertTrue(does_push_cycle_match_asset("DOMAIN:2026-12-30", "DOMAIN_EXPIRY", date(2026, 12, 30), date(2027, 1, 1)))
        self.assertFalse(does_push_cycle_match_asset("DOMAIN:2026-12-25", "DOMAIN_EXPIRY", date(2026, 12, 30), date(2027, 1, 1)))
        self.assertTrue(does_push_cycle_match_asset("SSL:2027-01-01", "SSL_EXPIRY", date(2026, 12, 30), date(2027, 1, 1)))

    def test_recipient_eligibility_enforces_all_guards(self):
        base = dict(
            subscription_status=SUB_STATUS_ACTIVE,
            subscription_enabled=True,
            permission_state=PERM_GRANTED,
            subscription_expired=False,
            owner_active=True,
            owner_not_expired=True,
            contact_verified=None,
            contact_opted_in=None,
            asset_allowed=True,
        )
        self.assertEqual(evaluate_push_recipient_eligibility(**base), (True, None))
        self.assertFalse(evaluate_push_recipient_eligibility(**{**base, "permission_state": PERM_DENIED})[0])
        self.assertFalse(evaluate_push_recipient_eligibility(**{**base, "subscription_status": SUB_STATUS_DISABLED})[0])
        self.assertFalse(evaluate_push_recipient_eligibility(**{**base, "subscription_status": SUB_STATUS_EXPIRED})[0])
        self.assertFalse(evaluate_push_recipient_eligibility(**{**base, "asset_allowed": False})[0])
        self.assertFalse(evaluate_push_recipient_eligibility(**{**base, "contact_verified": False})[0])
        self.assertFalse(evaluate_push_recipient_eligibility(**{**base, "contact_opted_in": False})[0])
        self.assertFalse(evaluate_push_recipient_eligibility(**{**base, "owner_not_expired": False})[0])

    def test_safe_relative_url_and_payload_rendering(self):
        self.assertEqual(validate_safe_relative_url("/domains?filter=overdue"), "/domains?filter=overdue")
        for bad in (
            "https://evil.example/phish",
            "//evil.example/phish",
            "/admin-secret",
            "/%2f%2fevil.example/phish",
            "/%5cevil.example/phish",
            "/domains/@evil.example",
            "/domains/../secret",
        ):
            self.assertEqual(validate_safe_relative_url(bad), "/notifications", f"Failed to sanitize: {bad}")

        payload = render_push_payload(
            notification_type="SSL_EXPIRY",
            notification_stage="0D",
            hostname="app.example.com",
            asset_code="AST-1",
            expiry_date_iso="2026-12-22",
        )
        self.assertIn("SSL Expires Today", payload["title"])
        self.assertEqual(payload["url"], "/ssl")

    def test_redact_push_secrets_removes_sensitive_values(self):
        raw = "error p256dh=SECRETKEY123 auth=AUTHSEC999 Bearer abcdef123 https://fcm.googleapis.com/fcm/send/abcdefghijklmnopqrstuvwxyz1234"
        cleaned = redact_push_secrets(raw)
        self.assertNotIn("SECRETKEY123", cleaned)
        self.assertNotIn("AUTHSEC999", cleaned)
        self.assertNotIn("abcdef123", cleaned)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz1234", cleaned)


class TestPushClientAndPreviewIsolation(unittest.TestCase):
    """Static verification of client SW rules and strict Preview mock isolation."""

    def test_service_worker_and_push_client_security_invariants(self):
        sw_src = (REPO_ROOT / "app/static/js/sw.js").read_text(encoding="utf-8")
        self.assertIn("ALLOWED_PATH_PREFIXES", sw_src)
        self.assertIn("sanitizeTargetUrl", sw_src)
        self.assertIn("showNotification", sw_src)
        self.assertIn("notificationclick", sw_src)

        push_src = (REPO_ROOT / "app/static/js/modules/push.js").read_text(encoding="utf-8")
        self.assertIn("isMockMode()", push_src)
        self.assertIn("PERMISSION_DENIED", push_src)
        self.assertIn("requestPermissionUserInitiated", push_src)
        # Ensure permission is never requested automatically at module load
        self.assertNotIn("DOMContentLoaded", push_src)

        # Mirror check for public/
        self.assertEqual(push_src, (REPO_ROOT / "public/static/js/modules/push.js").read_text(encoding="utf-8"))
        notif_src = (REPO_ROOT / "app/static/js/modules/notifications.js").read_text(encoding="utf-8")
        self.assertEqual(notif_src, (REPO_ROOT / "public/static/js/modules/notifications.js").read_text(encoding="utf-8"))
        settings_src = (REPO_ROOT / "app/static/js/modules/settings.js").read_text(encoding="utf-8")
        self.assertEqual(settings_src, (REPO_ROOT / "public/static/js/modules/settings.js").read_text(encoding="utf-8"))
        self.assertIn("NOT_SUPPORTED", push_src)
        self.assertIn("NOT_SUPPORTED", notif_src)
        self.assertIn("NOT_SUPPORTED", settings_src)
        self.assertIn("decodeURIComponent", sw_src)

    def test_prompt_12_1_schema_service_and_worker_invariants(self):
        model_src = (REPO_ROOT / "app/models/push_notification.py").read_text(encoding="utf-8")
        mig_0010_src = (REPO_ROOT / "migrations/versions/0010_web_push_notifications.py").read_text(encoding="utf-8")
        mig_0011_src = (REPO_ROOT / "migrations/versions/0011_web_push_xor_constraints.py").read_text(encoding="utf-8")
        svc_src = (REPO_ROOT / "app/services/push_delivery_service.py").read_text(encoding="utf-8")
        worker_src = (REPO_ROOT / "notification_worker.py").read_text(encoding="utf-8")
        wb_src = (REPO_ROOT / "app/services/workbook_service.py").read_text(encoding="utf-8")

        # Historical 0010 must remain intact
        self.assertIn("ck_push_sub_owner_required", mig_0010_src)
        self.assertNotIn("ck_push_delivery_source_xor_event", mig_0010_src)

        # 0011 must revise 0010, validate existing rows, and enforce both XOR checks
        self.assertIn('down_revision = "0010_web_push_notifications"', mig_0011_src)
        self.assertIn("_validate_existing_rows", mig_0011_src)
        for constraint_name in ("ck_push_sub_owner_xor", "ck_push_delivery_source_xor_event"):
            self.assertIn(constraint_name, model_src)
            self.assertIn(constraint_name, mig_0011_src)

        self.assertIn("resolve_and_validate_push_endpoint", svc_src)
        self.assertIn('kwargs["allow_redirects"] = False', svc_src)
        self.assertIn("WORKER_INTERRUPTED_UNCERTAIN", svc_src)
        self.assertIn("purge_workbook_push_deliveries", svc_src)
        self.assertIn("purge_workbook_push_deliveries", wb_src)
        self.assertIn("stop_event=stop_event", worker_src)
        self.assertNotIn("_find_matching_active_contact_for_user", svc_src)

    def test_no_mock_markers_in_app_or_migrations(self):
        for rel in (
            "app/models/push_notification.py",
            "app/services/push_notification_core.py",
            "app/services/push_delivery_service.py",
            "app/routes/push_notifications.py",
            "migrations/versions/0010_web_push_notifications.py",
            "migrations/versions/0011_web_push_xor_constraints.py",
        ):
            src = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("RI_PREVIEW_CONFIG", src, rel)
            self.assertNotIn("DEMO / MOCK DATA", src, rel)

    def test_preview_mocks_contain_demo_labels_and_no_real_sw_registration(self):
        mock_data = (REPO_ROOT / "public/preview/mock-data.js").read_text(encoding="utf-8")
        mock_api = (REPO_ROOT / "public/preview/mock-api.js").read_text(encoding="utf-8")
        self.assertIn("pushSubscriptions", mock_data)
        self.assertIn("pushDeliveries", mock_data)
        self.assertIn("/api/push/subscriptions", mock_api)
        self.assertIn("/api/push/deliveries", mock_api)
        self.assertNotIn("serviceWorker.register", mock_api)
        self.assertNotIn("VAPID_PRIVATE_KEY", mock_data)


@unittest.skipUnless(HAS_FULL_STACK, "Requires Flask, SQLAlchemy, cryptography, and full Python requirements.")
class TestWebPushIntegrationStack(unittest.TestCase):
    """End-to-end mocked Web Push integration tests covering DB, auth, worker, and retention."""

    def setUp(self):
        from cryptography.fernet import Fernet
        from app import create_app
        from app.extensions import db
        from app.models.asset import Asset
        from app.models.access import AssetAccessAssignment
        from app.models.notification import NotificationLog
        from app.models.user import User, UserRole
        from app.models.workbook import Workbook, WorkbookState
        from app.services.retention_service import stamp_retention_fields
        from app.utils.time_utils import utc_now

        self.fernet_key = Fernet.generate_key().decode("ascii")
        self.app = create_app("testing")
        self.app.config.update(
            WTF_CSRF_ENABLED=False,
            SKIP_AUTO_PURGE_BEFORE_REQUEST=True,
            VAPID_PUBLIC_KEY=_valid_b64url(65, 2),
            VAPID_PRIVATE_KEY=_valid_b64url(32, 3),
            VAPID_SUBJECT="mailto:alerts@example.com",
            PUSH_ENCRYPTION_KEY=self.fernet_key,
            PUSH_REQUIRE_HTTPS=False,
        )
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        self.db = db

        meta = stamp_retention_fields(utc_now())
        self.admin = User(
            email="admin@example.com",
            full_name="Admin User",
            role=UserRole.ADMIN.value,
            is_active=True,
            **meta,
        )
        self.admin.set_password("StrongPass123!")

        self.viewer = User(
            email="viewer@example.com",
            full_name="Viewer User",
            role=UserRole.VIEWER.value,
            is_active=True,
            **meta,
        )
        self.viewer.set_password("StrongPass123!")

        self.db.session.add_all([self.admin, self.viewer])
        self.db.session.flush()

        self.wb = Workbook(
            original_filename="test.xlsx",
            stored_filename="test.xlsx",
            sha256_hash="0" * 64,
            state=WorkbookState.ACTIVE.value,
            is_active=True,
            **meta,
        )
        self.db.session.add(self.wb)
        self.db.session.flush()

        today = date.today()
        self.asset_a = Asset(
            workbook_id=self.wb.id,
            asset_id="AST-A",
            domain_or_subdomain="a.example.com",
            domain_expiry_date=today + timedelta(days=10),
            ssl_expiry_date=today + timedelta(days=5),
            **meta,
        )
        self.asset_b = Asset(
            workbook_id=self.wb.id,
            asset_id="AST-B",
            domain_or_subdomain="b.example.com",
            domain_expiry_date=today + timedelta(days=10),
            ssl_expiry_date=today + timedelta(days=5),
            **meta,
        )
        self.db.session.add_all([self.asset_a, self.asset_b])
        self.db.session.flush()

        # Viewer only gets AST-A
        self.db.session.add(
            AssetAccessAssignment(
                user_id=self.viewer.id,
                asset_code="AST-A",
                **meta,
            )
        )
        self.rem_a = NotificationLog(
            asset_id=self.asset_a.id,
            notification_type="SSL_EXPIRY",
            expiry_cycle=f"SSL:{self.asset_a.ssl_expiry_date.isoformat()}",
            notification_stage="5D",
            channel="DASHBOARD",
            recipient="dashboard",
            delivery_status="PENDING",
            **meta,
        )
        self.rem_b = NotificationLog(
            asset_id=self.asset_b.id,
            notification_type="DOMAIN_EXPIRY",
            expiry_cycle=f"DOMAIN:{self.asset_b.domain_expiry_date.isoformat()}",
            notification_stage="10D",
            channel="DASHBOARD",
            recipient="dashboard",
            delivery_status="PENDING",
            **meta,
        )
        self.db.session.add_all([self.rem_a, self.rem_b])
        self.db.session.commit()

    def tearDown(self):
        self.db.session.remove()
        self.db.drop_all()
        self.ctx.pop()

    def test_subscription_ownership_dedup_and_secret_hiding(self):
        from app.services.push_delivery_service import (
            PushAccessError,
            create_or_update_subscription,
            delete_subscription,
            set_subscription_enabled,
        )

        payload = _sample_sub_payload("https://fcm.googleapis.com/fcm/send/owner-test-token")
        sub, created = create_or_update_subscription(self.viewer, payload)
        self.assertTrue(created)
        serialized = sub.to_dict()
        self.assertNotIn("encrypted_endpoint", serialized)
        self.assertNotIn("encrypted_subscription_keys", serialized)
        self.assertNotIn("p256dh", json.dumps(serialized))

        # Re-submitting same endpoint by same user updates instead of duplicating
        sub2, created2 = create_or_update_subscription(self.viewer, payload)
        self.assertFalse(created2)
        self.assertEqual(sub.id, sub2.id)

        # Another user cannot hijack the same endpoint
        with self.assertRaises(PushAccessError):
            create_or_update_subscription(self.admin, payload)

        # Admin cannot toggle enable state of another user's subscription
        with self.assertRaises(PushAccessError):
            set_subscription_enabled(self.admin, sub.id, False)

        # Owner can disable and delete
        updated = set_subscription_enabled(self.viewer, sub.id, False)
        self.assertFalse(updated.is_enabled)
        delete_subscription(self.viewer, sub.id)

    def test_asset_scope_dedup_success_and_410_expiration(self):
        from app.models.push_notification import PushDeliveryRecord, PushSubscription
        from app.services.push_delivery_service import (
            create_or_update_subscription,
            process_push_delivery_cycle,
        )

        sub, _ = create_or_update_subscription(
            self.viewer,
            _sample_sub_payload("https://fcm.googleapis.com/fcm/send/viewer-scope-token"),
        )
        calls = []

        def fake_ok_sender(sub_info, payload_dict, **_kwargs):
            calls.append((sub_info["endpoint"], payload_dict["title"]))
            return 201, "Accepted"

        res1 = process_push_delivery_cycle(worker_id="w1", sender_fn=fake_ok_sender)
        # Viewer only has access to AST-A (SSL), NOT AST-B (DOMAIN)
        self.assertEqual(res1["enqueued"], 1)
        self.assertEqual(res1["sent"], 1)
        self.assertEqual(len(calls), 1)
        self.assertIn("a.example.com", calls[0][1])

        # Second cycle does NOT duplicate delivery records
        res2 = process_push_delivery_cycle(worker_id="w1", sender_fn=fake_ok_sender)
        self.assertEqual(res2["enqueued"], 0)
        self.assertEqual(res2["claimed"], 0)

        # Simulate 410 Gone on a second device -> marks delivery & subscription EXPIRED
        sub_exp, _ = create_or_update_subscription(
            self.admin,
            _sample_sub_payload("https://fcm.googleapis.com/fcm/send/expired-device-token"),
        )

        def fake_410_sender(*_args, **_kwargs):
            return 410, "Gone"

        res3 = process_push_delivery_cycle(worker_id="w2", sender_fn=fake_410_sender)
        self.assertGreaterEqual(res3["expired"], 1)
        fresh_sub = self.db.session.get(PushSubscription, sub_exp.id)
        self.assertEqual(fresh_sub.status, SUB_STATUS_EXPIRED)
        self.assertGreaterEqual(PushDeliveryRecord.query.filter_by(subscription_id=sub_exp.id, delivery_status=PUSH_STATUS_EXPIRED).count(), 1)

    def test_renewal_cancellation_isolates_domain_and_ssl_and_retention_purges(self):
        from app.models.push_notification import PushDeliveryRecord, PushSubscription
        from app.services.push_delivery_service import (
            cancel_old_cycle_push_deliveries,
            create_or_update_subscription,
            enqueue_push_deliveries_for_active_reminders,
        )
        from app.services.retention_service import purge_expired_data
        from app.utils.time_utils import utc_now

        sub, _ = create_or_update_subscription(
            self.admin,
            _sample_sub_payload("https://fcm.googleapis.com/fcm/send/admin-retention-token"),
        )
        enqueue_push_deliveries_for_active_reminders()
        self.assertEqual(PushDeliveryRecord.query.count(), 2)

        # Approving SSL renewal on AST-A must cancel AST-A SSL only, not AST-B DOMAIN
        cancelled = cancel_old_cycle_push_deliveries(
            self.asset_a.id,
            "SSL",
            date.today() + timedelta(days=90),
        )
        self.assertEqual(cancelled, 1)
        dom_row = PushDeliveryRecord.query.filter_by(asset_id=self.asset_b.id, notification_type="DOMAIN_EXPIRY").first()
        self.assertEqual(dom_row.delivery_status, "PENDING")

        # 10-day retention purge removes expired subscriptions and deliveries
        past = utc_now() - timedelta(minutes=5)
        sub.expires_at = past
        dom_row.expires_at = past
        self.db.session.commit()
        purged = purge_expired_data(compact_db=False)
        self.assertGreaterEqual(purged["push_subscriptions_purged"], 1)
        self.assertGreaterEqual(purged["push_deliveries_purged"], 1)
        self.assertIsNone(self.db.session.get(PushSubscription, sub.id))

    def test_db_xor_constraints_for_owner_and_delivery_source(self):
        from sqlalchemy.exc import IntegrityError
        from app.models.contact import AuthorisedContact
        from app.models.push_notification import PushDeliveryRecord, PushSubscription
        from app.services.retention_service import stamp_retention_fields
        from app.utils.time_utils import utc_now

        meta = stamp_retention_fields(utc_now())
        contact = AuthorisedContact(
            contact_name="Ops Contact",
            email_address="ops@example.com",
            role="NOTIFY_ONLY",
            is_active=True,
            email_verified=True,
            email_verified_at=utc_now(),
            email_notifications_enabled=True,
            **meta,
        )
        self.db.session.add(contact)
        self.db.session.flush()

        # Both user_id and contact_id set -> rejected
        with self.assertRaises(IntegrityError):
            with self.db.session.begin_nested():
                self.db.session.add(
                    PushSubscription(
                        user_id=self.admin.id,
                        contact_id=contact.id,
                        endpoint_hash="a" * 64,
                        encrypted_endpoint="enc-ep",
                        encrypted_subscription_keys="enc-k",
                        device_label="bad-both",
                        subscription_expires_at=meta["expires_at"],
                        **meta,
                    )
                )
                self.db.session.flush()

        # Neither user_id nor contact_id set -> rejected
        with self.assertRaises(IntegrityError):
            with self.db.session.begin_nested():
                self.db.session.add(
                    PushSubscription(
                        user_id=None,
                        contact_id=None,
                        endpoint_hash="b" * 64,
                        encrypted_endpoint="enc-ep",
                        encrypted_subscription_keys="enc-k",
                        device_label="bad-neither",
                        subscription_expires_at=meta["expires_at"],
                        **meta,
                    )
                )
                self.db.session.flush()

        valid_sub = PushSubscription(
            user_id=self.admin.id,
            contact_id=None,
            endpoint_hash="c" * 64,
            encrypted_endpoint="enc-ep",
            encrypted_subscription_keys="enc-k",
            device_label="ok",
            subscription_expires_at=meta["expires_at"],
            **meta,
        )
        self.db.session.add(valid_sub)
        self.db.session.flush()

        # Both source_notification_id and event_key set -> rejected
        with self.assertRaises(IntegrityError):
            with self.db.session.begin_nested():
                self.db.session.add(
                    PushDeliveryRecord(
                        source_notification_id=self.rem_a.id,
                        event_key="evt:dup",
                        subscription_id=valid_sub.id,
                        user_id=self.admin.id,
                        notification_type="SSL_EXPIRY",
                        expiry_cycle="SSL:2026-12-30",
                        notification_stage="5D",
                        title="T",
                        body_preview="B",
                        target_url="/ssl",
                        **meta,
                    )
                )
                self.db.session.flush()

        # Neither source_notification_id nor event_key set -> rejected
        with self.assertRaises(IntegrityError):
            with self.db.session.begin_nested():
                self.db.session.add(
                    PushDeliveryRecord(
                        source_notification_id=None,
                        event_key=None,
                        subscription_id=valid_sub.id,
                        user_id=self.admin.id,
                        notification_type="SSL_EXPIRY",
                        expiry_cycle="SSL:2026-12-30",
                        notification_stage="5D",
                        title="T",
                        body_preview="B",
                        target_url="/ssl",
                        **meta,
                    )
                )
                self.db.session.flush()

    def test_owner_only_delete_and_contact_eligibility(self):
        from app.models.contact import AuthorisedContact
        from app.services.push_delivery_service import (
            PushAccessError,
            create_or_update_contact_subscription,
            create_or_update_subscription,
            delete_subscription,
            resolve_eligible_push_subscriptions,
        )
        from app.services.retention_service import stamp_retention_fields
        from app.utils.time_utils import utc_now

        sub, _ = create_or_update_subscription(
            self.viewer,
            _sample_sub_payload("https://fcm.googleapis.com/fcm/send/viewer-only-del"),
        )
        # Admin cannot delete another user's subscription
        with self.assertRaises(PushAccessError):
            delete_subscription(self.admin, sub.id)

        meta = stamp_retention_fields(utc_now())
        unverified = AuthorisedContact(
            contact_name="Unverified Contact",
            email_address="unv@example.com",
            role="NOTIFY_ONLY",
            is_active=True,
            email_verified=False,
            email_notifications_enabled=True,
            **meta,
        )
        self.db.session.add(unverified)
        self.db.session.flush()
        with self.assertRaises(PushAccessError):
            create_or_update_contact_subscription(
                unverified,
                _sample_sub_payload("https://fcm.googleapis.com/fcm/send/unv-contact"),
            )

        verified = AuthorisedContact(
            contact_name="Verified Contact",
            email_address="ver@example.com",
            role="NOTIFY_ONLY",
            is_active=True,
            email_verified=True,
            email_verified_at=utc_now(),
            email_notifications_enabled=True,
            **meta,
        )
        self.db.session.add(verified)
        self.db.session.flush()
        c_sub, _ = create_or_update_contact_subscription(
            verified,
            _sample_sub_payload("https://fcm.googleapis.com/fcm/send/ver-contact"),
        )
        self.assertIsNone(c_sub.user_id)
        self.assertEqual(c_sub.contact_id, verified.id)
        # Without asset assignment, contact is excluded for AST-A
        eligible_a = resolve_eligible_push_subscriptions(asset_code="AST-A")
        self.assertNotIn(c_sub.id, [s.id for s in eligible_a])

    def test_pre_send_dns_ssrf_block_redirect_and_interruption_recovery(self):
        import socket
        from app.models.push_notification import PushDeliveryRecord
        from app.services.push_delivery_service import (
            create_or_update_subscription,
            process_push_delivery_cycle,
            purge_workbook_push_deliveries,
        )

        def _make_resolver(ips):
            def _resolve(_host, _port=443, type=socket.SOCK_STREAM):  # noqa: A002
                return [
                    (socket.AF_INET6 if ":" in ip else socket.AF_INET, type, 6, "", (ip, _port))
                    for ip in ips
                ]
            return _resolve

        create_or_update_subscription(
            self.admin,
            _sample_sub_payload("https://fcm.googleapis.com/fcm/send/ssrf-dns-test"),
        )
        invoked = []

        def _should_not_run(*_args, **_kwargs):
            invoked.append(True)
            return 201, "Accepted"

        res_blocked = process_push_delivery_cycle(
            worker_id="w-ssrf",
            sender_fn=_should_not_run,
            dns_resolver=_make_resolver(["127.0.0.1"]),
        )
        self.assertEqual(invoked, [])
        self.assertGreaterEqual(res_blocked["blocked"], 1)

        # Redirect response (302) fails terminally
        self.rem_b.delivery_status = "PENDING"
        PushDeliveryRecord.query.delete()
        self.db.session.commit()
        res_redir = process_push_delivery_cycle(
            worker_id="w-redir",
            sender_fn=lambda *_args, **_kwargs: (302, "Found"),
            dns_resolver=_make_resolver(["142.250.190.46"]),
        )
        self.assertGreaterEqual(res_redir["failed"], 1)
        self.assertTrue(
            PushDeliveryRecord.query.filter_by(error_code="HTTP_302_REDIRECT_BLOCKED").count() >= 1
        )

        # Workbook purge clears push deliveries
        removed = purge_workbook_push_deliveries(self.wb.id)
        self.db.session.commit()
        self.assertGreaterEqual(removed, 1)
        self.assertEqual(PushDeliveryRecord.query.filter_by(workbook_id=self.wb.id).count(), 0)

        # Mid-dispatch KeyboardInterrupt marks record uncertain FAILED with claim_token=None
        def _interrupt(*_args, **_kwargs):
            raise KeyboardInterrupt("simulated SIGTERM")

        with self.assertRaises(KeyboardInterrupt):
            process_push_delivery_cycle(
                worker_id="w-int",
                sender_fn=_interrupt,
                dns_resolver=_make_resolver(["142.250.190.46"]),
            )
        interrupted = PushDeliveryRecord.query.filter_by(error_code="WORKER_INTERRUPTED_UNCERTAIN").first()
        self.assertIsNotNone(interrupted)
        self.assertTrue(interrupted.uncertain_outcome)
        self.assertIsNone(interrupted.claim_token)


if __name__ == "__main__":
    unittest.main()
