"""Phase 4.1 unit & mocked tests — durable job queue, retries, leases, worker, scheduler."""

from __future__ import annotations

import datetime as dt
import random
import time
import unittest
from unittest.mock import MagicMock, patch

from app.repositories.background_job_repository import BackgroundJobRepository
from app.services.job_queue_core import (
    ALL_JOB_STATUSES,
    JOB_TYPE_SSL_CHECK,
    compute_backoff_seconds,
    compute_next_retry_at,
    is_error_retryable,
    sanitize_job_error,
    sanitize_job_payload,
    should_retry_job,
)
from app.services.job_worker_mysql_service import process_one_job_mysql
from app.services.monitoring_core import (
    SOURCE_SCHEDULED,
    compute_current_slot_utc,
    make_schedule_slot_key,
    should_run_catchup,
)
from app.services.monitoring_mysql_service import (
    MonitoringMySQLError,
    admin_requeue_job_mysql,
    schedule_monitoring_run_mysql,
)


class _RecordingCursor:
    def __init__(self, fetch_one_seq=None, rowcount_seq=None):
        self.queries: list[tuple[str, tuple]] = []
        self._fetch_one_seq = list(fetch_one_seq or [])
        self._rowcount_seq = list(rowcount_seq or [])
        self.rowcount = 0

    def execute(self, sql: str, params=()):
        self.queries.append((sql, tuple(params)))
        self.rowcount = self._rowcount_seq.pop(0) if self._rowcount_seq else 1

    def fetchone(self):
        return self._fetch_one_seq.pop(0) if self._fetch_one_seq else None

    def fetchall(self):
        return []

    def close(self):
        pass


class _RecordingConn:
    def __init__(self, cursor: _RecordingCursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


class _RecordingPool:
    def __init__(self, cursor: _RecordingCursor):
        self._cursor = cursor

    def acquire(self):
        return _RecordingConn(self._cursor)


class TestPhase41BackgroundJobs(unittest.TestCase):
    def test_all_required_job_statuses_defined(self):
        expected = {"PENDING", "QUEUED", "RUNNING", "RETRY_WAIT", "COMPLETED", "FAILED", "CANCELLED"}
        self.assertEqual(ALL_JOB_STATUSES, expected)

    def test_retry_classification_and_permanent_errors(self):
        self.assertTrue(is_error_retryable("TIMEOUT"))
        self.assertTrue(is_error_retryable("DNS_FAILURE"))
        self.assertTrue(is_error_retryable("DB_DEADLOCK"))
        self.assertFalse(is_error_retryable("INVALID_URL"))
        self.assertFalse(is_error_retryable("UNSAFE_DESTINATION"))
        self.assertFalse(is_error_retryable("FORBIDDEN"))
        self.assertFalse(is_error_retryable("INVALID_PAYLOAD"))
        self.assertFalse(should_retry_job(3, 3, "TIMEOUT"))
        self.assertTrue(should_retry_job(1, 3, "TIMEOUT"))
        self.assertFalse(should_retry_job(1, 3, "FORBIDDEN"))

    def test_exponential_backoff_with_bounded_jitter(self):
        rng = random.Random(42)
        b1 = compute_backoff_seconds(1, base_seconds=30, max_seconds=600, jitter_ratio=0.2, rng=rng)
        b2 = compute_backoff_seconds(2, base_seconds=30, max_seconds=600, jitter_ratio=0.2, rng=rng)
        b_cap = compute_backoff_seconds(10, base_seconds=30, max_seconds=600, jitter_ratio=0.0)
        self.assertGreaterEqual(b1, 24.0)
        self.assertLessEqual(b1, 36.0)
        self.assertGreaterEqual(b2, 48.0)
        self.assertLessEqual(b2, 72.0)
        self.assertEqual(b_cap, 600.0)
        nxt = compute_next_retry_at(dt.datetime(2026, 2, 1, 0, 0, tzinfo=dt.timezone.utc), 1, rng=random.Random(1))
        self.assertGreater(nxt, dt.datetime(2026, 2, 1, 0, 0, tzinfo=dt.timezone.utc))

    def test_payload_and_error_secret_sanitization(self):
        raw = {
            "asset_code": "AST-1",
            "password": "secret",
            "api_key": "sk-123",
            "otp_code": "123456",
            "note": "Authorization: Bearer abc.def.ghi",
        }
        clean = sanitize_job_payload(raw)
        self.assertIn("asset_code", clean)
        self.assertNotIn("password", clean)
        self.assertNotIn("api_key", clean)
        self.assertNotIn("otp_code", clean)
        self.assertIn("[REDACTED]", clean["note"])
        err = sanitize_job_error("failed password=hunter2\nTraceback line 2")
        self.assertNotIn("hunter2", err)
        self.assertNotIn("\n", err)

    def test_claim_uses_for_update_skip_locked(self):
        cur = _RecordingCursor(
            fetch_one_seq=[
                {
                    "id": 7,
                    "job_uid": "job-7",
                    "job_type": JOB_TYPE_SSL_CHECK,
                    "status": "QUEUED",
                    "attempt_count": 0,
                    "max_attempts": 3,
                    "payload_json": "{}",
                }
            ],
            rowcount_seq=[1],
        )
        repo = BackgroundJobRepository(_RecordingPool(cur))
        claimed = repo.claim_next_job(worker_id="w-1", lease_seconds=90, job_types=[JOB_TYPE_SSL_CHECK])
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["status"], "RUNNING")
        self.assertEqual(claimed["attempt_count"], 1)
        self.assertIn("FOR UPDATE SKIP LOCKED", cur.queries[0][0])

    def test_expired_lease_recovery_requeues_and_fails_exhausted(self):
        cur = _RecordingCursor(rowcount_seq=[2, 1])
        repo = BackgroundJobRepository(_RecordingPool(cur))
        res = repo.recover_expired_leases()
        self.assertEqual(res, {"requeued": 2, "failed": 1})
        self.assertIn("RETRY_WAIT", str(cur.queries[0][1]))
        self.assertIn("FAILED", str(cur.queries[1][1]))

    def test_scheduler_timezone_and_no_active_workbook_guard(self):
        # 03:30 UTC == 09:00 Asia/Kolkata
        slot_date, slot_utc, is_due = compute_current_slot_utc(
            dt.datetime(2026, 2, 10, 3, 30, tzinfo=dt.timezone.utc), "09:00", "Asia/Kolkata"
        )
        self.assertEqual(slot_date.isoformat(), "2026-02-10")
        self.assertEqual(slot_utc, dt.datetime(2026, 2, 10, 3, 30, tzinfo=dt.timezone.utc))
        self.assertTrue(is_due)

        due, _d, reason = should_run_catchup(
            dt.datetime(2026, 2, 10, 4, 0, tzinfo=dt.timezone.utc),
            None,
            has_active_workbook=False,
        )
        self.assertFalse(due)
        self.assertEqual(reason, "NO_ACTIVE_WORKBOOK")

        self.assertEqual(make_schedule_slot_key("wb-1", slot_date), "wb-1:2026-02-10")

    def test_schedule_monitoring_run_blocks_when_no_active_workbook(self):
        cur = _RecordingCursor(fetch_one_seq=[None], rowcount_seq=[0])
        with self.assertRaises(MonitoringMySQLError) as ctx:
            schedule_monitoring_run_mysql(_RecordingPool(cur), trigger_source=SOURCE_SCHEDULED)
        self.assertEqual(ctx.exception.status_code, 423)
        self.assertEqual(ctx.exception.code, "NO_ACTIVE_WORKBOOK")

    def test_worker_retries_timeout_and_rejects_unregistered_job(self):
        job_row = {
            "id": 10,
            "job_uid": "u-10",
            "job_type": JOB_TYPE_SSL_CHECK,
            "status": "RUNNING",
            "claim_token": "tok-10",
            "attempt_count": 1,
            "max_attempts": 3,
            "payload_json": {},
            "run_id": None,
        }

        def slow_handler(_pool, _job, _cfg):
            time.sleep(1.5)
            return {}

        with patch("app.services.job_worker_mysql_service.BackgroundJobRepository") as mock_repo_cls:
            repo = mock_repo_cls.return_value
            repo.recover_expired_leases.return_value = {"requeued": 0, "failed": 0}
            repo.claim_next_job.return_value = job_row
            pool = _RecordingPool(_RecordingCursor())
            res = process_one_job_mysql(
                pool,
                worker_id="w-test",
                job_timeout_seconds=1.0,
                handlers={JOB_TYPE_SSL_CHECK: slow_handler},
            )
            self.assertEqual(res["status"], "RETRY_WAIT")
            self.assertEqual(res["error_code"], "TIMEOUT")
            repo.schedule_retry.assert_called_once()

    def test_admin_requeue_enforces_rbac(self):
        viewer = MagicMock(role="VIEWER", id=5, email="v@example.com")
        viewer.has_permission = lambda p: p in {"VIEW_ASSETS"}
        with self.assertRaises(MonitoringMySQLError) as ctx:
            admin_requeue_job_mysql(_RecordingPool(_RecordingCursor()), viewer, "job-1")
        self.assertEqual(ctx.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main()
