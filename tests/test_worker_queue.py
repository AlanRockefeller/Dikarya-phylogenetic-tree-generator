import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from rq import Retry
from rq.exceptions import NoSuchJobError

from app.workers.queue import get_job_status


def _job(status="queued", *, origin="phylo_high", result=None, exc_info=None):
    job = Mock()
    job.origin = origin
    job.get_status.return_value = status
    job.result = result
    job.enqueued_at = datetime.now(timezone.utc)
    job.started_at = None
    job.ended_at = None
    job.exc_info = exc_info
    return job


class WorkerQueueStatusTests(unittest.TestCase):
    def _status(self, job):
        with (
            patch("app.workers.queue.get_redis_connection", return_value=Mock()),
            patch("app.workers.queue.RqJob.fetch", return_value=job) as fetch,
        ):
            status = get_job_status("job-id")
        fetch.assert_called_once()
        return status

    def test_high_queue_job_is_found_by_global_id(self):
        self.assertEqual(
            self._status(_job(origin="phylo_high"))["status"], "queued"
        )

    def test_bulk_queue_job_is_found_by_global_id(self):
        self.assertEqual(
            self._status(_job(origin="phylo_bulk"))["status"], "queued"
        )

    def test_nonexistent_job_is_unknown(self):
        with (
            patch("app.workers.queue.get_redis_connection", return_value=Mock()),
            patch("app.workers.queue.RqJob.fetch", side_effect=NoSuchJobError),
        ):
            status = get_job_status("missing")
        self.assertEqual(status, {
            "id": "missing", "status": "unknown", "error": "Job not found"
        })

    def test_retry_result_is_omitted_and_scheduled_is_normalized(self):
        status = self._status(_job(
            "scheduled", result=Retry(max=1, interval=60),
            exc_info="an error from a prior attempt",
        ))
        self.assertEqual(status["status"], "queued")
        self.assertNotIn("error", status)
        self.assertNotIn("result", status)

    def test_deferred_is_normalized(self):
        self.assertEqual(self._status(_job("deferred"))["status"], "queued")

    def test_successful_result_is_preserved(self):
        result = {"job_id": "job-id", "status": "completed"}
        status = self._status(_job("finished", result=result))
        self.assertEqual(status["result"], result)

    def test_failed_status_never_exposes_traceback_or_failed_result(self):
        sensitive = (
            "Traceback: /var/www/dikarya/app/workers/tasks.py token=secret-token "
            + "ACGT" * 100
            + " user@example.com"
        )
        status = self._status(_job(
            "failed", result={"error": sensitive}, exc_info=sensitive
        ))
        self.assertEqual(status["status"], "failed")
        self.assertEqual(status["error"], "Job failed")
        self.assertNotIn("result", status)
        self.assertNotIn("/var/www", str(status))
        self.assertNotIn("secret-token", str(status))
        self.assertNotIn("ACGTACGT", str(status))
        self.assertNotIn("user@example.com", str(status))

    def test_infrastructure_error_is_generic(self):
        with (
            patch("app.workers.queue.get_redis_connection", return_value=Mock()),
            patch(
                "app.workers.queue.RqJob.fetch",
                side_effect=RuntimeError("redis://user:password@private-host"),
            ),
        ):
            status = get_job_status("job-id")
        self.assertEqual(status["error"], "Job status unavailable")
        self.assertNotIn("password", str(status))




class VoucherSyncQueueTests(unittest.TestCase):
    def test_voucher_sync_queue_is_valid(self):
        from app.workers.queue import QUEUE_VOUCHER, VALID_QUEUE_NAMES, get_queue

        self.assertIn(QUEUE_VOUCHER, VALID_QUEUE_NAMES)
        self.assertEqual(QUEUE_VOUCHER, "voucher_sync")
        with patch("app.workers.queue.get_redis_connection", return_value=Mock()):
            self.assertEqual(get_queue(QUEUE_VOUCHER).name, "voucher_sync")

    def test_voucher_apply_timeout_scales_with_rows(self):
        from app.workers.queue import voucher_apply_timeout
        self.assertEqual(voucher_apply_timeout(None), 3600)
        self.assertEqual(voucher_apply_timeout(100), 3600)
        # 5000 rows at the default 1s pause plus ~3s per write.
        self.assertEqual(voucher_apply_timeout(5000), 20000)

    def test_enqueue_voucher_sync_run_carries_only_the_run_id(self):
        from app.workers.queue import enqueue_voucher_sync_run

        queue = Mock()
        queue.enqueue.return_value = Mock(id="run-1")
        with patch("app.workers.queue.get_queue", return_value=queue), \
             patch("app.workers.voucher_sync_tasks.run_voucher_scan_job") as scan:
            self.assertEqual(enqueue_voucher_sync_run("run-1", "scan"), "run-1")
        args, kwargs = queue.enqueue.call_args
        self.assertIs(args[0], scan)
        self.assertEqual(args[1:], ("run-1",))
        self.assertEqual(kwargs["job_id"], "run-1")
        self.assertEqual(kwargs["job_timeout"], "3h")
        self.assertNotIn("token", kwargs["description"].lower())


if __name__ == "__main__":
    unittest.main()


def test_running_ahead_reads_the_started_registry_without_cleanup():
    """get_job_ids() defaults to cleanup=True in RQ 2.x, which runs expired-job
    handling (failure callbacks, retries) from inside a Gunicorn status poll.
    The status page must only read: live (unexpired) entries, no cleanup."""
    from unittest.mock import MagicMock, patch as _patch

    from rq.registry import StartedJobRegistry

    from app.workers import queue as queue_module

    conn = MagicMock()
    conn.zrangebyscore.return_value = [b"job-a:exec-1", b"job-b:exec-2"]
    fetched = [MagicMock(started_at=None), None]
    with _patch.object(StartedJobRegistry, "cleanup") as cleanup, _patch.object(
        queue_module.RqJob, "fetch_many", return_value=fetched,
    ) as fetch_many:
        result = queue_module._running_ahead(conn, "phylo_bulk")
    cleanup.assert_not_called()
    key, low, high = conn.zrangebyscore.call_args.args
    assert key == "rq:wip:phylo_bulk" and high == "+inf" and low > 0
    assert fetch_many.call_args.args[0] == ["job-a", "job-b"]
    assert result["running"] == 1
