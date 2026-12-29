"""Contract tests: no network, VM, sample execution, or persistent database writes."""
import importlib.util
import sys
import unittest
import requests
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch
from sqlalchemy import Column, DateTime, Integer, String, create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

from detonatorapi.agent.agent_api import AgentApi, ExecutionFeedback
from detonatorapi.agent.rededr_agent import RedEdrAgentApi
from detonatorapi.agent.feedbackcontainer import FeedbackContainer


def apply_test_verdict(db, submission, verdict, expected_created_at=None):
    """In-memory object adapter; SQL concurrency rules are tested separately."""
    current = submission.edr_verdict
    if current == "file_detected" or current == "detected" and verdict != "file_detected":
        return
    if current in ("observation_failed", "error") and verdict in ("pending", "not_detected", "monitoring_disabled"):
        return
    submission.edr_verdict = verdict


class TestExecutionDetectionContract(unittest.TestCase):
    def execute(self, payload):
        api = AgentApi("127.0.0.1")
        response = Mock(status_code=200, text="")
        response.json.return_value = payload
        with patch("detonatorapi.agent.agent_api.requests.post", return_value=response):
            result = api.ExecFile("sample.exe", b"test", "C:\\drop", "", "exec")
        return api, result

    def test_write_detection_requires_explicit_no_execution(self):
        api, result = self.execute({"status": "virus", "detectionStage": "write", "executionStarted": False})
        self.assertEqual(result.unwrap(), ExecutionFeedback.FILE_DETECTED)
        self.assertIs(api.execution_started, False)

    def test_launch_detection_is_not_write_detection(self):
        for started in (False, None):
            with self.subTest(started=started):
                _, result = self.execute({"status": "virus", "detectionStage": "launch", "executionStarted": started})
                self.assertEqual(result.unwrap(), ExecutionFeedback.LAUNCH_BLOCKED)

    def test_legacy_or_inconsistent_detection_is_ambiguous(self):
        for payload in ({"status": "virus"}, {"status": "virus", "detectionStage": "write", "executionStarted": True}):
            with self.subTest(payload=payload):
                _, result = self.execute(payload)
                self.assertEqual(result.unwrap(), ExecutionFeedback.VIRUS)

    def test_unknown_status_fails_closed(self):
        _, result = self.execute({"status": "unexpected"})
        self.assertFalse(result.success)

    def test_edr_alert_with_null_detected_at_is_accepted(self):
        api = AgentApi("127.0.0.1")
        response = Mock(status_code=200, text="")
        response.json.return_value = {
            "success": True,
            "detected": True,
            "monitoringEnabled": True,
            "alerts": [{
                "alertId": "{A}",
                "source": "Defender Local",
                "title": "Behavior:Win32/DroppedKnownMalware",
                "severity": "Low",
                "category": "Suspicious Behavior",
                "detectionSource": "Unknown",
                "detectedAt": None,
                "raw": "{}",
            }],
        }
        with patch("detonatorapi.agent.agent_api.requests.get", return_value=response):
            result = api.GetEdrAlertsResponse()
        self.assertTrue(result.success)
        self.assertTrue(result.detected)
        self.assertEqual(len(result.alerts), 1)
        self.assertIsNone(result.alerts[0].detectedAt)

    def test_each_execution_resets_metadata(self):
        api, _ = self.execute({"status": "virus", "detectionStage": "write", "executionStarted": False})
        response = Mock(status_code=200)
        response.json.return_value = {"status": "ok", "pid": 123}
        with patch("detonatorapi.agent.agent_api.requests.post", return_value=response):
            api.ExecFile("sample.exe", b"test", "C:\\drop", "", "exec")
        self.assertIsNone(api.detection_stage)
        self.assertIsNone(api.execution_started)


class TestDetectionVerdicts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Load the real ingestion/worker functions with their infrastructure
        # imports replaced. Importing database.py otherwise creates a local DB.
        database = ModuleType("detonatorapi.database")
        for name in ("Submission", "SubmissionAlert", "get_db_direct"):
            setattr(database, name, Mock())
        settings = ModuleType("detonatorapi.settings")
        setattr(settings, "UPLOAD_DIR", "/unused")
        db_interface = ModuleType("detonatorapi.db_interface")
        for name in ("db_submission_change_status_quick", "db_submission_add_log", "db_submission_change_status"):
            setattr(db_interface, name, Mock())
        replacements = {
            "detonatorapi.database": database,
            "detonatorapi.settings": settings,
            "detonatorapi.db_interface": db_interface,
        }
        verdict_module = ModuleType("detonatorapi.edr_verdict")
        setattr(verdict_module, "set_edr_verdict", apply_test_verdict)
        replacements["detonatorapi.edr_verdict"] = verdict_module
        root = Path(__file__).resolve().parents[1]
        with patch.dict(sys.modules, replacements):
            spec = importlib.util.spec_from_file_location("_test_agent_interface", root / "detonatorapi/agent/agent_interface.py")
            assert spec is not None and spec.loader is not None
            cls.interface = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cls.interface)
        replacements["detonatorapi.agent.agent_interface"] = cls.interface
        cloud = ModuleType("detonatorapi.edr_cloud.edr_cloud")
        setattr(cloud, "EdrCloud", Mock())
        manager = ModuleType("detonatorapi.edr_cloud.edr_cloud_manager")
        setattr(manager, "get_relevant_edr_cloud_plugin", Mock(return_value=None))
        replacements.update({"detonatorapi.edr_cloud.edr_cloud": cloud, "detonatorapi.edr_cloud.edr_cloud_manager": manager})
        with patch.dict(sys.modules, replacements):
            spec = importlib.util.spec_from_file_location("_test_connector", root / "detonatorapi/connectors/connector.py")
            assert spec is not None and spec.loader is not None
            cls.connector = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cls.connector)

    def test_empty_poll_preserves_write_and_launch_detection(self):
        for verdict in ("file_detected", "detected"):
            with self.subTest(verdict=verdict):
                submission = SimpleNamespace(id=1, alerts=[], edr_verdict=verdict)
                api = Mock()
                api.GetEdrAlertsResponse.return_value = SimpleNamespace(alerts=[], detected=False, success=True)
                self.interface.absorb_agent_edr_data(Mock(), submission, api)
                self.assertEqual(submission.edr_verdict, verdict)

    def test_connector_maps_stages_without_claiming_write_for_legacy(self):
        cases = (
            (ExecutionFeedback.FILE_DETECTED, False, "file_detected", "no_execution"),
            (ExecutionFeedback.LAUNCH_BLOCKED, False, "detected", "no_execution"),
            (ExecutionFeedback.LAUNCH_BLOCKED, None, "detected", "launch_unconfirmed"),
            (ExecutionFeedback.VIRUS, None, "detected", "launch_unconfirmed"),
        )
        for feedback, started, verdict, phase in cases:
            with self.subTest(feedback=feedback, started=started):
                submission = SimpleNamespace(id=1, edr_verdict="", created_at=datetime.utcnow(), file=SimpleNamespace(filename="sample.exe"), profile=SimpleNamespace(data={}, vm_ip="127.0.0.1"))
                db = Mock()
                db.get.return_value = submission
                api = Mock(execution_started=started)
                # Execute the real worker synchronously, without sleeping.
                def thread_factory(target, args=()):
                    return SimpleNamespace(start=lambda: target(*args))
                with patch.object(self.connector, "get_db_direct", return_value=db), \
                     patch.object(self.connector, "create_agent_apis", return_value=(api, None)), \
                     patch.object(self.connector, "submit_file_to_agent", return_value=feedback), \
                     patch.object(self.connector, "absorb_agent_edr_data"), \
                     patch.object(self.connector.threading, "Thread", side_effect=thread_factory), \
                     patch.object(self.connector.time, "sleep"):
                    self.connector.ConnectorBase().process(1)
                self.assertEqual(submission.edr_verdict, verdict)
                self.assertEqual(submission.agent_phase, phase)

    def test_empty_live_poll_remains_pending(self):
        submission = SimpleNamespace(id=1, alerts=[], edr_verdict="pending")
        api = Mock()
        api.GetEdrAlertsResponse.return_value = SimpleNamespace(alerts=[], detected=False, success=True)
        self.interface.absorb_agent_edr_data(Mock(), submission, api)
        self.assertEqual(submission.edr_verdict, "pending")

    def test_failed_live_poll_does_not_assign_negative_verdict(self):
        for response in (None, SimpleNamespace(alerts=[], detected=False, success=False)):
            submission = SimpleNamespace(id=1, alerts=[], edr_verdict="pending")
            api = Mock()
            api.GetEdrAlertsResponse.return_value = response
            self.assertFalse(self.interface.absorb_agent_edr_data(Mock(), submission, api))
            self.assertEqual(submission.edr_verdict, "pending")

    def test_failed_agent_poll_reason_is_written_to_submission_log(self):
        self.interface.db_submission_add_log.reset_mock()
        submission = SimpleNamespace(id=7, alerts=[], edr_verdict="pending")
        api = Mock()
        api.GetEdrAlertsResponse.return_value = None
        api.last_error = "request to http://agent/api/logs/edr failed: Read timed out"
        self.assertFalse(self.interface.absorb_agent_edr_data(Mock(), submission, api))
        message = self.interface.db_submission_add_log.call_args.args[2]
        self.assertIn("EDR poll failed", message)
        self.assertIn("Read timed out", message)
        self.assertEqual(submission.edr_verdict, "pending")

    def test_finalization_distinguishes_negative_failed_disabled_and_cloud_pending(self):
        for success, enabled, cloud, expected in (
            (True, True, False, "not_detected"),
            (False, True, False, "observation_failed"),
            (True, False, False, "monitoring_disabled"),
            (True, True, True, "pending"),
            (True, False, True, "pending"),
        ):
            with self.subTest(success=success, enabled=enabled, cloud=cloud):
                submission = SimpleNamespace(id=1, alerts=[], edr_verdict="pending")
                api = Mock()
                api.GetEdrAlertsResponse.return_value = SimpleNamespace(alerts=[], detected=False, success=success, monitoringEnabled=enabled)
                self.interface.absorb_agent_edr_data(Mock(), submission, api, finalize=True, cloud_pending=cloud)
                self.assertEqual(submission.edr_verdict, expected)
                api.GetEdrAlertsResponse.assert_called_once_with(finalize=True)

    def test_failed_final_read_preserves_earlier_detection(self):
        for verdict in ("file_detected", "detected"):
            submission = SimpleNamespace(id=1, alerts=[], edr_verdict=verdict)
            api = Mock()
            api.GetEdrAlertsResponse.return_value = None
            self.interface.absorb_agent_edr_data(Mock(), submission, api, finalize=True)
            self.assertEqual(submission.edr_verdict, verdict)

    def run_worker(self, *, delayed=False, cloud=None, failed_final=False):
        submission = SimpleNamespace(id=1, alerts=[], edr_verdict="", runtime=3, agent_phase="", created_at=datetime.utcnow(),
            profile=SimpleNamespace(data={}, vm_ip="127.0.0.1"), file=SimpleNamespace(filename="benign.exe"))
        api, db = Mock(), Mock()
        db.get.return_value = submission
        calls = []
        def kill(**kwargs):
            self.assertEqual(submission.edr_verdict, "pending")
            self.assertEqual(submission.agent_phase, "observing")
            calls.append("kill")
            return True
        api.KillProcess.side_effect = kill
        def read(*, finalize=False):
            if finalize:
                calls.append("finalize")
            else:
                calls.append("poll")
            return SimpleNamespace(alerts=[], detected=delayed and "kill" in calls,
                success=not (failed_final and finalize), monitoringEnabled=True)
        api.GetEdrAlertsResponse.side_effect = read
        def thread_factory(target, args=(), **kwargs):
            # Run the process worker but leave the daemon cloud monitor queued.
            return SimpleNamespace(start=lambda: None if kwargs.get("daemon") else target(*args))
        with patch.object(self.connector, "get_db_direct", return_value=db), \
             patch.object(self.connector, "create_agent_apis", return_value=(api, None)), \
             patch.object(self.connector, "submit_file_to_agent", return_value=ExecutionFeedback.OK), \
             patch.object(self.connector, "get_relevant_edr_cloud_plugin", return_value=cloud), \
             patch.object(self.connector.threading, "Thread", side_effect=thread_factory), \
             patch.object(self.connector.time, "sleep"):
            self.connector.ConnectorBase().process(1)
        api.KillProcess.assert_called_once_with(stop_collection=False)
        self.assertEqual(calls[-1], "finalize")
        self.assertGreater(calls[calls.index("kill") + 1:].count("poll"), 1)
        return submission

    def test_worker_collects_delayed_post_kill_alerts(self):
        self.assertEqual(self.run_worker(delayed=True).edr_verdict, "detected")

    def test_worker_finalizes_only_after_grace(self):
        self.assertEqual(self.run_worker().edr_verdict, "not_detected")

    def test_worker_failure_is_not_clean(self):
        self.assertEqual(self.run_worker(failed_final=True).edr_verdict, "observation_failed")

    def test_worker_keeps_cloud_verdict_pending(self):
        cloud = Mock()
        cloud.InitializeClient.return_value = True
        self.assertEqual(self.run_worker(cloud=cloud).edr_verdict, "pending")

    def failure_worker(self, *, feedback=ExecutionFeedback.ERROR, submit_error=None,
                       lock_failure=False, cleanup_error=False, final_error=False,
                       trace_error=False, output_error=False, missing=False, rejected=False):
        submission = SimpleNamespace(id=1, alerts=[], edr_verdict="", runtime=0, status="processing",
            agent_phase="", created_at=datetime.utcnow(), profile=SimpleNamespace(data={}, vm_ip="127.0.0.1"),
            file=SimpleNamespace(filename="test.bin"))
        db, api, rededr = Mock(), Mock(execution_started=False), Mock()
        api.attempt_rejected = rejected
        db.get.return_value = None if missing else submission
        api.AcquireLock.return_value = FeedbackContainer.error("already owned") if lock_failure else FeedbackContainer.ok()
        api.KillProcess.return_value = FeedbackContainer.ok()
        api.ReleaseLock.return_value = FeedbackContainer.ok()
        api.GetEdrAlertsResponse.return_value = SimpleNamespace(success=True, alerts=[], detected=False, monitoringEnabled=True)
        if cleanup_error:
            api.KillProcess.side_effect = requests.Timeout("cleanup timed out")
        if output_error:
            api.GetProcessOutput.side_effect = RuntimeError("output unavailable")
        rededr.StartTrace.return_value = FeedbackContainer.ok()
        rededr.StopTrace.return_value = True
        if trace_error:
            rededr.StopTrace.side_effect = RuntimeError("reset failed")
        def submit(*args):
            if submit_error:
                raise RuntimeError("upload accepted but response processing failed")
            return feedback
        def absorb(*args, **kwargs):
            if final_error and kwargs.get("finalize"):
                raise RuntimeError("database ingestion failed")
            return True
        with patch.object(self.connector, "get_db_direct", return_value=db), \
             patch.object(self.connector, "create_agent_apis", return_value=(api, rededr)), \
             patch.object(self.connector, "submit_file_to_agent", side_effect=submit), \
             patch.object(self.connector, "absorb_agent_edr_data", side_effect=absorb) as collect, \
             patch.object(self.connector, "get_relevant_edr_cloud_plugin", return_value=None), \
             patch.object(self.connector.time, "sleep"):
            self.connector._process_submission(1, 0)
        db.close.assert_called_once()
        return submission, api, rededr, collect

    def test_blocked_and_failed_attempts_always_get_cleanup(self):
        for feedback in (ExecutionFeedback.ERROR, ExecutionFeedback.FILE_DETECTED, ExecutionFeedback.LAUNCH_BLOCKED):
            with self.subTest(feedback=feedback):
                row, api, rededr, collect = self.failure_worker(feedback=feedback)
                api.KillProcess.assert_called_once_with(stop_collection=False)
                api.ReleaseLock.assert_called_once()
                rededr.StopTrace.assert_called_once()
                self.assertTrue(any(call.kwargs.get("finalize") for call in collect.call_args_list))
                self.assertEqual(row.status, "processed")  # Managed teardown remains reachable.
                if feedback == ExecutionFeedback.ERROR:
                    self.assertEqual(row.agent_phase, "error")

    def test_unhandled_upload_error_recovers_remote_resources_and_marks_error(self):
        row, api, rededr, _ = self.failure_worker(submit_error=True)
        api.KillProcess.assert_called_once_with(stop_collection=False)
        api.ReleaseLock.assert_called_once()
        rededr.StopTrace.assert_called_once()
        self.assertEqual(row.status, "processed")
        self.assertEqual(row.agent_phase, "error")
        self.assertIsNotNone(row.completed_at)

    def test_cleanup_and_finalization_failure_cannot_skip_unlock(self):
        row, api, rededr, _ = self.failure_worker(cleanup_error=True, final_error=True)
        self.assertEqual(api.KillProcess.call_count, 3)  # bounded idempotent retries
        api.GetEdrAlertsResponse.assert_called_once_with(finalize=True)
        api.ReleaseLock.assert_called_once()
        rededr.StopTrace.assert_called_once()
        self.assertEqual(row.status, "cleanup_required")

    def test_trace_and_output_failure_cannot_skip_agent_unlock(self):
        row, api, _, _ = self.failure_worker(trace_error=True, output_error=True)
        api.ReleaseLock.assert_called_once()
        self.assertEqual(row.status, "processed")
        self.assertEqual(row.agent_phase, "error")

    def test_failed_lock_does_not_kill_or_unlock_someone_elses_run(self):
        row, api, rededr, collect = self.failure_worker(lock_failure=True)
        api.KillProcess.assert_not_called()
        api.ReleaseLock.assert_not_called()
        rededr.StopTrace.assert_not_called()
        collect.assert_not_called()
        self.assertEqual(row.status, "error")

    def test_missing_submission_closes_database_without_remote_actions(self):
        _, api, _, _ = self.failure_worker(missing=True)
        api.AcquireLock.assert_not_called()
        api.KillProcess.assert_not_called()

    def test_rejected_attempt_does_not_import_previous_collection(self):
        row, api, _, collect = self.failure_worker(rejected=True)
        api.KillProcess.assert_not_called()
        collect.assert_not_called()
        api.ReleaseLock.assert_called_once()
        self.assertEqual(row.status, "error")

    def test_failed_cleanup_after_final_read_stays_reserved_without_post_freeze_retry(self):
        row, api, _, _ = self.failure_worker(cleanup_error=True)
        self.assertEqual(api.KillProcess.call_count, 2)
        self.assertEqual(row.status, "cleanup_required")


class TestAgentHttpFailures(unittest.TestCase):
    def test_normal_unlock_preserves_owner_check(self):
        api = AgentApi("127.0.0.1")
        with patch("detonatorapi.agent.agent_api.requests.post", return_value=Mock(status_code=200)) as post:
            self.assertTrue(api.ReleaseLock().success)
        post.assert_called_once_with("http://127.0.0.1:8080/api/lock/release",
                                     params={"owner_token": api._lock_owner}, timeout=(3.0, 30.0))

    def test_force_unlock_omits_owner_token(self):
        with patch("detonatorapi.agent.agent_api.requests.post", return_value=Mock(status_code=200)) as post:
            self.assertTrue(AgentApi("127.0.0.1").ReleaseLock(force=True).success)
        post.assert_called_once_with("http://127.0.0.1:8080/api/lock/release", params={}, timeout=(3.0, 30.0))

    def test_force_unlock_reports_agent_errors(self):
        for failure in (None, requests.Timeout("agent unavailable")):
            with patch("detonatorapi.agent.agent_api.requests.post", side_effect=failure,
                       return_value=Mock(status_code=500, text="unlock failed")):
                self.assertFalse(AgentApi("127.0.0.1").ReleaseLock(force=True).success)

    def test_lost_lock_acquire_response_reconciles_only_matching_owner(self):
        for owned in (False, True):
            api = AgentApi("127.0.0.1")
            response = Mock(status_code=200)
            response.json.return_value = {"in_use": True, "ownedByRequester": owned}
            with patch("detonatorapi.agent.agent_api.requests.post", side_effect=requests.Timeout("response lost")) as post, \
                 patch("detonatorapi.agent.agent_api.requests.get", return_value=response) as get:
                result = api.AcquireLock()
            self.assertEqual(result.success, owned)
            self.assertEqual(post.call_count, 1)
            self.assertEqual(post.call_args.kwargs["params"], get.call_args.kwargs["params"])

    def test_execution_http_timeout_and_invalid_json_are_errors_without_retry(self):
        for failure in (requests.Timeout("request timed out"), ValueError("not json")):
            api = AgentApi("127.0.0.1")
            response = Mock(status_code=502, text="upstream unavailable")
            response.json.side_effect = failure
            with patch("detonatorapi.agent.agent_api.requests.post", side_effect=failure if isinstance(failure, requests.Timeout) else None,
                       return_value=response) as post:
                result = api.ExecFile("test.bin", b"test", "C:\\drop", "", "exec")
            self.assertFalse(result.success)
            self.assertEqual(post.call_count, 1)
            self.assertEqual(post.call_args.kwargs["timeout"], (3.0, 180.0))

    def test_malformed_success_pid_is_rejected(self):
        for pid in (None, True, "123", -12):
            response = Mock(status_code=200)
            response.json.return_value = {"status": "ok", "pid": pid}
            with patch("detonatorapi.agent.agent_api.requests.post", return_value=response):
                self.assertFalse(AgentApi("127.0.0.1").ExecFile("test", b"x", "C:\\drop", "", "exec").success)

    def test_cleanup_requires_explicit_success_not_just_http_200(self):
        for payload in ({"status": "error", "message": "still running"}, {"status": "unknown"}, [], None):
            response = Mock(status_code=200, text="cleanup failure")
            response.json.return_value = payload
            with patch("detonatorapi.agent.agent_api.requests.post", return_value=response):
                self.assertFalse(AgentApi("127.0.0.1").KillProcess().success)

    def test_unknown_lock_state_fails_closed(self):
        for payload in ({}, {"in_use": "false"}, []):
            response = Mock(status_code=200)
            response.json.return_value = payload
            with patch("detonatorapi.agent.agent_api.requests.get", return_value=response):
                self.assertTrue(AgentApi("127.0.0.1").IsInUse())

    def test_all_agent_requests_have_finite_timeouts(self):
        api = AgentApi("127.0.0.1")
        response = Mock(status_code=200, text="logs")
        response.json.return_value = {"in_use": False, "status": "ok", "pid": 123, "success": True, "detected": False, "alerts": []}
        with patch("detonatorapi.agent.agent_api.requests.get", return_value=response) as get, \
             patch("detonatorapi.agent.agent_api.requests.post", return_value=response) as post, \
             patch("detonatorapi.agent.agent_api.requests.delete", return_value=response) as delete:
            api.IsInUse()
            api.GetLockStatus()
            api.IsReachable()
            api.AcquireLock()
            api.ReleaseLock()
            api.ClearAgentLogs()
            api.GetAgentLogs()
            api.GetProcessOutput()
            api.GetEdrAlertsResponse()
            api.GetEdrAlertsResponse(finalize=True)
            api.KillProcess()
            api.ExecFile("test", b"x", "C:\\drop", "", "exec")
        for request in (get, post, delete):
            for call in request.call_args_list:
                timeout = call.kwargs.get("timeout")
                self.assertIsNotNone(timeout)
                values = timeout if isinstance(timeout, tuple) else (timeout,)
                self.assertTrue(all(value > 0 for value in values))

    def test_rededr_requests_are_bounded_and_missing_api_is_failure(self):
        response = Mock(status_code=200, text="logs")
        rededr = RedEdrAgentApi("127.0.0.1", 8081)
        with patch("detonatorapi.agent.rededr_agent.requests.post", return_value=response) as post, \
             patch("detonatorapi.agent.rededr_agent.requests.get", return_value=response) as get:
            rededr.StartTrace(["test"])
            rededr.StopTrace()
            rededr.GetEvents()
            rededr.GetAgentLogs()
            rededr.IsReachable()
        for request in (post, get):
            self.assertTrue(all(call.kwargs.get("timeout") is not None for call in request.call_args_list))
        response.status_code = 404
        with patch("detonatorapi.agent.rededr_agent.requests.post", return_value=response):
            self.assertFalse(rededr.StartTrace(["test"]).success)


class TestVerdictDatabaseConcurrency(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Minimal real ORM schema: exercise the actual conditional SQL updates
        # without importing database.py or writing the user's database.
        base = declarative_base()
        class Submission(base):
            __tablename__ = "submissions"
            id = Column(Integer, primary_key=True)
            edr_verdict = Column(String, default="pending")
            created_at = Column(DateTime)
        cls.model = Submission
        cls.engine = create_engine("sqlite://")
        base.metadata.create_all(cls.engine)
        cls.session = sessionmaker(bind=cls.engine, expire_on_commit=False)
        module = ModuleType("detonatorapi.database")
        setattr(module, "Submission", Submission)
        with patch.dict(sys.modules, {"detonatorapi.database": module}):
            spec = importlib.util.spec_from_file_location("_test_verdict_sql", Path(__file__).resolve().parents[1] / "detonatorapi/edr_verdict.py")
            assert spec is not None and spec.loader is not None
            cls.verdict_module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cls.verdict_module)

    def test_stale_negative_update_cannot_erase_cloud_detection(self):
        with self.session() as local, self.session() as cloud:
            submission = self.model(edr_verdict="pending")
            local.add(submission)
            local.commit()
            cloud_submission = cloud.get(self.model, submission.id)
            self.verdict_module.set_edr_verdict(cloud, cloud_submission, "detected")
            cloud.commit()
            self.assertEqual(submission.edr_verdict, "pending")  # stale ORM state
            self.verdict_module.set_edr_verdict(local, submission, "not_detected")
            local.commit()
            self.assertEqual(submission.edr_verdict, "detected")

    def test_file_detection_and_observation_errors_are_not_downgraded(self):
        for initial, proposed in (("file_detected", "detected"), ("file_detected", "pending"),
                                  ("detected", "observation_failed"), ("observation_failed", "not_detected")):
            with self.subTest(initial=initial, proposed=proposed), self.session() as db:
                submission = self.model(edr_verdict=initial)
                db.add(submission)
                db.commit()
                self.verdict_module.set_edr_verdict(db, submission, proposed)
                db.commit()
                self.assertEqual(submission.edr_verdict, initial)


    def test_old_attempt_cannot_finalize_new_attempt(self):
        with self.session() as db:
            created = datetime.utcnow()
            submission = self.model(edr_verdict="pending", created_at=created)
            db.add(submission)
            db.commit()
            self.verdict_module.set_edr_verdict(db, submission, "not_detected", expected_created_at=created - timedelta(minutes=1))
            db.commit()
            self.assertEqual(submission.edr_verdict, "pending")


class TestCloudObservationFinalization(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        database = ModuleType("detonatorapi.database")
        for name in ("Submission", "SubmissionAlert", "Profile", "get_db_direct"):
            setattr(database, name, Mock())
        interface = ModuleType("detonatorapi.db_interface")
        for name in ("db_submission_add_log", "db_submission_change_status_quick"):
            setattr(interface, name, Mock())
        verdict = ModuleType("detonatorapi.edr_verdict")
        setattr(verdict, "set_edr_verdict", apply_test_verdict)
        with patch.dict(sys.modules, {"detonatorapi.database": database,
                                     "detonatorapi.db_interface": interface,
                                     "detonatorapi.edr_verdict": verdict}):
            spec = importlib.util.spec_from_file_location("_test_cloud", Path(__file__).resolve().parents[1] / "detonatorapi/edr_cloud/edr_cloud.py")
            assert spec is not None and spec.loader is not None
            cls.module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cls.module)

    def run_monitor(self, *, verdict="pending", failure=False, incomplete=False, resubmit=False, abnormal=False):
        submission = SimpleNamespace(id=1, edr_verdict=verdict, created_at=datetime.utcnow() - timedelta(minutes=10),
            completed_at=None if abnormal else datetime.utcnow() - timedelta(minutes=6),
            status="error" if abnormal else "finished")
        db = Mock()
        db.query.return_value.filter.return_value.first.return_value = submission
        monitor = self.module.EdrCloud()
        def poll(db, row):
            self.assertNotEqual(row.edr_verdict, "not_detected")
            if resubmit:
                row.created_at = datetime.utcnow()
                row.completed_at = None
                row.status = "processing"
            if failure:
                raise RuntimeError("cloud unavailable")
            return not incomplete
        monitor.poll = Mock(side_effect=poll)
        monitor.finish_monitoring = Mock(return_value=True)
        with patch.object(self.module, "get_db_direct", return_value=db), patch.object(self.module.time, "sleep"):
            monitor.monitor_loop(1)
        db.close.assert_called_once()
        return submission, monitor

    def test_cloud_performs_final_poll_before_negative_verdict(self):
        submission, monitor = self.run_monitor()
        self.assertEqual(submission.edr_verdict, "not_detected")
        self.assertEqual(submission.absorber_status, "finished")
        monitor.poll.assert_called_once()

    def test_failed_or_incomplete_cloud_poll_is_not_clean(self):
        for failure, incomplete in ((True, False), (False, True)):
            submission, _ = self.run_monitor(failure=failure, incomplete=incomplete)
            self.assertEqual(submission.edr_verdict, "observation_failed")
            self.assertEqual(submission.absorber_status, "error")

    def test_cloud_cannot_erase_local_detection_or_failure(self):
        for verdict in ("file_detected", "detected", "observation_failed"):
            submission, _ = self.run_monitor(verdict=verdict)
            self.assertEqual(submission.edr_verdict, verdict)

    def test_old_cloud_monitor_does_not_finalize_resubmitted_row(self):
        submission, monitor = self.run_monitor(resubmit=True)
        self.assertEqual(submission.edr_verdict, "pending")
        monitor.finish_monitoring.assert_not_called()

    def test_cloud_exits_failed_if_local_worker_never_completed(self):
        submission, monitor = self.run_monitor(abnormal=True)
        self.assertEqual(submission.edr_verdict, "observation_failed")
        monitor.poll.assert_not_called()


class TestEdrResponseHealth(unittest.TestCase):
    def read(self, payload, finalize=False, status_code=200):
        api = AgentApi("127.0.0.1")
        response = Mock(status_code=status_code)
        response.json.return_value = payload
        with patch("detonatorapi.agent.agent_api.requests.get", return_value=response) as get, \
             patch("detonatorapi.agent.agent_api.requests.post", return_value=response) as post:
            result = api.GetEdrAlertsResponse(finalize=finalize)
        return result, get, post

    def test_finalization_uses_explicit_stop_endpoint(self):
        result, get, post = self.read({"success": True, "detected": False, "alerts": []}, finalize=True)
        assert result is not None
        self.assertTrue(result.success)
        get.assert_not_called()
        post.assert_called_once_with("http://127.0.0.1:8080/api/logs/edr/stop", timeout=(3.0, 30.0))

    def test_string_booleans_and_malformed_alerts_are_not_healthy(self):
        for payload in ({"success": "false", "detected": False, "alerts": []},
                        {"success": True, "detected": False},
                        {"success": True, "detected": False, "alerts": None},
                        {"success": True, "detected": "false", "alerts": []},
                        {"success": True, "detected": False, "alerts": [{"invalid": "alert"}]}):
            result, _, _ = self.read(payload)
            self.assertTrue(result is None or not result.success)

    def test_disabled_monitoring_is_preserved(self):
        result, _, _ = self.read({"success": True, "detected": False, "alerts": [], "monitoringEnabled": False})
        assert result is not None
        self.assertTrue(result.success)
        self.assertFalse(result.monitoringEnabled)

    def test_old_agent_without_stop_endpoint_cannot_produce_final_negative(self):
        result, _, _ = self.read({}, finalize=True, status_code=404)
        self.assertIsNone(result)

    def test_edr_request_failure_records_reason(self):
        api = AgentApi("127.0.0.1")
        with patch("detonatorapi.agent.agent_api.requests.get", side_effect=requests.Timeout("read timed out")):
            self.assertIsNone(api.GetEdrAlertsResponse())
        self.assertIn("read timed out", api.last_error)
        self.assertIn("/api/logs/edr", api.last_error)


if __name__ == "__main__":
    unittest.main()