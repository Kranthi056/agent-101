"""Phase 5 offline validation tests (retention coverage, secret redaction, security checks, CLI parity)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _ensure_lightweight_app_namespace() -> None:
    """When optional packages (dotenv/flask) are absent, register namespace packages so pure-stdlib modules import cleanly."""
    import importlib.util
    import types

    if importlib.util.find_spec("dotenv") is not None:
        return
    if "app" not in sys.modules:
        app_pkg = types.ModuleType("app")
        app_pkg.__path__ = [str(REPO_ROOT / "app")]
        sys.modules["app"] = app_pkg
    for sub in ("services", "utils"):
        full = f"app.{sub}"
        if full not in sys.modules:
            sub_pkg = types.ModuleType(full)
            sub_pkg.__path__ = [str(REPO_ROOT / "app" / sub)]
            sys.modules[full] = sub_pkg


_ensure_lightweight_app_namespace()


def _extract_migration_tables() -> set[str]:
    mig_dir = REPO_ROOT / "database" / "migrations"
    pattern = re.compile(r"^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?`?([a-zA-Z0-9_]+)`?", re.IGNORECASE | re.MULTILINE)
    tables: set[str] = set()
    for sql_file in sorted(mig_dir.glob("*.sql")):
        lines = [ln for ln in sql_file.read_text(encoding="utf-8", errors="replace").splitlines() if not ln.lstrip().startswith("--")]
        text = "\n".join(lines)
        for match in pattern.finditer(text):
            tables.add(match.group(1).lower())
    return tables


class TestPhase5RetentionCoverage(unittest.TestCase):
    def test_all_34_operational_tables_plus_schema_migrations_match_ddl(self) -> None:
        from app.services.retention_mysql_service import EXEMPT_METADATA_TABLES, RETENTION_TABLE_ORDER

        retention_tables = [t for t, _ in RETENTION_TABLE_ORDER]
        self.assertEqual(len(retention_tables), 34)
        self.assertEqual(len(set(retention_tables)), 34)
        self.assertEqual(EXEMPT_METADATA_TABLES, frozenset({"schema_migrations"}))

        ddl_tables = _extract_migration_tables()
        # schema_migrations is created by migration_runner.py rather than 001-007 SQL DDL
        self.assertEqual(
            ddl_tables - {"schema_migrations"},
            set(retention_tables),
            f"Mismatch between SQL migrations and RETENTION_TABLE_ORDER: "
            f"missing={sorted(ddl_tables - set(retention_tables) - {'schema_migrations'})}, "
            f"extra={sorted(set(retention_tables) - ddl_tables)}",
        )

    def test_child_before_parent_fk_order(self) -> None:
        from app.services.retention_mysql_service import RETENTION_TABLE_ORDER

        order = {t: i for i, (t, _) in enumerate(RETENTION_TABLE_ORDER)}
        self.assertLess(order["conversation_logs"], order["conversations"])
        self.assertLess(order["message_processing_jobs"], order["conversations"])
        self.assertLess(order["background_jobs"], order["monitoring_runs"])
        self.assertLess(order["monitoring_logs"], order["assets"])
        self.assertLess(order["asset_access_assignments"], order["assets"])
        self.assertLess(order["asset_access_assignments"], order["users"])
        self.assertLess(order["assets"], order["workbooks"])
        self.assertLess(order["renewal_events"], order["assets"])
        self.assertLess(order["auth_email_otps"], order["users"])
        self.assertLess(order["push_delivery_records"], order["push_subscriptions"])
        self.assertLess(order["gmail_oauth_states"], order["users"])

    def test_no_permanent_renewal_history_and_tech_keys_present(self) -> None:
        from app.services.retention_mysql_service import (
            DEFAULT_RETENTION_DAYS,
            RETENTION_TABLE_ORDER,
            TECHNICAL_SETTING_KEYS,
        )

        self.assertEqual(DEFAULT_RETENTION_DAYS, 10)
        tables = {t for t, _ in RETENTION_TABLE_ORDER}
        self.assertIn("renewal_events", tables)
        self.assertIn("audit_logs", tables)
        self.assertIn("auth_email_otps", tables)
        self.assertEqual(
            set(TECHNICAL_SETTING_KEYS),
            {
                "workbook_system_state",
                "expiry_warning_threshold_days",
                "retention_days",
                "display_timezone",
                "scheduler_enabled",
                "monitoring_daily_hour_ist",
            },
        )


class TestPhase5SecretsAndDiagnostics(unittest.TestCase):
    def test_diagnose_env_never_prints_secret_values(self) -> None:
        from scripts import diagnose_env

        secret_canary = "CANARY_SUPER_SECRET_VALUE_987654321"
        fake_env = {
            "DATABASE_BACKEND": "mysql",
            "MYSQL_PASSWORD": secret_canary,
            "SECRET_KEY": secret_canary,
            "OTP_HMAC_SECRET": secret_canary,
            "GEMINI_API_KEY": secret_canary,
            "GMAIL_OAUTH_CLIENT_SECRET": secret_canary,
            "GMAIL_TOKEN_ENCRYPTION_KEY": secret_canary,
            "VAPID_PRIVATE_KEY": secret_canary,
            "PUSH_ENCRYPTION_KEY": secret_canary,
        }
        with mock.patch.dict(os.environ, fake_env, clear=False):
            report, _ = diagnose_env.run_diagnostics(REPO_ROOT)
        serialized = json.dumps(report)
        self.assertNotIn(secret_canary, serialized)
        self.assertTrue(report["secrets_redacted"])
        self.assertEqual(report["env_keys"]["mysql"]["MYSQL_PASSWORD"]["status"], "SET")
        self.assertTrue(report["env_keys"]["mysql"]["MYSQL_PASSWORD"]["redacted"])

    def test_validate_integrations_reports_not_configured_without_simulation(self) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GEMINI_", "GMAIL_", "FIREBASE_", "FCM_", "VAPID_", "PUSH_"))}
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "validate_integrations.py")],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 2)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["simulated_success_used"])
        self.assertTrue(payload["secrets_redacted"])
        self.assertEqual(payload["overall_status"], "NOT_CONFIGURED")
        self.assertEqual(len(payload["providers"]), 5)


class TestPhase5SecurityAndCliParity(unittest.TestCase):
    def test_ssrf_blocks_loopback_private_and_metadata_targets(self) -> None:
        from app.services.website_monitor_core import validate_website_url

        for bad in (
            "http://127.0.0.1/",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/admin",
            "http://192.168.1.1/",
            "file:///etc/passwd",
            "javascript:alert(1)",
        ):
            res = validate_website_url(bad)
            self.assertFalse(res.valid, f"Expected SSRF rejection for {bad} (got {res})")

    def test_safe_app_url_rejects_unsafe_schemes(self) -> None:
        from app.services.email_notification_core import validate_safe_app_url

        for bad in ("javascript:alert(1)", "data:text/html,<script>", "ftp://example.com"):
            self.assertFalse(bool(validate_safe_app_url(bad)), f"Expected unsafe URL rejected: {bad}")

    def test_app_init_uses_once_flag_not_run_once(self) -> None:
        text = (REPO_ROOT / "app" / "__init__.py").read_text(encoding="utf-8")
        self.assertNotIn("--run-once", text)
        self.assertIn("scheduler_worker.py --once", text)

    def test_env_example_contains_phase4_8_2_otp_vars_without_secrets(self) -> None:
        text = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
        self.assertIn("OTP_HMAC_SECRET=", text)
        self.assertIn("ALLOW_LEGACY_SHA256_VERIFY=", text)
        for line in text.splitlines():
            if line.startswith(("OTP_HMAC_SECRET=", "SECRET_KEY=", "MYSQL_PASSWORD=", "GEMINI_API_KEY=")):
                self.assertEqual(line.split("=", 1)[1].strip(), "", f"Secret placeholder must be blank: {line}")

    def test_no_unparameterized_user_interpolation_in_repositories(self) -> None:
        # Verify every repository SQL execute() call avoids direct user-controlled string formatting
        # (f-strings in repos are only allowed for static table/column/placeholder lists).
        repo_dir = REPO_ROOT / "app" / "repositories"
        suspicious: list[str] = []
        bad_pattern = re.compile(r"execute\(\s*f[\"'][^\"']*WHERE[^\"']*\{(?:email|username|query|search|token|password|url|name)", re.IGNORECASE)
        for py_file in sorted(repo_dir.glob("*.py")):
            text = py_file.read_text(encoding="utf-8", errors="replace")
            for m in bad_pattern.finditer(text):
                suspicious.append(f"{py_file.name}: {m.group(0)[:80]}")
        self.assertEqual(suspicious, [], f"Potential unparameterized SQL interpolation found: {suspicious}")


class TestPhase6Hardening(unittest.TestCase):
    def test_app_init_has_prod_secret_guard_health_and_headers(self) -> None:
        text = (REPO_ROOT / "app" / "__init__.py").read_text(encoding="utf-8")
        self.assertIn('if env_name == "production" and not (os.getenv("SECRET_KEY") or "").strip():', text)
        self.assertIn('@app.route("/health", methods=["GET"])', text)
        self.assertIn("Strict-Transport-Security", text)
        self.assertIn("Permissions-Policy", text)
        self.assertIn("X-Permitted-Cross-Domain-Policies", text)
        self.assertIn("@app.errorhandler(500)", text)
        self.assertIn('{"error": "Internal server error."}', text)

    def test_gitignore_excludes_attachments_service_accounts_and_backups(self) -> None:
        gi = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        for pat in (
            "storage/attachments/*",
            "*service-account*.json",
            "*firebase-adminsdk*.json",
            "*.sql.gz",
            "backup_checksums.sha256",
        ):
            self.assertIn(pat, gi, f"Missing .gitignore safeguard: {pat}")

    def test_gunicorn_config_sets_preload_false_and_bounded_workers(self) -> None:
        import importlib.util

        cfg_path = REPO_ROOT / "deploy" / "gunicorn.conf.py"
        self.assertTrue(cfg_path.is_file())
        spec = importlib.util.spec_from_file_location("gunicorn_conf", cfg_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertFalse(mod.preload_app)
        self.assertGreaterEqual(mod.workers, 1)
        self.assertLessEqual(mod.workers, 4)

    def test_phase5_docs_use_actual_cli_commands(self) -> None:
        p51 = (REPO_ROOT / "docs" / "PHASE_5_1_LOCAL_SETUP.md").read_text(encoding="utf-8")
        p52 = (REPO_ROOT / "docs" / "PHASE_5_2_WORKFLOW_VALIDATION.md").read_text(encoding="utf-8")
        self.assertNotIn("bootstrap-admin", p51)
        self.assertNotIn("bootstrap-admin", p52)
        self.assertIn("create-admin", p51)
        self.assertIn("create-admin", p52)
        self.assertIn("upgrade --confirm-backup", p51)


if __name__ == "__main__":
    unittest.main()
