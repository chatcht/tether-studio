"""Synthetic SKU → approval → mocked publish smoke for the enterprise RC."""
from __future__ import annotations

import os
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from app.image_pipeline.benchmark import SCENES, write_benchmark
from app.image_pipeline.paths import set_root
from app.image_pipeline.pipeline import process_bytes
from app.image_pipeline.schema import directive_for
from app.image_pipeline.settings import default_settings
from app.image_pipeline.storage import get_job, update_job
from app.normalize import decide, publish
from app.shopify_mock import SYNTHETIC_PRODUCT, mock_log_path, mock_publish


class RcSmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._bench = tempfile.TemporaryDirectory()
        cls.bench = Path(cls._bench.name)
        write_benchmark(cls.bench)

    @classmethod
    def tearDownClass(cls):
        cls._bench.cleanup()

    def setUp(self):
        self._jobs = tempfile.TemporaryDirectory()
        set_root(self._jobs.name)
        self.settings = default_settings()
        self.settings["quality"] = 100
        self._env = patch.dict(os.environ, {"TETHER_SHOPIFY_MODE": "mock"}, clear=False)
        self._env.start()

    def tearDown(self):
        self._env.stop()
        set_root(None)
        self._jobs.cleanup()

    def test_synthetic_sku_approve_mock_publish(self):
        scene_meta = next(item for item in SCENES if item["name"] == "ring")
        scene = self.bench / "ring.png"
        directive = directive_for(scene_meta["composition"], self.settings)
        job = process_bytes(
            scene.read_bytes(),
            f"{SYNTHETIC_PRODUCT['sku']}.png",
            {
                "title": SYNTHETIC_PRODUCT["title"],
                "vendor": SYNTHETIC_PRODUCT["vendor"],
                "product_id": SYNTHETIC_PRODUCT["id"],
                "sku": SYNTHETIC_PRODUCT["sku"],
            },
            self.settings,
            directive=directive,
            offline=True,
        )
        self.assertTrue(job.get("output_file"), job.get("error") or job.get("reasons"))
        update_job(
            job["id"],
            product_id=SYNTHETIC_PRODUCT["id"],
            media_id="gid://shopify/MediaImage/mock-source",
            image_index=1,
        )
        approved = decide(job["id"], "approve")
        self.assertEqual(approved["state"], "approved")

        published = publish(job["id"])
        self.assertTrue(str(published.get("shopify_media_id") or "").startswith("gid://shopify/MediaImage/mock-"))
        self.assertIn(published.get("shopify_status"), {"replaced", "added"})

        saved = get_job(job["id"])
        self.assertEqual(saved["product_id"], SYNTHETIC_PRODUCT["id"])
        log = mock_log_path()
        self.assertTrue(log.is_file())
        lines = [line for line in log.read_text().splitlines() if line.strip()]
        self.assertGreaterEqual(len(lines), 1)
        self.assertIn(SYNTHETIC_PRODUCT["id"], lines[-1])

    def test_mock_publisher_never_needs_live_credentials(self):
        media_id = mock_publish(SYNTHETIC_PRODUCT["id"], b"fake-jpeg-bytes", "SYN-SKU-1001.jpg", "gid://shopify/MediaImage/1", 0)
        self.assertTrue(media_id.startswith("gid://shopify/MediaImage/mock-"))


class OperatorEntrySmokeTest(unittest.TestCase):
    """Hit the process entry point an operator uses: python3 server.py → HTTP."""

    def test_status_endpoint_through_server(self):
        from http.server import ThreadingHTTPServer

        from app.handler import Handler

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        host, port = server.server_address
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = HTTPConnection(host, port, timeout=5)
            conn.request("GET", "/api/status")
            res = conn.getresponse()
            body = res.read().decode()
            self.assertEqual(res.status, 200)
            self.assertIn("openrouter", body)
            self.assertIn("models", body)
            conn.close()
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
