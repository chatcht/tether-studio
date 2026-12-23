import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class InstallConfigTest(unittest.TestCase):
    def test_admin_store_prefers_explicit_slug(self):
        from app.http_util import shopify_admin_product_url, shopify_admin_store

        cfg = {
            "SHOPIFY_STORE": "tenant.myshopify.com",
            "SHOPIFY_ADMIN_STORE": "tenant-admin",
        }
        self.assertEqual(shopify_admin_store(cfg), "tenant-admin")
        self.assertEqual(
            shopify_admin_product_url("gid://shopify/Product/99", cfg),
            "https://admin.shopify.com/store/tenant-admin/products/99",
        )

    def test_admin_store_derives_from_myshopify_host(self):
        from app.http_util import shopify_admin_store

        self.assertEqual(
            shopify_admin_store({"SHOPIFY_STORE": "acme.myshopify.com", "SHOPIFY_ADMIN_STORE": ""}),
            "acme",
        )

    def test_check_install_script_exists(self):
        root = Path(__file__).resolve().parents[1]
        script = root / "scripts" / "check-install.sh"
        self.assertTrue(script.is_file())
        self.assertIn("server.py", script.read_text())


if __name__ == "__main__":
    unittest.main()
