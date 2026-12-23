"""Anti brute force tests."""
import unittest
from unittest.mock import patch

from fastapi import FastAPI, Form, Request
from fastapi.testclient import TestClient

from detonatorapi import rate_limit, token_auth
from detonatorui import auth, flask_app


class TestRateLimit(unittest.TestCase):
    def setUp(self):
        rate_limit.reset()
        self.addCleanup(rate_limit.reset)
        for module in (token_auth, flask_app, auth):
            patcher = patch.object(module, "AUTH_PASSWORD", "secret")
            patcher.start()
            self.addCleanup(patcher.stop)

        app = FastAPI()

        @app.get("/user")
        def user(request: Request):
            token_auth.get_user_from_request(request)
            return token_auth.get_user_from_request(request)

        @app.post("/profile")
        def profile(password: str = Form("")):
            token_auth.check_profile_password("p", "hunter2", password, status_code=403)

        self.api = TestClient(app)

    def test_cooldown_expires(self):
        with patch.object(rate_limit.time, "monotonic", return_value=100.0) as clock:
            for _ in range(rate_limit.MAX_ATTEMPTS):
                self.assertFalse(rate_limit.attempt("a", lambda: False))
            with self.assertRaises(rate_limit.TooManyAttempts):
                rate_limit.attempt("a", lambda: True)
            clock.return_value += rate_limit.COOLDOWN_SECONDS
            self.assertTrue(rate_limit.attempt("a", lambda: True))

    def test_api_admin_cooldown(self):
        for _ in range(rate_limit.MAX_ATTEMPTS):
            response = self.api.get("/user", headers={"Authorization": "Bearer wrong"})
            self.assertEqual(response.json(), "guest")
        response = self.api.get("/user", headers={"Authorization": "Bearer secret"})
        self.assertEqual(response.status_code, 429)
        self.assertIn("Retry-After", response.headers)
        # Guests without credentials are not affected
        self.assertEqual(self.api.get("/user").status_code, 200)

    def test_profile_cooldown(self):
        for _ in range(rate_limit.MAX_ATTEMPTS):
            self.assertEqual(self.api.post("/profile", data={"password": "no"}).status_code, 403)
        self.assertEqual(self.api.post("/profile", data={"password": "hunter2"}).status_code, 429)

    def test_ui_login_cooldown(self):
        client = flask_app.app.test_client()
        for _ in range(rate_limit.MAX_ATTEMPTS):
            self.assertEqual(client.post("/login", data={"password": "wrong"}).status_code, 302)
        response = client.post("/login", data={"password": "secret"})
        self.assertEqual(response.status_code, 429)
        self.assertIn(b"Too many failed attempts", response.data)


if __name__ == "__main__":
    unittest.main()
