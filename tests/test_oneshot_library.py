import unittest

from app.oneshot import shopify_library_rows


class ShopifyLibraryTests(unittest.TestCase):
    def test_each_product_image_keeps_its_gallery_index(self):
        rows = shopify_library_rows({
            "gid://shopify/Product/99": {
                "vendor": "COMME des GARÇONS",
                "productType": "Tops",
                "tags": ["Sheer"],
                "title": "Sheer Velour Top",
                "images": [
                    {"url": "https://cdn.shopify.com/a.jpg", "alt": "Front"},
                    {"url": "not-a-url", "alt": "skip"},
                    {"url": "https://cdn.shopify.com/b.jpg", "alt": ""},
                ],
            },
            "other": {"images": [{"url": "https://cdn.shopify.com/nope.jpg"}]},
        })
        self.assertEqual([row["id"] for row in rows], ["99-0", "99-2"])
        self.assertEqual(rows[0]["kind"], "shopify")
        self.assertEqual(rows[0]["name"], "Front")
        self.assertEqual(rows[1]["name"], "Photo 3")
        self.assertEqual(rows[0]["vendor"], "COMME des GARÇONS")
        self.assertIn("Shopify", rows[0]["keywords"])
        self.assertIn("width=640", rows[0]["thumb"])


if __name__ == "__main__":
    unittest.main()
