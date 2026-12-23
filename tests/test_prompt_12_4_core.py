"""Pure-stdlib unit tests for Prompt 12.4 core workbook, custom-field, and AI chat modules."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_standalone(mod_name: str, rel_path: str):
    path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(mod_name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


_schema_mod = _load_standalone("workbook_schema_core_standalone", "app/services/workbook_schema_core.py")
_chat_core_mod = _load_standalone("chat_processing_core_standalone", "app/services/chat_processing_core.py")

# Load gemini_chat_service without importing app/__init__.py (which needs python-dotenv)
_saved_modules = {k: sys.modules.get(k) for k in ("app", "app.services", "app.services.chat_processing_core")}
try:
    if "app" not in sys.modules:
        _app_pkg = types.ModuleType("app")
        _app_pkg.__path__ = []
        sys.modules["app"] = _app_pkg
    if "app.services" not in sys.modules:
        _svc_pkg = types.ModuleType("app.services")
        _svc_pkg.__path__ = []
        sys.modules["app.services"] = _svc_pkg
    sys.modules["app.services.chat_processing_core"] = _chat_core_mod
    gemini_chat_service = _load_standalone("gemini_chat_service_standalone", "app/services/gemini_chat_service.py")
finally:
    for _k, _v in _saved_modules.items():
        if _v is None:
            sys.modules.pop(_k, None)
        else:
            sys.modules[_k] = _v

DEFAULT_GEMINI_CHAT_MODEL = _chat_core_mod.DEFAULT_GEMINI_CHAT_MODEL
PROHIBITED_MODELS = _chat_core_mod.PROHIBITED_MODELS
PROV_IMPORTED = _chat_core_mod.PROV_IMPORTED
PROV_INCONCLUSIVE = _chat_core_mod.PROV_INCONCLUSIVE
PROV_PENDING = _chat_core_mod.PROV_PENDING
PROV_UNAVAILABLE = _chat_core_mod.PROV_UNAVAILABLE
PROV_VERIFIED = _chat_core_mod.PROV_VERIFIED
build_asset_provenance_summary = _chat_core_mod.build_asset_provenance_summary
build_conversation_turns = _chat_core_mod.build_conversation_turns
build_message_idempotency_key = _chat_core_mod.build_message_idempotency_key
build_system_instruction = _chat_core_mod.build_system_instruction
classify_gemini_http_error = _chat_core_mod.classify_gemini_http_error
compute_chat_retry_backoff_seconds = _chat_core_mod.compute_chat_retry_backoff_seconds
is_renewal_completion_claim = _chat_core_mod.is_renewal_completion_claim
resolve_gemini_model = _chat_core_mod.resolve_gemini_model
sanitize_chat_error = _chat_core_mod.sanitize_chat_error

AUTO_RENEW_NO = _schema_mod.AUTO_RENEW_NO
AUTO_RENEW_UNKNOWN = _schema_mod.AUTO_RENEW_UNKNOWN
AUTO_RENEW_YES = _schema_mod.AUTO_RENEW_YES
CUSTOM_FIELD_STATUS_APPROVED = _schema_mod.CUSTOM_FIELD_STATUS_APPROVED
CUSTOM_FIELD_STATUS_DETECTED = _schema_mod.CUSTOM_FIELD_STATUS_DETECTED
DOMAIN_STATUS_ACTIVE = _schema_mod.DOMAIN_STATUS_ACTIVE
DOMAIN_STATUS_EXPIRED = _schema_mod.DOMAIN_STATUS_EXPIRED
DOMAIN_STATUS_RENEWAL_PROGRESS = _schema_mod.DOMAIN_STATUS_RENEWAL_PROGRESS
DOMAIN_STATUS_RENEWAL_UPCOMING = _schema_mod.DOMAIN_STATUS_RENEWAL_UPCOMING
DOMAIN_STATUS_UNKNOWN = _schema_mod.DOMAIN_STATUS_UNKNOWN
can_enable_custom_field_monitoring = _schema_mod.can_enable_custom_field_monitoring
extract_registered_root_domain = _schema_mod.extract_registered_root_domain
is_subdomain_of_root = _schema_mod.is_subdomain_of_root
make_custom_field_key = _schema_mod.make_custom_field_key
normalize_domain_auto_renew = _schema_mod.normalize_domain_auto_renew
normalize_domain_renewal_status = _schema_mod.normalize_domain_renewal_status
split_combined_domain_auto_renew_and_status = _schema_mod.split_combined_domain_auto_renew_and_status
validate_custom_field_value = _schema_mod.validate_custom_field_value


class TestWorkbookSchemaCore(unittest.TestCase):
    def test_extract_registered_root_domain_standard_and_multilabel_ccsld(self):
        cases = {
            "iae.education": "iae.education",
            "nba.iae.education": "iae.education",
            "nirf-analyzer.iae.education": "iae.education",
            "admissions.rsat.in": "rsat.in",
            "kupa.kabconsultants.com": "kabconsultants.com",
            "https://portal.college.edu.in/login?x=1": "college.edu.in",
            "www.dept.ac.in": "dept.ac.in",
            "shop.example.co.in": "example.co.in",
            "app.service.co.uk": "service.co.uk",
            "api.example.com.au": "example.com.au",
            "*.sub.iae.education": "iae.education",
            "127.0.0.1": None,
            "localhost": None,
            "co.in": None,
            "": None,
            None: None,
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(extract_registered_root_domain(raw), expected)

    def test_is_subdomain_of_root(self):
        self.assertTrue(is_subdomain_of_root("nba.iae.education", "iae.education"))
        self.assertFalse(is_subdomain_of_root("iae.education", "iae.education"))
        self.assertFalse(is_subdomain_of_root("other.example.com", "iae.education"))

    def test_split_combined_auto_renew_does_not_imply_active(self):
        only_auto_on = split_combined_domain_auto_renew_and_status("Auto-Renew ON")
        self.assertEqual(only_auto_on["domain_auto_renew"], AUTO_RENEW_YES)
        self.assertEqual(only_auto_on["domain_renewal_status"], DOMAIN_STATUS_UNKNOWN)
        self.assertEqual(only_auto_on["original_combined_value"], "Auto-Renew ON")

        upcoming = split_combined_domain_auto_renew_and_status("Auto-Renew Enabled / Renewal Upcoming")
        self.assertEqual(upcoming["domain_auto_renew"], AUTO_RENEW_YES)
        self.assertEqual(upcoming["domain_renewal_status"], DOMAIN_STATUS_RENEWAL_UPCOMING)
        self.assertFalse(upcoming["renewal_in_progress"])

        progress = split_combined_domain_auto_renew_and_status("Manual - Renewal in Progress")
        self.assertEqual(progress["domain_auto_renew"], AUTO_RENEW_NO)
        self.assertEqual(progress["domain_renewal_status"], DOMAIN_STATUS_RENEWAL_PROGRESS)
        self.assertTrue(progress["renewal_in_progress"])

        expired = split_combined_domain_auto_renew_and_status("Auto-Renew ON | Active | Expired")
        self.assertEqual(expired["domain_auto_renew"], AUTO_RENEW_YES)
        self.assertEqual(expired["domain_renewal_status"], DOMAIN_STATUS_EXPIRED)

        empty = split_combined_domain_auto_renew_and_status("   ")
        self.assertEqual(empty["domain_auto_renew"], AUTO_RENEW_UNKNOWN)
        self.assertEqual(empty["domain_renewal_status"], DOMAIN_STATUS_UNKNOWN)
        self.assertIsNone(empty["original_combined_value"])

        active_off = split_combined_domain_auto_renew_and_status("Auto-Renew OFF / Active")
        self.assertEqual(active_off["domain_auto_renew"], AUTO_RENEW_NO)
        self.assertEqual(active_off["domain_renewal_status"], DOMAIN_STATUS_ACTIVE)

    def test_separate_normalizers(self):
        self.assertEqual(normalize_domain_auto_renew(True), AUTO_RENEW_YES)
        self.assertEqual(normalize_domain_auto_renew(False), AUTO_RENEW_NO)
        self.assertEqual(normalize_domain_auto_renew("disabled"), AUTO_RENEW_NO)
        self.assertEqual(normalize_domain_auto_renew("N/A"), AUTO_RENEW_UNKNOWN)

        self.assertEqual(normalize_domain_renewal_status("RENEWAL_PROGRESS"), DOMAIN_STATUS_RENEWAL_PROGRESS)
        self.assertEqual(normalize_domain_renewal_status("Expiring soon"), DOMAIN_STATUS_RENEWAL_UPCOMING)
        self.assertEqual(normalize_domain_renewal_status("Overdue"), DOMAIN_STATUS_EXPIRED)
        self.assertEqual(normalize_domain_renewal_status("Active"), DOMAIN_STATUS_ACTIVE)
        self.assertEqual(normalize_domain_renewal_status("TBD"), DOMAIN_STATUS_UNKNOWN)

    def test_custom_field_key_and_all_nine_types(self):
        self.assertEqual(make_custom_field_key("Annual Budget (INR)"), "annual_budget_inr")

        ok, slots, err = validate_custom_field_value("Hello team", "text")
        self.assertTrue(ok, err)
        self.assertEqual(slots["value_text"], "Hello team")

        ok, slots, _ = validate_custom_field_value("1,250", "number")
        self.assertTrue(ok)
        self.assertEqual(slots["value_number"], 1250.0)
        self.assertFalse(validate_custom_field_value("12.5", "number")[0])

        ok, slots, _ = validate_custom_field_value("19.995", "decimal")
        self.assertTrue(ok)
        self.assertEqual(slots["value_number"], 20.0)

        ok, slots, _ = validate_custom_field_value("INR 14,500.50", "currency")
        self.assertTrue(ok)
        self.assertEqual(slots["value_number"], 14500.5)

        ok, slots, _ = validate_custom_field_value("31/03/2027", "date")
        self.assertTrue(ok)
        self.assertEqual(slots["value_date"], "2027-03-31")
        ok, slots, _ = validate_custom_field_value(dt.date(2027, 4, 15), "date")
        self.assertTrue(ok)
        self.assertEqual(slots["value_date"], "2027-04-15")
        self.assertFalse(validate_custom_field_value("not-a-date", "date")[0])

        ok, slots, _ = validate_custom_field_value("2027-03-31T14:30:00Z", "datetime")
        self.assertTrue(ok)
        self.assertEqual(slots["value_datetime_iso"], "2027-03-31T14:30:00")
        self.assertEqual(slots["value_date"], "2027-03-31")

        ok, slots, _ = validate_custom_field_value("Yes", "boolean")
        self.assertTrue(ok)
        self.assertIs(slots["value_bool"], True)
        ok, slots, _ = validate_custom_field_value("0", "boolean")
        self.assertTrue(ok)
        self.assertIs(slots["value_bool"], False)

        ok, slots, _ = validate_custom_field_value("https://example.org/docs", "url")
        self.assertTrue(ok)
        self.assertFalse(validate_custom_field_value("javascript:alert(1)", "url")[0])

        ok, slots, _ = validate_custom_field_value("tier-1", "select", allowed_options=["Tier-1", "Tier-2"])
        self.assertTrue(ok)
        self.assertEqual(slots["value_text"], "Tier-1")
        self.assertFalse(validate_custom_field_value("Tier-3", "select", allowed_options=["Tier-1", "Tier-2"])[0])

    def test_custom_field_monitoring_gate(self):
        # Blocked when not approved
        ok, _ = can_enable_custom_field_monitoring(
            data_type="date",
            status=CUSTOM_FIELD_STATUS_DETECTED,
            monitoring_purpose="Vendor contract review",
            verification_method="Manual review",
            notification_rules={"lead_days": [30, 7]},
        )
        self.assertFalse(ok)

        # Blocked when non-date type
        ok, _ = can_enable_custom_field_monitoring(
            data_type="text",
            status=CUSTOM_FIELD_STATUS_APPROVED,
            monitoring_purpose="Vendor contract review",
            verification_method="Manual review",
            notification_rules={"lead_days": [30]},
        )
        self.assertFalse(ok)

        # Blocked when missing purpose / verification method / notification rules
        ok, _ = can_enable_custom_field_monitoring(
            data_type="date",
            status=CUSTOM_FIELD_STATUS_APPROVED,
            monitoring_purpose="",
            verification_method="Manual",
            notification_rules={"lead_days": [30]},
        )
        self.assertFalse(ok)
        ok, _ = can_enable_custom_field_monitoring(
            data_type="date",
            status=CUSTOM_FIELD_STATUS_APPROVED,
            monitoring_purpose="Contract check",
            verification_method="",
            notification_rules={"lead_days": [30]},
        )
        self.assertFalse(ok)
        ok, _ = can_enable_custom_field_monitoring(
            data_type="date",
            status=CUSTOM_FIELD_STATUS_APPROVED,
            monitoring_purpose="Contract check",
            verification_method="Manual",
            notification_rules={},
        )
        self.assertFalse(ok)

        # Allowed only when ALL explicit admin criteria are present
        ok, msg = can_enable_custom_field_monitoring(
            data_type="datetime",
            status=CUSTOM_FIELD_STATUS_APPROVED,
            monitoring_purpose="Vendor contract review",
            verification_method="Admin attestation",
            notification_rules={"lead_days": [30, 7]},
        )
        self.assertTrue(ok)
        self.assertEqual(msg, "OK")


class TestChatProcessingCore(unittest.TestCase):
    def test_model_resolution_blocks_deprecated(self):
        self.assertEqual(DEFAULT_GEMINI_CHAT_MODEL, "gemini-helium")
        self.assertEqual(resolve_gemini_model(None), "gemini-helium")
        self.assertEqual(resolve_gemini_model(""), "gemini-helium")
        for bad in PROHIBITED_MODELS:
            self.assertEqual(resolve_gemini_model(bad), "gemini-helium")
        self.assertEqual(resolve_gemini_model("gemini-helium"), "gemini-helium")

    def test_idempotency_key_and_backoff(self):
        k1 = build_message_idempotency_key(
            owner_scope="user:1",
            conversation_uid="conv-a",
            client_request_id="req-123",
            message_text="hello",
        )
        k2 = build_message_idempotency_key(
            owner_scope="user:1",
            conversation_uid="conv-a",
            client_request_id="req-123",
            message_text="hello modified",
        )
        k3 = build_message_idempotency_key(
            owner_scope="user:2",
            conversation_uid="conv-a",
            client_request_id="req-123",
            message_text="hello",
        )
        self.assertEqual(k1, k2)
        self.assertNotEqual(k1, k3)

        self.assertEqual(compute_chat_retry_backoff_seconds(1, base_seconds=30, max_seconds=300), 30)
        self.assertEqual(compute_chat_retry_backoff_seconds(2, base_seconds=30, max_seconds=300), 60)
        self.assertEqual(compute_chat_retry_backoff_seconds(10, base_seconds=30, max_seconds=300), 300)

    def test_renewal_claim_detection_ignores_questions(self):
        self.assertTrue(is_renewal_completion_claim("We renewed iae.education yesterday."))
        self.assertTrue(is_renewal_completion_claim("The SSL certificate renewal is done for nba.iae.education"))
        self.assertFalse(is_renewal_completion_claim("Has iae.education been renewed yet?"))
        self.assertFalse(is_renewal_completion_claim("When does nba.iae.education expire?"))
        self.assertFalse(is_renewal_completion_claim("Hello, show me upcoming SSL expiries."))

    def test_error_classification_and_secret_redaction(self):
        code, retryable, _ = classify_gemini_http_error(429, "quota exceeded")
        self.assertEqual(code, "RATE_LIMITED")
        self.assertTrue(retryable)

        code, retryable, _ = classify_gemini_http_error(503, "backend unavailable")
        self.assertEqual(code, "UPSTREAM_503")
        self.assertTrue(retryable)

        code, retryable, _ = classify_gemini_http_error(401, "API key invalid")
        self.assertEqual(code, "GEMINI_AUTH_OR_CONFIG_ERROR")
        self.assertFalse(retryable)

        code, retryable, _ = classify_gemini_http_error(None, "timeout")
        self.assertEqual(code, "NETWORK_ERROR")
        self.assertTrue(retryable)

        redacted = sanitize_chat_error("Failed with AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz123456 and Bearer secret.jwt.tok")
        self.assertNotIn("AIzaSy", redacted)
        self.assertNotIn("secret.jwt.tok", redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_provenance_summary_system_instruction_and_turns(self):
        asset_v = build_asset_provenance_summary(
            {
                "asset_id": "AST-001",
                "domain_or_subdomain": "iae.education",
                "parent_registered_root_domain": "iae.education",
                "domain_verification_status": "Independently Verified",
                "ssl_verification_status": "Pending Verification",
                "domain_auto_renew": "YES",
                "domain_renewal_status": "UNKNOWN",
                "custom_fields": {"Cost Center": "EDU-100"},
            }
        )
        self.assertEqual(asset_v["domain"]["provenance"], PROV_VERIFIED)
        self.assertEqual(asset_v["ssl"]["provenance"], PROV_PENDING)

        asset_i = build_asset_provenance_summary(
            {
                "asset_id": "AST-002",
                "domain_verification_status": "Inconclusive",
                "ssl_verification_status": "Unavailable",
            }
        )
        self.assertEqual(asset_i["domain"]["provenance"], PROV_INCONCLUSIVE)
        self.assertEqual(asset_i["ssl"]["provenance"], PROV_UNAVAILABLE)

        asset_excel = build_asset_provenance_summary({"asset_id": "AST-003"})
        self.assertEqual(asset_excel["domain"]["provenance"], PROV_IMPORTED)

        sys_prompt = build_system_instruction(
            allowed_assets=[asset_v],
            custom_field_defs=[{"display_name": "Cost Center", "data_type": "text", "monitoring_enabled": False}],
            pending_cases=[{"case_code": "VER-101", "renewal_type": "SSL", "verification_status": "AWAITING_VERIFICATION"}],
            renewal_claim_note="Logged for independent verification.",
        )
        self.assertIn("INDEPENDENTLY_VERIFIED", sys_prompt)
        self.assertIn("PENDING_VERIFICATION", sys_prompt)
        self.assertIn("Auto-renew being YES does NOT prove", sys_prompt)
        self.assertIn("VER-101", sys_prompt)
        self.assertIn("Cost Center (text, not monitored)", sys_prompt)
        self.assertIn("Logged for independent verification.", sys_prompt)

        turns = build_conversation_turns(
            [
                {"message_direction": "INBOUND", "message_content": "First user msg"},
                {"message_direction": "OUTBOUND", "message_content": "First model reply"},
                {"message_direction": "INBOUND", "message_content": "Follow up"},
            ]
        )
        self.assertEqual([t["type"] for t in turns], ["user_input", "model_output", "user_input"])

    def test_gemini_chat_service_uses_store_false_and_parses_output(self):
        self.assertEqual(
            gemini_chat_service.extract_interaction_output_text({"output_text": "Direct text"}),
            "Direct text",
        )
        self.assertEqual(
            gemini_chat_service.extract_interaction_output_text(
                {
                    "steps": [
                        {"type": "user_input", "content": [{"type": "text", "text": "ignored"}]},
                        {"type": "model_output", "content": [{"type": "text", "text": "Parsed reply"}]},
                    ]
                }
            ),
            "Parsed reply",
        )

        # Missing API key must fail honestly (no fake output)
        with self.assertRaises(gemini_chat_service.GeminiChatError) as ctx:
            gemini_chat_service.call_gemini_interaction(
                api_key="",
                system_instruction="sys",
                turns=[{"type": "user_input", "content": [{"type": "text", "text": "hi"}]}],
            )
        self.assertEqual(ctx.exception.error_code, "AI_NOT_CONFIGURED")

        captured = {}

        def _fake_urlopen(req, timeout=0):
            captured["url"] = req.full_url
            captured["headers"] = {k.lower(): v for k, v in req.header_items()}
            captured["body"] = json.loads(req.data.decode("utf-8"))
            resp = MagicMock()
            resp.read.return_value = json.dumps({"id": "int-123", "output_text": "Grounded reply"}).encode("utf-8")
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            return resp

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            res = gemini_chat_service.call_gemini_interaction(
                api_key="test-key-placeholder",
                system_instruction="sys",
                turns=[{"type": "user_input", "content": [{"type": "text", "text": "status?"}]}],
                model="gemini-1.5-flash",  # must be blocked & upgraded to gemini-helium
            )
        self.assertEqual(res["text"], "Grounded reply")
        self.assertEqual(res["model"], "gemini-helium")
        self.assertEqual(captured["body"]["store"], False)
        self.assertEqual(captured["body"]["model"], "gemini-helium")
        self.assertEqual(captured["headers"]["user-agent"], "aistudio-build")
        self.assertEqual(captured["headers"]["x-goog-api-key"], "test-key-placeholder")


if __name__ == "__main__":
    unittest.main()
