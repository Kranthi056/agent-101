"""Tests for Prompt 10 — Daily Scheduler and Expiry Calculations.

Pure-stdlib scheduling, timezone, missed-run catch-up, root-domain eligibility,
reminder-stage, expiry-cycle, and status-derivation tests execute directly in
any Python 3.11+ environment via ``importlib``.

Flask / SQLAlchemy / Alembic integration tests run when the Flask dependency
stack is installed and are explicitly skipped otherwise.
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_core_module():
    path = ROOT / "app" / "services" / "monitoring_core.py"
    spec = importlib.util.spec_from_file_location("monitoring_core_standalone", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


core = _load_core_module()

try:
    import flask  # noqa: F401
    import flask_sqlalchemy  # noqa: F401

    HAS_FLASK_STACK = True
except ImportError:
    HAS_FLASK_STACK = False


class TestMonitoringCoreScheduling(unittest.TestCase):
    def test_parse_monitoring_time_validation(self):
        self.assertEqual(core.parse_monitoring_time("09:00"), (9, 0))
        self.assertEqual(core.parse_monitoring_time("23:59"), (23, 59))
        self.assertEqual(core.parse_monitoring_time("00:05"), (0, 5))
        self.assertEqual(core.parse_monitoring_time("25:00"), (9, 0))
        self.assertEqual(core.parse_monitoring_time("bad"), (9, 0))
        self.assertEqual(core.parse_monitoring_time(None), (9, 0))

    def test_ist_slot_to_utc_conversion(self):
        # 2026-12-22 08:30 IST == 2026-12-22 03:00 UTC (before 09:00 IST)
        before_utc = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)
        slot_date, slot_utc, is_due = core.compute_current_slot_utc(
            before_utc, "09:00", "Asia/Kolkata"
        )
        self.assertEqual(slot_date, date(2026, 12, 22))
        self.assertEqual(slot_utc, datetime(2026, 12, 22, 3, 30, tzinfo=timezone.utc))
        self.assertFalse(is_due)

        # Exact 09:00 IST == 03:30 UTC
        exact_utc = datetime(2026, 12, 22, 3, 30, tzinfo=timezone.utc)
        _d, _s, due_exact = core.compute_current_slot_utc(exact_utc, "09:00", "Asia/Kolkata")
        self.assertTrue(due_exact)

        display = core.format_ist_display(exact_utc, "Asia/Kolkata")
        self.assertEqual(display, "2026-12-22 09:00 IST")

    def test_next_scheduled_run_rollover(self):
        before_utc = datetime(2026, 12, 22, 2, 0, tzinfo=timezone.utc)
        nxt_today = core.compute_next_scheduled_run_utc(before_utc, "09:00", "Asia/Kolkata")
        self.assertEqual(nxt_today, datetime(2026, 12, 22, 3, 30, tzinfo=timezone.utc))

        # After 09:00 IST, next run moves to tomorrow 09:00 IST
        after_utc = datetime(2026, 12, 22, 4, 0, tzinfo=timezone.utc)
        nxt_tomorrow = core.compute_next_scheduled_run_utc(after_utc, "09:00", "Asia/Kolkata")
        self.assertEqual(nxt_tomorrow, datetime(2026, 12, 23, 3, 30, tzinfo=timezone.utc))

        # Even before 09:00 IST, if today's slot already completed, schedule tomorrow
        nxt_completed = core.compute_next_scheduled_run_utc(
            before_utc, "09:00", "Asia/Kolkata", last_completed_slot_date=date(2026, 12, 22)
        )
        self.assertEqual(nxt_completed, datetime(2026, 12, 23, 3, 30, tzinfo=timezone.utc))

    def test_missed_run_catchup_once_per_day(self):
        # Before 09:00 IST -> do not run catch-up
        early = datetime(2026, 12, 22, 3, 15, tzinfo=timezone.utc)
        should, slot, reason = core.should_run_catchup(early, None, "09:00", "Asia/Kolkata", True)
        self.assertFalse(should)
        self.assertEqual(slot, date(2026, 12, 22))
        self.assertEqual(reason, "SLOT_NOT_YET_DUE")

        # After 09:00 IST, last completed yesterday -> fire catch-up once
        late = datetime(2026, 12, 22, 5, 0, tzinfo=timezone.utc)
        should, slot, reason = core.should_run_catchup(
            late, date(2026, 12, 21), "09:00", "Asia/Kolkata", True
        )
        self.assertTrue(should)
        self.assertEqual(slot, date(2026, 12, 22))
        self.assertEqual(reason, "MISSED_SLOT_DUE")

        # Restart later same day after slot completed -> never duplicate
        should_again, _slot, reason_again = core.should_run_catchup(
            late + timedelta(hours=2), date(2026, 12, 22), "09:00", "Asia/Kolkata", True
        )
        self.assertFalse(should_again)
        self.assertEqual(reason_again, "ALREADY_COMPLETED_TODAY")

        # Catch-up explicitly disabled
        should_off, _slot, reason_off = core.should_run_catchup(
            late, date(2026, 12, 21), "09:00", "Asia/Kolkata", False
        )
        self.assertFalse(should_off)
        self.assertEqual(reason_off, "CATCHUP_DISABLED")

    def test_schedule_slot_key_supports_uuid_and_int(self):
        self.assertEqual(
            core.make_schedule_slot_key(42, date(2026, 12, 22)),
            "42:2026-12-22",
        )
        self.assertEqual(
            core.make_schedule_slot_key("wb-uuid-991a", date(2026, 12, 22)),
            "wb-uuid-991a:2026-12-22",
        )

    def test_workbook_aware_catchup_and_bounded_retries(self):
        late = datetime(2026, 12, 22, 5, 0, tzinfo=timezone.utc)
        # Missing / expired workbook must never trigger stale catch-up
        should, _slot, reason = core.should_run_catchup(
            late, None, "09:00", "Asia/Kolkata", True, has_active_workbook=False
        )
        self.assertFalse(should)
        self.assertEqual(reason, "NO_ACTIVE_WORKBOOK")

        # Same workbook completed today -> skip
        should_same, _s, r_same = core.should_run_catchup(
            late,
            date(2026, 12, 22),
            "09:00",
            "Asia/Kolkata",
            True,
            has_active_workbook=True,
            active_workbook_id="wb-1",
            last_completed_workbook_id="wb-1",
        )
        self.assertFalse(should_same)
        self.assertEqual(r_same, "ALREADY_COMPLETED_TODAY")

        # Replacement workbook on same IST day -> allowed independently
        should_new, _s, r_new = core.should_run_catchup(
            late,
            date(2026, 12, 22),
            "09:00",
            "Asia/Kolkata",
            True,
            has_active_workbook=True,
            active_workbook_id="wb-2",
            last_completed_workbook_id="wb-1",
        )
        self.assertTrue(should_new)
        self.assertEqual(r_new, "MISSED_SLOT_DUE")

        # Bounded retry policy (initial + max 1 recovery attempt)
        self.assertEqual(core.can_retry_scheduled_run("COMPLETED", 1, 2), (False, "ALREADY_COMPLETED_FOR_SLOT"))
        self.assertEqual(core.can_retry_scheduled_run("PARTIAL", 1, 2), (False, "ALREADY_COMPLETED_FOR_SLOT"))
        self.assertEqual(core.can_retry_scheduled_run("RUNNING", 1, 2), (False, "RUN_ALREADY_IN_PROGRESS"))
        self.assertEqual(core.can_retry_scheduled_run("FAILED", 1, 2), (True, "RETRY_FAILED_SLOT"))
        self.assertEqual(core.can_retry_scheduled_run("FAILED", 2, 2), (False, "FAILED_MAX_RETRIES_REACHED"))

    def test_active_lease_retention_protection_and_token_redaction(self):
        now = datetime(2026, 12, 22, 5, 0, tzinfo=timezone.utc)
        self.assertTrue(core.is_lease_actively_owned("RUNNING", now + timedelta(seconds=30), now))
        self.assertFalse(core.is_lease_actively_owned("RUNNING", now - timedelta(seconds=1), now))
        self.assertFalse(core.is_lease_actively_owned("STOPPED", now + timedelta(seconds=30), now))
        self.assertFalse(core.is_lease_actively_owned("FAILED", now + timedelta(seconds=30), now))

        snap = core.derive_scheduler_status(
            {
                "worker_id": "worker-1",
                "ownership_token": "secret-fencing-token",
                "lease_generation": 4,
                "worker_state": core.WORKER_RUNNING,
                "last_run_status": core.LAST_RUN_SUCCESS,
                "lease_expires_at": now + timedelta(seconds=60),
                "last_completed_workbook_id": "wb-1",
            },
            now,
        )
        self.assertEqual(snap["lease_generation"], 4)
        self.assertEqual(snap["last_completed_workbook_id"], "wb-1")
        self.assertNotIn("ownership_token", snap)

    def test_cleared_workbook_ref_catchup_and_slot_guards(self):
        now = datetime(2026, 12, 22, 5, 0, tzinfo=timezone.utc)
        today_ist = date(2026, 12, 22)

        # Missing / expired workbook with cleared ref still returns NO_ACTIVE_WORKBOOK
        should_none, _slot, reason_none = core.should_run_catchup(
            now,
            today_ist,
            "09:00",
            "Asia/Kolkata",
            True,
            has_active_workbook=False,
            active_workbook_id=None,
            last_completed_workbook_id=None,
        )
        self.assertFalse(should_none)
        self.assertEqual(reason_none, "NO_ACTIVE_WORKBOOK")

        # Replacement workbook on same day with cleared ref triggers independent catch-up
        should_rep, _slot, reason_rep = core.should_run_catchup(
            now,
            today_ist,
            "09:00",
            "Asia/Kolkata",
            True,
            has_active_workbook=True,
            active_workbook_id="wb-2",
            last_completed_workbook_id=None,
        )
        self.assertTrue(should_rep)
        self.assertEqual(reason_rep, "MISSED_SLOT_DUE")

        # After wb-2 completes, same workbook is blocked from duplicate catch-up
        should_dup, _slot, reason_dup = core.should_run_catchup(
            now + timedelta(minutes=30),
            today_ist,
            "09:00",
            "Asia/Kolkata",
            True,
            has_active_workbook=True,
            active_workbook_id="wb-2",
            last_completed_workbook_id="wb-2",
        )
        self.assertFalse(should_dup)
        self.assertEqual(reason_dup, "ALREADY_COMPLETED_TODAY")

        # DB-slot policy blocks COMPLETED/PARTIAL/RUNNING and caps FAILED retries
        self.assertEqual(core.can_retry_scheduled_run("COMPLETED", 1, 2), (False, "ALREADY_COMPLETED_FOR_SLOT"))
        self.assertEqual(core.can_retry_scheduled_run("PARTIAL", 1, 2), (False, "ALREADY_COMPLETED_FOR_SLOT"))
        self.assertEqual(core.can_retry_scheduled_run("RUNNING", 1, 2), (False, "RUN_ALREADY_IN_PROGRESS"))
        self.assertEqual(core.can_retry_scheduled_run("FAILED", 2, 2), (False, "FAILED_MAX_RETRIES_REACHED"))

        # Active lease remains valid without any workbook reference
        self.assertTrue(core.is_lease_actively_owned("RUNNING", now + timedelta(seconds=60), now))
        snap = core.derive_scheduler_status(
            {
                "worker_id": "worker-1",
                "ownership_token": "tok-secret",
                "lease_generation": 2,
                "worker_state": core.WORKER_RUNNING,
                "last_run_status": core.LAST_RUN_SUCCESS,
                "lease_expires_at": now + timedelta(seconds=60),
                "last_completed_slot_date_ist": today_ist,
                "last_completed_workbook_id": None,
            },
            now,
        )
        self.assertIsNone(snap["last_completed_workbook_id"])
        self.assertEqual(snap["lease_generation"], 2)
        self.assertEqual(snap["last_completed_slot_date_ist"], "2026-12-22")
        self.assertNotIn("ownership_token", snap)


class TestSchedulerStatusDerivation(unittest.TestCase):
    def test_disabled_or_missing_lease_never_reports_running(self):
        now = datetime(2026, 12, 22, 5, 0, tzinfo=timezone.utc)
        disabled = core.derive_scheduler_status(None, now, scheduler_enabled=False)
        self.assertEqual(disabled["worker_state"], core.WORKER_NOT_CONFIGURED)
        self.assertEqual(disabled["display_status"], "Not configured")

        missing = core.derive_scheduler_status(None, now, scheduler_enabled=True)
        self.assertEqual(missing["worker_state"], core.WORKER_NOT_CONFIGURED)
        self.assertEqual(missing["last_run_status"], core.LAST_RUN_NONE)

    def test_fresh_lease_reports_running_and_stale_reports_stopped(self):
        now = datetime(2026, 12, 22, 5, 0, tzinfo=timezone.utc)
        fresh_lease = {
            "worker_id": "worker-1",
            "worker_state": core.WORKER_RUNNING,
            "last_run_status": core.LAST_RUN_SUCCESS,
            "heartbeat_at": now - timedelta(seconds=10),
            "lease_expires_at": now + timedelta(seconds=60),
            "last_run_at": now - timedelta(hours=1),
            "last_completed_slot_date_ist": date(2026, 12, 22),
        }
        status_ok = core.derive_scheduler_status(fresh_lease, now)
        self.assertEqual(status_ok["worker_state"], core.WORKER_RUNNING)
        self.assertFalse(status_ok["heartbeat_stale"])
        self.assertEqual(status_ok["last_run_status"], core.LAST_RUN_SUCCESS)

        stale_lease = dict(fresh_lease, lease_expires_at=now - timedelta(seconds=5))
        status_stale = core.derive_scheduler_status(stale_lease, now)
        self.assertEqual(status_stale["worker_state"], core.WORKER_STOPPED)
        self.assertTrue(status_stale["heartbeat_stale"])
        self.assertIn("stale", status_stale["display_status"].lower())

        failed_lease = dict(
            fresh_lease,
            worker_state=core.WORKER_FAILED,
            last_run_status=core.LAST_RUN_FAILED,
            last_error="DB locked",
        )
        status_fail = core.derive_scheduler_status(failed_lease, now)
        self.assertEqual(status_fail["worker_state"], core.WORKER_FAILED)
        self.assertEqual(status_fail["last_run_status"], core.LAST_RUN_FAILED)
        self.assertEqual(status_fail["last_error"], "DB locked")


class TestEligibilityAndReminderStages(unittest.TestCase):
    def test_root_domain_vs_subdomain_eligibility(self):
        self.assertEqual(core.is_root_domain_eligible("Root Domain", None, None), (True, "ROOT_DOMAIN"))
        self.assertEqual(core.is_root_domain_eligible("Website", None, "{}"), (True, "ROOT_DOMAIN"))
        # Child subdomain linked to parent -> skipped
        self.assertEqual(core.is_root_domain_eligible("Subdomain", 10, None), (False, "SKIPPED_SUBDOMAIN"))
        # Asset typed as subdomain without parent -> skipped unless explicitly independent
        self.assertEqual(core.is_root_domain_eligible("SUBDOMAIN", None, None), (False, "SKIPPED_SUBDOMAIN"))
        self.assertEqual(
            core.is_root_domain_eligible("SUBDOMAIN", 10, '{"independent_registration": true}'),
            (True, "INDEPENDENT_SUBDOMAIN"),
        )
        self.assertEqual(
            core.is_root_domain_eligible("Subdomain", None, {"independent_registration": "yes"}),
            (True, "INDEPENDENT_SUBDOMAIN"),
        )

    def test_exact_reminder_stage_schedule(self):
        ref = date(2026, 12, 22)
        self.assertEqual(core.calculate_reminder_stage(15, ref), "15D")
        self.assertEqual(core.calculate_reminder_stage(10, ref), "10D")
        self.assertEqual(core.calculate_reminder_stage(5, ref), "5D")
        self.assertEqual(core.calculate_reminder_stage(2, ref), "2D")
        self.assertEqual(core.calculate_reminder_stage(0, ref), "0D_EXPIRY")
        self.assertEqual(core.calculate_reminder_stage(-1, ref), "OVERDUE_DAILY:2026-12-22")
        self.assertEqual(core.calculate_reminder_stage(-30, ref), "OVERDUE_DAILY:2026-12-22")

        # Non-threshold values must NOT trigger reminders
        for val in (None, False, True, 16, 14, 11, 9, 6, 4, 3, 1, 90):
            self.assertIsNone(core.calculate_reminder_stage(val, ref), msg=f"Unexpected stage for {val!r}")

    def test_expiry_cycle_isolation(self):
        d_exp = date(2027, 1, 15)
        self.assertEqual(core.build_expiry_cycle("DOMAIN", d_exp), "DOMAIN:2027-01-15")
        self.assertEqual(core.build_expiry_cycle("ssl", d_exp), "SSL:2027-01-15")
        self.assertNotEqual(
            core.build_expiry_cycle("DOMAIN", d_exp),
            core.build_expiry_cycle("SSL", d_exp),
        )
        self.assertIsNone(core.build_expiry_cycle("DOMAIN", None))
        with self.assertRaises(ValueError):
            core.build_expiry_cycle("WEBSITE", d_exp)


@unittest.skipUnless(HAS_FLASK_STACK, "Flask / SQLAlchemy stack not installed in container.")
class TestMonitoringServiceIntegration(unittest.TestCase):
    """Full SQLite-backed integration tests for leases, runs, reminders, and retention."""

    def setUp(self):
        from app import create_app
        from app.extensions import db

        self.app = create_app("testing")
        self.app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
        self.app.config["SKIP_AUTO_PURGE_BEFORE_REQUEST"] = True
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        self.db = db

    def tearDown(self):
        self.db.session.remove()
        self.db.drop_all()
        self.ctx.pop()

    def _seed_workbook_and_assets(self):
        from app.models.asset import Asset
        from app.models.workbook import Workbook, WorkbookState
        from app.services.retention_service import stamp_retention_fields
        from app.utils.time_utils import get_today_ist

        meta = stamp_retention_fields()
        wb = Workbook(
            id="wb-test-1",
            original_filename="test.xlsx",
            stored_filename="test.xlsx",
            state=WorkbookState.ACTIVE.value,
            is_active=True,
            **meta,
        )
        self.db.session.add(wb)
        today = get_today_ist()
        root = Asset(
            workbook_id=wb.id,
            asset_id="AST-1",
            organisation="Org A",
            domain_or_subdomain="example.com",
            asset_type="Root Domain",
            domain_expiry_date=today + timedelta(days=5),
            ssl_hostname="example.com",
            ssl_expiry_date=today + timedelta(days=10),
            monitoring_enabled=True,
            **meta,
        )
        child = Asset(
            workbook_id=wb.id,
            asset_id="AST-2",
            organisation="Org A",
            domain_or_subdomain="sub.example.com",
            asset_type="Subdomain",
            parent_domain_id=1,
            domain_expiry_date=today + timedelta(days=5),
            ssl_hostname="sub.example.com",
            ssl_expiry_date=today + timedelta(days=10),
            monitoring_enabled=True,
            **meta,
        )
        self.db.session.add_all([root, child])
        self.db.session.commit()
        return wb, root, child, today

    def test_lease_acquire_blocks_second_worker_and_releases(self):
        from app.services.monitoring_service import (
            acquire_scheduler_lease,
            release_scheduler_lease,
        )

        ok1, _ = acquire_scheduler_lease("worker-a", lease_seconds=60)
        ok2, _ = acquire_scheduler_lease("worker-b", lease_seconds=60)
        self.assertTrue(ok1)
        self.assertFalse(ok2)

        release_scheduler_lease("worker-a")
        ok3, _ = acquire_scheduler_lease("worker-b", lease_seconds=60)
        self.assertTrue(ok3)

    def test_monitoring_cycle_slot_dedup_and_reminder_cancellation_isolation(self):
        from app.models.notification import NotificationLog
        from app.models.pending import PendingUpdate
        from app.models.renewal import RenewalEvent
        from app.services.monitoring_core import SOURCE_SCHEDULED
        from app.services.monitoring_service import cancel_old_cycle_reminders, run_monitoring_cycle
        from app.services.ssl_inspector import SslInspectionResult

        _wb, root, _child, today = self._seed_workbook_and_assets()
        observed_new_expiry = today + timedelta(days=90)

        def fake_inspector(host):
            if host == "example.com":
                return SslInspectionResult(
                    hostname=host,
                    check_status="VALID",
                    verification_result="TRUSTED_VALID",
                    hostname_verified=True,
                    hostname_coverage_status="EXACT_MATCH",
                    certificate_expiry_date=observed_new_expiry,
                    certificate_fingerprint="AA:BB:CC",
                )
            return SslInspectionResult(
                hostname=host,
                check_status="TLS_ERROR",
                verification_result="ERROR",
                hostname_verified=False,
                hostname_coverage_status="UNKNOWN",
                error_message="Simulated TLS timeout",
            )

        res1 = run_monitoring_cycle(
            SOURCE_SCHEDULED,
            worker_id="worker-a",
            schedule_slot_date_ist=today,
            inspector_fn=fake_inspector,
            reference_date_ist=today,
        )
        self.assertFalse(res1["skipped"])
        self.assertEqual(res1["run"]["status"], "PARTIAL")
        self.assertEqual(res1["summary"]["eligible_domains"], 1)
        self.assertEqual(res1["summary"]["skipped_subdomains"], 1)
        self.assertEqual(res1["summary"]["ssl_inspected_failed"], 1)
        self.assertEqual(res1["summary"]["pending_cert_changes"], 1)
        # No automatic RenewalEvent or verified expiry overwrite
        self.assertEqual(RenewalEvent.query.count(), 0)
        self.assertEqual(PendingUpdate.query.filter_by(source_channel="SSL_READER").count(), 1)
        self.assertEqual(root.ssl_expiry_date, today + timedelta(days=10))

        # Duplicate scheduled slot skipped cleanly
        res2 = run_monitoring_cycle(
            SOURCE_SCHEDULED,
            worker_id="worker-a",
            schedule_slot_date_ist=today,
            inspector_fn=fake_inspector,
            reference_date_ist=today,
        )
        self.assertTrue(res2["skipped"])
        self.assertEqual(res2["reason"], "ALREADY_COMPLETED_FOR_SLOT")

        # Cancel old DOMAIN reminders only -> SSL reminder stays PENDING
        cancelled = cancel_old_cycle_reminders(root.id, "DOMAIN", today + timedelta(days=365))
        self.assertEqual(cancelled, 1)
        dom_notif = NotificationLog.query.filter_by(
            asset_id=root.id, notification_type="DOMAIN_EXPIRY"
        ).first()
        ssl_notif = NotificationLog.query.filter_by(
            asset_id=root.id, notification_type="SSL_EXPIRY"
        ).first()
        self.assertEqual(dom_notif.delivery_status, "CANCELLED")
        self.assertEqual(ssl_notif.delivery_status, "PENDING")
        self.assertIsNone(ssl_notif.sent_at)

    def test_retention_purge_deletes_expired_monitoring_runs_and_leases(self):
        from app.models.monitoring import MonitoringRun, SchedulerLease
        from app.services.retention_service import purge_expired_data
        from app.utils.time_utils import utc_now

        wb, _root, _child, _today = self._seed_workbook_and_assets()
        expired_at = utc_now() - timedelta(hours=1)
        self.db.session.add(
            MonitoringRun(
                run_id="MON-OLD",
                workbook_id=wb.id,
                trigger_source="SCHEDULED",
                status="COMPLETED",
                expires_at=expired_at,
            )
        )
        self.db.session.add(
            SchedulerLease(
                lease_key="daily_monitoring",
                worker_state="STOPPED",
                expires_at=expired_at,
            )
        )
        self.db.session.commit()

        counts = purge_expired_data(compact_db=False)
        self.assertEqual(counts["monitoring_runs_purged"], 1)
        self.assertEqual(counts["scheduler_leases_purged"], 1)
        self.assertEqual(MonitoringRun.query.count(), 0)
        self.assertEqual(SchedulerLease.query.count(), 0)

    def test_active_lease_survives_purge_and_fencing_blocks_stale_worker(self):
        from app.models.monitoring import SchedulerLease
        from app.services.monitoring_service import (
            acquire_scheduler_lease,
            release_scheduler_lease,
            renew_scheduler_lease,
            verify_lease_ownership,
        )
        from app.services.retention_service import purge_expired_data
        from app.utils.time_utils import utc_now

        ok1, lease1 = acquire_scheduler_lease("worker-a", lease_seconds=120)
        self.assertTrue(ok1)
        tok1, gen1 = lease1.ownership_token, int(lease1.lease_generation)

        # Force retention expires_at into the past while lease_expires_at stays live
        lease1.expires_at = utc_now() - timedelta(days=1)
        self.db.session.commit()

        counts = purge_expired_data(compact_db=False)
        self.assertEqual(counts["scheduler_leases_purged"], 0)
        self.assertIsNotNone(SchedulerLease.query.filter_by(lease_key="daily_monitoring").first())

        # Expire lease TTL -> worker-b recovers with incremented generation
        lease1.lease_expires_at = utc_now() - timedelta(seconds=5)
        self.db.session.commit()
        ok2, lease2 = acquire_scheduler_lease("worker-b", lease_seconds=120)
        self.assertTrue(ok2)
        self.assertGreater(int(lease2.lease_generation), gen1)
        self.assertNotEqual(lease2.ownership_token, tok1)

        # Stale worker-a CANNOT renew, verify, or release worker-b's lease
        self.assertFalse(verify_lease_ownership("worker-a", ownership_token=tok1, lease_generation=gen1))
        self.assertFalse(renew_scheduler_lease("worker-a", ownership_token=tok1, lease_generation=gen1))
        self.assertFalse(release_scheduler_lease("worker-a", ownership_token=tok1, lease_generation=gen1))
        self.assertTrue(
            verify_lease_ownership(
                "worker-b", ownership_token=lease2.ownership_token, lease_generation=lease2.lease_generation
            )
        )

    def test_failed_slot_recovers_once_and_skips_completed_assets(self):
        from app.models.monitoring import MonitoringLog, MonitoringRun
        from app.services.monitoring_core import SOURCE_SCHEDULED
        from app.services.monitoring_service import run_monitoring_cycle
        from app.services.retention_service import stamp_retention_fields
        from app.services.ssl_inspector import SslInspectionResult
        from app.utils.time_utils import utc_now

        wb, root, _child, today = self._seed_workbook_and_assets()
        meta = stamp_retention_fields()
        stale_run = MonitoringRun(
            run_id="MON-STALE-1",
            schedule_slot_key=f"{wb.id}:{today.isoformat()}",
            workbook_id=wb.id,
            trigger_source=SOURCE_SCHEDULED,
            scheduled_for_date_ist=today,
            status="RUNNING",
            started_at=utc_now() - timedelta(hours=1),
            attempt_count=1,
            **meta,
        )
        self.db.session.add(stale_run)
        self.db.session.commit()
        # Pretend root domain calculation already logged before crash
        self.db.session.add(
            MonitoringLog(
                run_id=stale_run.run_id,
                monitoring_type="DOMAIN_CALCULATION",
                trigger_source=SOURCE_SCHEDULED,
                workbook_id=wb.id,
                asset_id=root.id,
                hostname=root.domain_or_subdomain,
                check_status="Renewal Upcoming",
                **meta,
            )
        )
        self.db.session.commit()

        def ok_inspector(host):
            return SslInspectionResult(
                hostname=host,
                check_status="VALID",
                verification_result="TRUSTED_VALID",
                checked_at_utc=utc_now(),
                hostname_verified=True,
                hostname_coverage_status="EXACT_MATCH",
                certificate_expiry_date=today + timedelta(days=10),
            )

        res = run_monitoring_cycle(
            SOURCE_SCHEDULED,
            schedule_slot_date_ist=today,
            inspector_fn=ok_inspector,
            reference_date_ist=today,
        )
        self.assertFalse(res["skipped"])
        self.assertEqual(res["run"]["attempt_count"], 2)
        self.assertEqual(res["run"]["status"], "COMPLETED")
        self.assertGreaterEqual(res["summary"].get("skipped_already_checked", 0), 1)

        # Completed slot never runs again
        res_dup = run_monitoring_cycle(
            SOURCE_SCHEDULED,
            schedule_slot_date_ist=today,
            inspector_fn=ok_inspector,
            reference_date_ist=today,
        )
        self.assertTrue(res_dup["skipped"])
        self.assertEqual(res_dup["reason"], "ALREADY_COMPLETED_FOR_SLOT")

    def test_workbook_expiry_deletion_and_replacement_clear_lease_wb_ref(self):
        from app.models.asset import Asset
        from app.models.monitoring import MonitoringRun, SchedulerLease
        from app.models.workbook import Workbook, WorkbookState
        from app.services.monitoring_core import SOURCE_SCHEDULED
        from app.services.monitoring_service import (
            acquire_scheduler_lease,
            check_catchup_due,
            run_monitoring_cycle,
            verify_lease_ownership,
        )
        from app.services.retention_service import (
            clear_scheduler_lease_workbook_references,
            purge_expired_data,
            stamp_retention_fields,
        )
        from app.services.ssl_inspector import SslInspectionResult
        from app.services.workbook_service import delete_active_workbook
        from app.utils.time_utils import utc_now

        wb1, _root, _child, today = self._seed_workbook_and_assets()
        ok1, lease1 = acquire_scheduler_lease("worker-a", lease_seconds=120)
        self.assertTrue(ok1)
        tok1, gen1 = lease1.ownership_token, int(lease1.lease_generation)

        def ok_inspector(host):
            return SslInspectionResult(
                hostname=host,
                check_status="VALID",
                verification_result="TRUSTED_VALID",
                checked_at_utc=utc_now(),
                hostname_verified=True,
                hostname_coverage_status="EXACT_MATCH",
                certificate_expiry_date=today + timedelta(days=10),
            )

        res1 = run_monitoring_cycle(
            SOURCE_SCHEDULED,
            worker_id="worker-a",
            ownership_token=tok1,
            lease_generation=gen1,
            schedule_slot_date_ist=today,
            inspector_fn=ok_inspector,
            reference_date_ist=today,
        )
        self.assertFalse(res1["skipped"])
        lease1 = SchedulerLease.query.filter_by(lease_key="daily_monitoring").first()
        self.assertEqual(lease1.last_completed_workbook_id, wb1.id)

        # Even if lease ref were cleared while wb1 is active, slot uniqueness prevents duplicates
        clear_scheduler_lease_workbook_references([wb1.id])
        dup_wb1 = run_monitoring_cycle(
            SOURCE_SCHEDULED,
            worker_id="worker-a",
            ownership_token=tok1,
            lease_generation=gen1,
            schedule_slot_date_ist=today,
            inspector_fn=ok_inspector,
            reference_date_ist=today,
        )
        self.assertTrue(dup_wb1["skipped"])
        self.assertEqual(dup_wb1["reason"], "ALREADY_COMPLETED_FOR_SLOT")

        # Restore wb1 ref, then expire wb1 and its operational data + lease retention timestamp
        lease1.last_completed_workbook_id = wb1.id
        expired_at = utc_now() - timedelta(days=1)
        wb1.expires_at = expired_at
        for asset in Asset.query.filter_by(workbook_id=wb1.id).all():
            asset.expires_at = expired_at
        for run in MonitoringRun.query.filter_by(workbook_id=wb1.id).all():
            run.expires_at = expired_at
        lease1.expires_at = expired_at
        self.db.session.commit()

        # 1 + 5 + 6: Active lease survives, expired wb ref cleared, fencing preserved, op records purged
        counts = purge_expired_data(compact_db=False)
        self.assertEqual(counts["workbooks_purged"], 1)
        self.assertEqual(counts["monitoring_runs_purged"], 1)
        self.assertEqual(counts["scheduler_leases_purged"], 0)
        self.assertEqual(counts["scheduler_lease_workbook_refs_cleared"], 1)
        surviving = SchedulerLease.query.filter_by(lease_key="daily_monitoring").first()
        self.assertIsNotNone(surviving)
        self.assertIsNone(surviving.last_completed_workbook_id)
        self.assertEqual(surviving.ownership_token, tok1)
        self.assertEqual(int(surviving.lease_generation), gen1)
        self.assertTrue(verify_lease_ownership("worker-a", ownership_token=tok1, lease_generation=gen1))

        # No active workbook -> NO_ACTIVE_WORKBOOK catch-up outcome
        late_utc = datetime.combine(today, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=6)
        due_empty, _slot, reason_empty = check_catchup_due(late_utc)
        self.assertFalse(due_empty)
        self.assertEqual(reason_empty, "NO_ACTIVE_WORKBOOK")

        # 3: Activate replacement workbook wb2 -> independent catch-up allowed
        meta = stamp_retention_fields()
        wb2 = Workbook(
            id="wb-test-2",
            original_filename="replacement.xlsx",
            stored_filename="replacement.xlsx",
            state=WorkbookState.ACTIVE.value,
            is_active=True,
            **meta,
        )
        self.db.session.add(wb2)
        self.db.session.commit()
        due_rep, _slot, reason_rep = check_catchup_due(late_utc)
        self.assertTrue(due_rep)
        self.assertEqual(reason_rep, "MISSED_SLOT_DUE")

        # 2: Active workbook deletion clears matching last_completed_workbook_id while keeping lease fencing
        surviving.last_completed_workbook_id = wb2.id
        self.db.session.commit()
        delete_active_workbook("admin@example.com", confirmed=True)
        after_del = SchedulerLease.query.filter_by(lease_key="daily_monitoring").first()
        self.assertIsNotNone(after_del)
        self.assertIsNone(after_del.last_completed_workbook_id)
        self.assertEqual(after_del.ownership_token, tok1)
        self.assertEqual(int(after_del.lease_generation), gen1)


if __name__ == "__main__":
    unittest.main()
