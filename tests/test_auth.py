import base64
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class AuthBoundaryTest(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(
            os.environ,
            {
                "TETHER_AUTH_DISABLED": "",
                "TETHER_DEPLOY_MODE": "local",
                "TETHER_OPERATOR_TOKEN": "op-secret",
                "TETHER_VIEWER_TOKEN": "view-secret",
            },
            clear=False,
        )
        self._env.start()

    def tearDown(self):
        self._env.stop()

    def test_bearer_operator_can_publish_path(self):
        from app.auth import ROLE_OPERATOR, authorize

        principal, err = authorize("POST", "/api/normalize/publish", "Bearer op-secret")
        self.assertIsNone(err)
        self.assertEqual(principal.role, ROLE_OPERATOR)

    def test_viewer_cannot_publish(self):
        from app.auth import authorize

        principal, err = authorize("POST", "/api/normalize/publish", "Bearer view-secret")
        self.assertEqual(err, "Operator role required for this action.")
        self.assertEqual(principal.role, "viewer")

    def test_viewer_can_read_status(self):
        from app.auth import ROLE_VIEWER, authorize

        principal, err = authorize("GET", "/api/status", "Bearer view-secret")
        self.assertIsNone(err)
        self.assertEqual(principal.role, ROLE_VIEWER)

    def test_missing_token_is_unauthorized(self):
        from app.auth import authorize

        principal, err = authorize("GET", "/api/status", None)
        self.assertIsNone(principal)
        self.assertEqual(err, "Sign in with a Tether token.")

    def test_health_is_public(self):
        from app.auth import authorize

        principal, err = authorize("GET", "/api/health", None)
        self.assertIsNone(err)
        self.assertEqual(principal.subject, "public")

    def test_basic_auth_accepts_password_token(self):
        from app.auth import ROLE_OPERATOR, authorize

        token = base64.b64encode(b"operator:op-secret").decode()
        principal, err = authorize("POST", "/api/edits/upload", f"Basic {token}")
        self.assertIsNone(err)
        self.assertEqual(principal.role, ROLE_OPERATOR)

    def test_production_requires_operator_token(self):
        from app.auth import production_auth_ready

        with patch.dict(os.environ, {"TETHER_DEPLOY_MODE": "production", "TETHER_OPERATOR_TOKEN": ""}):
            self.assertFalse(production_auth_ready())
        with patch.dict(os.environ, {"TETHER_DEPLOY_MODE": "production", "TETHER_OPERATOR_TOKEN": "op-secret"}):
            self.assertTrue(production_auth_ready())

    def test_production_auth_ignores_auth_disabled(self):
        from app.auth import auth_enabled, authorize

        with patch.dict(
            os.environ,
            {
                "TETHER_DEPLOY_MODE": "production",
                "TETHER_AUTH_DISABLED": "1",
                "TETHER_OPERATOR_TOKEN": "op-secret",
                "TETHER_VIEWER_TOKEN": "view-secret",
            },
        ):
            self.assertTrue(auth_enabled())
            principal, err = authorize("GET", "/api/status", None)
            self.assertIsNone(principal)
            self.assertEqual(err, "Sign in with a Tether token.")

    def test_data_root_isolation(self):
        from app.auth import data_root_is_isolated

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            inside = root / "data"
            inside.mkdir()
            outside = Path(tmp) / "runtime"
            outside.mkdir()
            self.assertFalse(data_root_is_isolated(str(inside), str(root)))
            self.assertTrue(data_root_is_isolated(str(outside), str(root)))


if __name__ == "__main__":
    unittest.main()
