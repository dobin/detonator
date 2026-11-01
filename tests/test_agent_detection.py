"""Contract tests: no network, VM, sample execution, or persistent database writes."""
import importlib.util
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from detonatorapi.agent.agent_api import AgentApi, ExecutionFeedback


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
                api.GetEdrAlertsResponse.return_value = SimpleNamespace(alerts=[], detected=False)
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
                submission = SimpleNamespace(id=1, file=SimpleNamespace(filename="sample.exe"), profile=SimpleNamespace(data={}))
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


if __name__ == "__main__":
    unittest.main()