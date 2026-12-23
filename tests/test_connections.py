import base64
import json
import os
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from app.connections import (
    classify_openrouter_failure,
    classify_shopify_token_failure,
    connection_status,
    redact_secret,
    save_openrouter_key,
    shopify_writes_allowed,
    upsert_env,
)
from app.shopify import begin_write, clear_token_cache, finish_write, shopify_token, write_ledger


class ConnectionsTest(unittest.TestCase):
    def test_secrets_are_redacted(self):
        self.assertEqual(redact_secret(""), {"configured": False, "hint": ""})
        self.assertTrue(redact_secret("shpss_abcdefghijklmnop")["configured"])
        self.assertTrue(redact_secret("shpss_abcdefghijklmnop")["hint"].endswith("mnop"))
        self.assertNotIn("shpss", redact_secret("shpss_abcdefghijklmnop")["hint"])

    def test_shopify_failure_classes(self):
        self.assertEqual(classify_shopify_token_failure(401, {"error": "invalid_client"}), "reauthorize")
        self.assertEqual(
            classify_shopify_token_failure(403, {"error_description": "Oauth error shop_not_permitted"}),
            "reinstall",
        )
        self.assertEqual(classify_shopify_token_failure(503, {}), "temporary_outage")

    def test_openrouter_failure_classes(self):
        self.assertEqual(classify_openrouter_failure(401, {"error": {"message": "Invalid API key"}}), "bad_key")
        self.assertEqual(classify_openrouter_failure(403, {"error": {"message": "key revoked"}}), "revoked")
        self.assertEqual(classify_openrouter_failure(402, {"error": {"message": "credits"}}), "credits")
        self.assertEqual(classify_openrouter_failure(429, {}), "rate_limited")
        self.assertEqual(classify_openrouter_failure(503, {}), "temporary_outage")

    def test_production_never_enables_writes_by_default(self):
        with patch.dict(os.environ, {"TETHER_DEPLOY_MODE": "production", "TETHER_SHOPIFY_WRITES": "", "TETHER_SHOPIFY_MODE": "live"}, clear=False):
            self.assertFalse(shopify_writes_allowed())
        with patch.dict(
            os.environ,
            {"TETHER_DEPLOY_MODE": "production", "TETHER_SHOPIFY_WRITES": "1", "TETHER_SHOPIFY_MODE": "live"},
            clear=False,
        ):
            self.assertTrue(shopify_writes_allowed())

    def test_production_skips_workstation_shopify_fallback(self):
        from app.http_util import shopify_config

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text("TETHER_DEPLOY_MODE=production\n")
            with patch("app.http_util.ENV_PATH", env_path), patch.dict(os.environ, {"TETHER_DEPLOY_MODE": "production", "SHOPIFY_STORE": "", "SHOPIFY_CLIENT_ID": "", "SHOPIFY_CLIENT_SECRET": ""}, clear=False):
                cfg = shopify_config()
                self.assertFalse(cfg.get("SHOPIFY_STORE"))

    def test_status_never_leaks_secrets(self):
        with patch.dict(
            os.environ,
            {
                "SHOPIFY_STORE": "acme.myshopify.com",
                "SHOPIFY_CLIENT_ID": "client-id-value-1234",
                "SHOPIFY_CLIENT_SECRET": "super-secret-value",
                "OPENROUTER_API_KEY": "sk-or-v1-secret-key-9999",
                "TETHER_SHOPIFY_MODE": "mock",
            },
            clear=False,
        ):
            payload = json.dumps(connection_status())
            self.assertNotIn("super-secret-value", payload)
            self.assertNotIn("sk-or-v1-secret-key-9999", payload)
            self.assertNotIn("client-id-value-1234", payload)

    def test_upsert_env_and_openrouter_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            with patch("app.connections.ENV_PATH", env_path), patch("app.http_util.ENV_PATH", env_path):
                changed = upsert_env({"OPENROUTER_API_KEY": "sk-or-v1-abcdefghijklmnopqrstuvwxyz"})
                self.assertEqual(changed, ["OPENROUTER_API_KEY"])
                text = env_path.read_text()
                self.assertIn("OPENROUTER_API_KEY=sk-or-v1-abcdefghijklmnopqrstuvwxyz", text)
                result = save_openrouter_key({"apiKey": "sk-or-v1-abcdefghijklmnopqrstuvwxyz"})
                self.assertIn("saved", result)
                self.assertNotIn("sk-or-v1", json.dumps(result["status"]["openrouter"]["key"]))

    def test_token_renewal_is_bounded(self):
        clear_token_cache()
        calls = {"n": 0}

        def flaky(url, **kwargs):
            calls["n"] += 1
            return 401, {"error": "invalid_client", "error_description": "rejected"}

        with patch.dict(
            os.environ,
            {
                "SHOPIFY_STORE": "acme.myshopify.com",
                "SHOPIFY_CLIENT_ID": "cid",
                "SHOPIFY_CLIENT_SECRET": "sec",
                "TETHER_SHOPIFY_MODE": "live",
            },
            clear=False,
        ):
            with self.assertRaises(Exception):
                shopify_token(http_post=flaky)
            with self.assertRaises(Exception):
                shopify_token(http_post=flaky)
        self.assertEqual(calls["n"], 1)  # second attempt blocked by backoff

    def test_ambiguous_write_is_not_replayed(self):
        clear_token_cache()
        begin_write("normalize-publish:job1", {"jobId": "job1"})
        finish_write("normalize-publish:job1", ok=False, ambiguous=True, result="timeout")
        with self.assertRaises(Exception) as ctx:
            begin_write("normalize-publish:job1", {"jobId": "job1"})
        self.assertIn("ambiguous", str(ctx.exception).lower())
        ledger = write_ledger()
        self.assertEqual(ledger["normalize-publish:job1"]["state"], "ambiguous")


class SetupHttpTest(unittest.TestCase):
    def test_operator_setup_and_viewer_boundary(self):
        os.environ["TETHER_AUTH_DISABLED"] = ""
        os.environ["TETHER_DEPLOY_MODE"] = "local"
        os.environ["TETHER_OPERATOR_TOKEN"] = "op-secret-setup"
        os.environ["TETHER_VIEWER_TOKEN"] = "view-secret-setup"
        os.environ["TETHER_SHOPIFY_MODE"] = "mock"

        from app.handler import Handler

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        host, port = server.server_address
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # Viewer can read redacted status.
            conn = HTTPConnection(host, port, timeout=5)
            token = base64.b64encode(b"viewer:view-secret-setup").decode()
            conn.request("GET", "/api/connections", headers={"Authorization": f"Basic {token}"})
            res = conn.getresponse()
            body = json.loads(res.read().decode())
            self.assertEqual(res.status, 200)
            self.assertEqual(body["role"], "viewer")
            dumped = json.dumps(body)
            self.assertNotIn("op-secret-setup", dumped)
            self.assertNotIn("view-secret-setup", dumped)
            conn.close()

            # Viewer cannot save credentials.
            conn = HTTPConnection(host, port, timeout=5)
            conn.request(
                "POST",
                "/api/connections/mode",
                body=json.dumps({"mode": "mock"}),
                headers={"Authorization": f"Basic {token}", "Content-Type": "application/json"},
            )
            res = conn.getresponse()
            self.assertEqual(res.status, 403)
            conn.close()

            # Operator can switch mode with synthetic probe.
            conn = HTTPConnection(host, port, timeout=5)
            op = base64.b64encode(b"operator:op-secret-setup").decode()
            conn.request(
                "POST",
                "/api/connections/probe",
                body=json.dumps({"provider": "shopify", "synthetic": True, "state": "reauthorize"}),
                headers={"Authorization": f"Basic {op}", "Content-Type": "application/json"},
            )
            res = conn.getresponse()
            payload = json.loads(res.read().decode())
            self.assertEqual(res.status, 200)
            self.assertEqual(payload["status"]["shopify"]["state"], "reauthorize")
            self.assertNotIn("secret", json.dumps(payload).lower().replace("clientsecret", ""))
            conn.close()

            # Setup page is served.
            conn = HTTPConnection(host, port, timeout=5)
            conn.request("GET", "/setup", headers={"Authorization": f"Basic {op}"})
            res = conn.getresponse()
            html = res.read().decode()
            self.assertEqual(res.status, 200)
            self.assertIn("client credentials", html.lower())
            self.assertNotIn("op-secret-setup", html)
            conn.close()
        finally:
            server.shutdown()
            server.server_close()
            os.environ.pop("TETHER_OPERATOR_TOKEN", None)
            os.environ.pop("TETHER_VIEWER_TOKEN", None)


class HumanApprovalPublishTest(unittest.TestCase):
    def test_qa_approved_without_human_decision_cannot_publish(self):
        import tempfile

        from app.image_pipeline.benchmark import write_benchmark
        from app.image_pipeline.paths import set_root
        from app.image_pipeline.pipeline import process_bytes
        from app.image_pipeline.schema import directive_for
        from app.image_pipeline.settings import default_settings
        from app.image_pipeline.storage import update_job
        from app.normalize import publish

        bench = tempfile.TemporaryDirectory()
        jobs = tempfile.TemporaryDirectory()
        try:
            root = Path(bench.name)
            write_benchmark(root)
            set_root(jobs.name)
            settings = default_settings()
            settings["quality"] = 100
            settings["auto_approve"] = True
            scene = next(item for item in __import__("app.image_pipeline.benchmark", fromlist=["SCENES"]).SCENES if item["name"] == "ring")
            job = process_bytes(
                (root / "ring.png").read_bytes(),
                "ring.png",
                {"title": "Ring", "vendor": "TetherRC", "product_id": "gid://shopify/Product/900001"},
                settings,
                directive=directive_for(scene["composition"], settings),
                offline=True,
            )
            update_job(job["id"], product_id="gid://shopify/Product/900001", state="approved", decision="")
            with self.assertRaises(ValueError):
                publish(job["id"], uploader=lambda *_a, **_k: "gid://shopify/MediaImage/1")
        finally:
            set_root(None)
            bench.cleanup()
            jobs.cleanup()


if __name__ == "__main__":
    unittest.main()
