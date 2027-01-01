"""MDE polling configuration and timing tests without a database or network."""
import importlib.util
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch


class TestMdePolling(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        database = ModuleType("detonatorapi.database")
        for name in ("Submission", "SubmissionAlert", "Profile", "get_db_direct"):
            setattr(database, name, Mock())
        interface = ModuleType("detonatorapi.db_interface")
        interface.db_submission_add_log = Mock()
        interface.db_submission_change_status_quick = Mock()
        verdict = ModuleType("detonatorapi.edr_verdict")
        verdict.set_edr_verdict = Mock()
        client = ModuleType("detonatorapi.edr_cloud.mde_cloud_client")
        client.MdeCloudClient = Mock()
        root = Path(__file__).resolve().parents[1] / "detonatorapi/edr_cloud"
        replacements = {
            "detonatorapi.database": database,
            "detonatorapi.db_interface": interface,
            "detonatorapi.edr_verdict": verdict,
            "detonatorapi.edr_cloud.mde_cloud_client": client,
        }
        with patch.dict(sys.modules, replacements):
            spec = importlib.util.spec_from_file_location("detonatorapi.edr_cloud.edr_cloud", root / "edr_cloud.py")
            cls.base = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cls.base)
            with patch.dict(sys.modules, {"detonatorapi.edr_cloud.edr_cloud": cls.base}):
                spec = importlib.util.spec_from_file_location("detonatorapi.edr_cloud._test_mde", root / "mde_cloud_plugin.py")
                cls.mde = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(cls.mde)

    def configured_plugin(self, **settings):
        plugin = self.mde.CloudMdePlugin()
        plugin.InitializeClient({"edr_mde": {"tenant_id": "tenant", "client_id": "client", **settings}})
        return plugin

    def test_convert_mde_alerts_prefers_threat_display_name(self):
        plugin = self.configured_plugin()
        raw_alerts = [
            {
                "id": "alert-1",
                "title": "An active 'Bearfoos' malware was blocked",
                "threatDisplayName": "Trojan:Win32/Bearfoos.B!ml",
                "threatFamilyName": "Bearfoos",
                "severity": "low",
                "categories": ["Malware"],
                "detectionSource": "antivirus",
                "firstActivityDateTime": "2026-12-31T09:23:33.7546071Z",
            },
            {
                "id": "alert-2",
                "title": "A process was injected with potentially malicious code",
                "severity": "medium",
                "category": "DefenseEvasion",
                "detectionSource": "microsoftDefenderForEndpoint",
            },
        ]
        with patch.object(self.mde, "SubmissionAlert", side_effect=lambda **kw: SimpleNamespace(**kw)):
            converted = plugin.convert_mde_alerts(raw_alerts)

        self.assertEqual(converted[0].title, "Trojan:Win32/Bearfoos.B!ml")
        self.assertEqual(converted[0].additional_data, {
            "mde_title": "An active 'Bearfoos' malware was blocked",
        })
        self.assertEqual(converted[1].title, "A process was injected with potentially malicious code")
        self.assertEqual(converted[1].additional_data, {})

    def test_duration_defaults_and_validation(self):
        self.assertEqual(self.configured_plugin().polling_time, timedelta(minutes=5))
        self.assertEqual(self.configured_plugin(polling_time_minutes=15).polling_time, timedelta(minutes=15))
        self.assertEqual(self.configured_plugin(polling_time_minutes=0).polling_time, timedelta())
        self.assertEqual(self.base.EdrCloud().polling_time, timedelta(minutes=5))
        for value in (-1, 1.5, "15", True, None, 5256001):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.configured_plugin(polling_time_minutes=value)

    def test_poll_logs_window_and_remaining_time(self):
        plugin = self.configured_plugin(polling_time_minutes=2)
        plugin.mdeClient.fetch_alerts.return_value = []
        plugin.store_alerts = Mock()
        created = datetime(2026, 12, 18, 12, 23, 5, 678836)
        completed = datetime(2026, 12, 18, 12, 23, 8, 678836)
        submission = SimpleNamespace(id=293, created_at=created, completed_at=completed,
                                    profile=SimpleNamespace(data={"edr_mde": {"hostname": "host"}}), alerts=[])
        with patch.object(self.mde, "datetime", wraps=datetime) as clock, \
             patch.object(self.mde, "db_submission_add_log") as log:
            clock.utcnow.return_value = completed
            plugin.poll(Mock(), submission)
            self.assertEqual(log.call_args.args[2],
                             "MDE poll 293: 2026-12-18T12:23:05.678836-12:23:08.678836 UTC, remaining: 120s")
            plugin.mdeClient.fetch_alerts.assert_called_with("host", created, completed)
            clock.utcnow.return_value = completed + timedelta(minutes=3)
            plugin.poll(Mock(), submission)
            self.assertTrue(log.call_args.args[2].endswith("remaining: 0s"))
            submission.completed_at = None
            clock.utcnow.return_value = created + timedelta(days=1)
            plugin.poll(Mock(), submission)
            self.assertIn("-2026-12-19T12:23:05.678836 UTC, remaining: pending completion", log.call_args.args[2])
            plugin.mdeClient.fetch_alerts.assert_called_with("host", created, clock.utcnow.return_value)

    def test_new_alert_observation_is_logged_once_after_fetch(self):
        plugin = self.configured_plugin()
        created = datetime(2026, 12, 18, 12, 23, 5)
        observed = datetime(2026, 12, 18, 12, 34, 0, tzinfo=timezone.utc)
        alert = SimpleNamespace(alert_id="alert-1", title="test", raw=(
            '{"firstActivityDateTime":"2026-12-18T13:23:24+01:00",'
            '"createdDateTime":"2026-12-18T12:33:51Z"}'))
        submission = SimpleNamespace(id=293, created_at=created, completed_at=created + timedelta(seconds=28),
                                    profile=SimpleNamespace(data={"edr_mde": {"hostname": "host"}}), alerts=[])
        plugin.convert_mde_alerts = Mock(return_value=[alert, alert])
        plugin.store_alerts = Mock()
        events = []
        plugin.mdeClient.fetch_alerts.side_effect = lambda *args: events.append("fetch") or []
        with patch.object(self.mde, "datetime", wraps=datetime) as clock, \
             patch.object(self.mde, "db_submission_add_log") as log:
            clock.utcnow.return_value = created
            clock.now.side_effect = lambda *args: events.append("observed") or observed
            plugin.poll(Mock(), submission)
            submission.alerts = [alert]
            plugin.poll(Mock(), submission)
        self.assertEqual(events, ["fetch", "observed", "fetch", "observed"])
        messages = [call.args[2] for call in log.call_args_list if "first observed" in call.args[2]]
        self.assertEqual(len(messages), 1)
        for value in ("alert_id=alert-1", "observed_at=2026-12-18T12:34:00+00:00",
                      "activity_to_creation=627.000s", "creation_to_observation=9.000s",
                      "activity_to_observation=636.000s"):
            self.assertIn(value, messages[0])

    def test_observation_tolerates_invalid_timestamps_and_clock_skew(self):
        observed = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
        alert = SimpleNamespace(alert_id="alert-2", raw=(
            '{"firstActivityDateTime":"invalid","createdDateTime":"2026-12-18T12:01:00Z"}'))
        message = self.mde.format_mde_observation(alert, observed, "manual poll", 293)
        self.assertIn("activity_to_creation=unavailable", message)
        self.assertIn("creation_to_observation=-60.000s", message)
        self.assertIn("activity_to_observation=unavailable", message)
        alert.raw = "not json"
        self.assertIn("createdDateTime=unavailable", self.mde.format_mde_observation(alert, observed, "manual poll", 293))

    def test_monitor_honors_configured_deadline_and_final_poll(self):
        start = datetime(2026, 12, 18, 12, 23, 8)
        submission = SimpleNamespace(id=293, created_at=start - timedelta(minutes=1), completed_at=start,
                                     status="finished", edr_verdict="pending")
        db = Mock()
        db.query.return_value.filter.return_value.first.return_value = submission
        plugin = self.configured_plugin(polling_time_minutes=1)
        plugin.poll = Mock(return_value=True)
        plugin.finish_monitoring = Mock(return_value=True)
        with patch.object(self.base, "get_db_direct", return_value=db), \
             patch.object(self.base, "datetime", wraps=datetime) as clock, \
             patch.object(self.base.time, "sleep") as sleep:
            clock.utcnow.side_effect = [start, start + timedelta(seconds=59), start + timedelta(seconds=60)]
            plugin.monitor_loop(293)
        self.assertEqual(plugin.poll.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        plugin.finish_monitoring.assert_called_once()
        db.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()