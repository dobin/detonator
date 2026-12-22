"""One-shot MDE API tests using an in-memory database and mocked MDE."""
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


class TestMdeRepoll(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # database.py creates its tables at import time; never touch the user's DB.
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as temp:
            try:
                os.chdir(temp)
                from detonatorapi import database, token_auth, web_submissions
            finally:
                os.chdir(cwd)
        cls.database, cls.token_auth, cls.routes = database, token_auth, web_submissions

    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.database.Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.created = datetime(2026, 12, 18, 12, 23, 5)
        self.completed = self.created + timedelta(seconds=28)
        self.profile_data = {"edr_mde": {"tenant_id": "tenant", "client_id": "client", "hostname": "host"}}
        with self.sessions() as db:
            profile = self.database.Profile(name="test", connector="Live", port=8080, data=self.profile_data,
                                            comment="", password="")
            file = self.database.File(filename="sample", file_hash="hash")
            db.add_all([profile, file])
            db.flush()
            db.add(self.database.Submission(id=293, file_id=file.id, profile_id=profile.id,
                created_at=self.created, completed_at=self.completed, status="finished", absorber_status="finished",
                edr_verdict="not_detected", server_logs=""))
            db.commit()
        app = FastAPI()
        app.include_router(self.routes.router)
        def get_db():
            with self.sessions() as db:
                yield db
        app.dependency_overrides[self.database.get_db] = get_db
        self.client = TestClient(app)
        self.auth = patch.object(self.token_auth, "AUTH_PASSWORD", "secret")
        self.auth.start()
        self.addCleanup(self.auth.stop)
        self.addCleanup(self.engine.dispose)

    def request(self, authenticated=True):
        return self.client.post("/submissions/293/repoll-mde",
                                headers={"X-Auth-Password": "secret"} if authenticated else {})

    def plugin(self):
        plugin = Mock()
        plugin.InitializeClient.return_value = True
        plugin.mdeClient.fetch_alerts.return_value = [{"id": "alert-1"}]
        plugin.convert_mde_alerts.side_effect = lambda _: [self.database.SubmissionAlert(
            source="MDE Cloud Plugin", raw='{"firstActivityDateTime":"2026-12-18T12:23:24Z", "createdDateTime":"2026-12-18T12:33:51Z"}', alert_id="alert-1", title="alert", severity="low",
            category="Malware", detection_source="antivirus", detected_at=self.created, additional_data={})]
        return plugin

    def test_guest_is_rejected_by_api(self):
        with patch.object(self.routes, "CloudMdePlugin") as constructor:
            self.assertEqual(self.request(authenticated=False).status_code, 401)
            constructor.assert_not_called()

    def test_missing_submission_is_rejected(self):
        response = self.client.post("/submissions/999/repoll-mde", headers={"X-Auth-Password": "secret"})
        self.assertEqual(response.status_code, 404)

    def test_poll_stores_alert_once_without_resolving(self):
        plugin = self.plugin()
        with patch.object(self.routes, "CloudMdePlugin", return_value=plugin):
            first = self.request()
            second = self.request()
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["added"], 1)
        self.assertEqual(second.json()["added"], 0)
        plugin.mdeClient.fetch_alerts.assert_called_with(None, "host", self.created, self.completed)
        plugin.finish_monitoring.assert_not_called()
        with self.sessions() as db:
            row = db.get(self.database.Submission, 293)
            self.assertEqual(row.edr_verdict, "detected")
            self.assertEqual(len(row.alerts), 1)
            self.assertIn("Manual MDE poll", row.server_logs)
            self.assertEqual(row.server_logs.count("MDE alert first observed (manual poll)"), 1)
            self.assertIn("alert_id=alert-1", row.server_logs)
            self.assertIn("activity_to_creation=627.000s", row.server_logs)
            self.assertIn("activity_to_observation=", row.server_logs)

    def test_active_or_unconfigured_submission_is_rejected(self):
        for changes, status in (({"completed_at": None}, 409), ({"absorber_status": "running"}, 409),
                                ({"profile_data": {}}, 400)):
            with self.subTest(changes=changes):
                with self.sessions() as db:
                    row = db.get(self.database.Submission, 293)
                    row.completed_at, row.absorber_status = self.completed, "finished"
                    row.profile.data = self.profile_data
                    for key, value in changes.items():
                        if key == "profile_data":
                            row.profile.data = value
                        else:
                            setattr(row, key, value)
                    db.commit()
                self.assertEqual(self.request().status_code, status)

    def test_poll_failure_does_not_modify_submission(self):
        plugin = self.plugin()
        plugin.mdeClient.fetch_alerts.side_effect = RuntimeError("offline")
        with patch.object(self.routes, "CloudMdePlugin", return_value=plugin):
            self.assertEqual(self.request().status_code, 502)
        with self.sessions() as db:
            row = db.get(self.database.Submission, 293)
            self.assertEqual(row.edr_verdict, "not_detected")
            self.assertEqual(row.server_logs, "")
            self.assertEqual(row.alerts, [])

    def test_resubmission_during_fetch_discards_results(self):
        plugin = self.plugin()
        def resubmit(*args):
            with self.sessions() as db:
                row = db.get(self.database.Submission, 293)
                row.created_at = self.created + timedelta(minutes=10)
                row.completed_at = None
                row.edr_verdict = "pending"
                db.commit()
            return [{"id": "alert-1"}]
        plugin.mdeClient.fetch_alerts.side_effect = resubmit
        with patch.object(self.routes, "CloudMdePlugin", return_value=plugin):
            self.assertEqual(self.request().status_code, 409)
        with self.sessions() as db:
            row = db.get(self.database.Submission, 293)
            self.assertEqual(row.edr_verdict, "pending")
            self.assertEqual(row.alerts, [])
            self.assertNotIn("first observed", row.server_logs)

    def test_profile_change_during_fetch_discards_results(self):
        plugin = self.plugin()
        def change_profile(*args):
            with self.sessions() as db:
                row = db.get(self.database.Submission, 293)
                row.profile.data = {"edr_mde": {"hostname": "different"}}
                db.commit()
            return [{"id": "alert-1"}]
        plugin.mdeClient.fetch_alerts.side_effect = change_profile
        with patch.object(self.routes, "CloudMdePlugin", return_value=plugin):
            self.assertEqual(self.request().status_code, 409)
        with self.sessions() as db:
            row = db.get(self.database.Submission, 293)
            self.assertEqual(row.edr_verdict, "not_detected")
            self.assertEqual(row.alerts, [])


if __name__ == "__main__":
    unittest.main()