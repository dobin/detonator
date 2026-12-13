import unittest
from unittest.mock import Mock, patch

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


if __name__ == "__main__":
    unittest.main()