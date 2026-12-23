import os
import unittest
from unittest.mock import patch
from app.connections import shopify_writes_allowed
from app.shopify_mock import mock_enabled
from app.shopify import shopify_graphql


class StudioDefaults(unittest.TestCase):
    @patch("app.http_util.load_env_file", return_value={})
    @patch.dict(os.environ, {}, clear=True)
    def test_default_and_opt_in(self, _):
        self.assertTrue(mock_enabled())
        os.environ["TETHER_SHOPIFY_MODE"] = "live"
        self.assertFalse(shopify_writes_allowed())
        with self.assertRaisesRegex(RuntimeError, "disabled"):
            shopify_graphql("mutation { test }")
        os.environ["TETHER_SHOPIFY_WRITES"] = "1"
        self.assertTrue(shopify_writes_allowed())
