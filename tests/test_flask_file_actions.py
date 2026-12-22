import unittest
from unittest.mock import Mock, patch
from flask import render_template

from detonatorui.flask_app import app


class FileActionProxyTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
        self.auth_enabled = patch("detonatorui.post.is_auth_enabled", return_value=False)
        self.auth_enabled.start()
        self.addCleanup(self.auth_enabled.stop)

    @patch("detonatorui.post.api_headers", return_value={"X-Auth-Password": "secret"})
    @patch("detonatorui.post.requests.post")
    def test_create_submission_proxies_form_and_auth(self, api_post, _api_headers):
        api_post.return_value = Mock(
            content=b'{"id": 42}',
            status_code=201,
            headers={"Content-Type": "application/json"},
        )

        response = self.client.post(
            "/api/files/7/createsubmission",
            data={"profile_name": "lab", "runtime": "30"},
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json, {"id": 42})
        api_post.assert_called_once_with(
            "http://localhost:8000/api/files/7/createsubmission",
            data={"profile_name": "lab", "runtime": "30"},
            headers={"X-Auth-Password": "secret"},
        )

    @patch("detonatorui.post.api_headers", return_value={"X-Auth-Password": "secret"})
    @patch("detonatorui.post.requests.post")
    def test_download_proxies_binary_body_and_attachment_header(self, api_post, _api_headers):
        api_post.return_value = Mock(
            content=b"file bytes",
            status_code=200,
            headers={
                "Content-Type": "application/octet-stream",
                "Content-Disposition": "attachment; filename=test.bin",
            },
        )

        response = self.client.post("/api/files/7/download")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"file bytes")
        self.assertEqual(
            response.headers["Content-Disposition"],
            "attachment; filename=test.bin",
        )
        api_post.assert_called_once_with(
            "http://localhost:8000/api/files/7/download",
            headers={"X-Auth-Password": "secret"},
        )

    @patch("detonatorui.post.api_headers", return_value={"X-Auth-Password": "secret"})
    @patch("detonatorui.post.requests.post")
    def test_repoll_proxies_and_returns_result(self, api_post, _headers):
        api_post.return_value = Mock(status_code=200, json=Mock(return_value={"matched": 1, "added": 1}))
        response = self.client.post("/api/submissions/293/repoll-mde")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["added"], 1)
        api_post.assert_called_once_with("http://localhost:8000/api/submissions/293/repoll-mde",
                                         headers={"X-Auth-Password": "secret"}, timeout=(5, 120))

    @patch("detonatorui.post.requests.post")
    def test_repoll_rejects_guest(self, api_post):
        with patch("detonatorui.post.is_auth_enabled", return_value=True):
            response = self.client.post("/api/submissions/293/repoll-mde")
        self.assertEqual(response.status_code, 401)
        api_post.assert_not_called()

    @patch("detonatorui.post.requests.post")
    def test_repoll_propagates_api_error(self, api_post):
        api_post.return_value = Mock(status_code=409, json=Mock(return_value={"detail": "Wait for polling"}))
        response = self.client.post("/api/submissions/293/repoll-mde")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json["error"], "Wait for polling")

    def test_repoll_button_is_admin_only(self):
        with app.test_request_context():
            for authenticated in (True, False):
                with self.subTest(authenticated=authenticated):
                    html = render_template("submission_details.html", submission={"id": 293, "file": {},
                                           "created_at": "2026-12-18T12:23:05", "updated_at": "2026-12-18T12:23:05"},
                                           IS_AUTHENTICATED=authenticated)
                    self.assertEqual('id="repoll-mde-button"' in html, authenticated)


if __name__ == "__main__":
    unittest.main()