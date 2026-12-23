import unittest

from app.home import _vendor_stats, season_choice


class HomeSellThroughTest(unittest.TestCase):
    def test_sell_through_splits_by_product_type(self):
        products = [
            {"id": "gid://shopify/Product/1", "vendor": "Yohji Yamamoto", "productType": "Jacket", "totalInventory": 1, "onlineStoreUrl": "https://example.com/a"},
            {"id": "gid://shopify/Product/2", "vendor": "Yohji Yamamoto", "productType": "Jacket", "totalInventory": 1},
            {"id": "gid://shopify/Product/3", "vendor": "Yohji Yamamoto", "productType": "Trouser", "totalInventory": 3},
            {"id": "gid://shopify/Product/4", "vendor": "Yohji Yamamoto", "productType": "", "totalInventory": 1},
        ]
        sold = {
            "gid://shopify/Product/1": 3,
            "gid://shopify/Product/3": 1,
        }
        rows = _vendor_stats(products, sold)
        self.assertEqual(len(rows), 1)
        vendor = rows[0]
        self.assertEqual(vendor["products"], 4)
        self.assertEqual(vendor["online"], 25)
        self.assertEqual(vendor["sellThrough"], 40)
        by_type = {row["type"]: row for row in vendor["types"]}
        self.assertEqual(by_type["Jacket"]["sellThrough"], 60)
        self.assertEqual(by_type["Jacket"]["products"], 2)
        self.assertEqual(by_type["Trouser"]["sellThrough"], 25)
        self.assertEqual(by_type["No type"]["sellThrough"], 0)
        self.assertEqual([row["type"] for row in vendor["types"]], ["Jacket", "Trouser", "No type"])

    def test_season_choice_is_30_or_90_days(self):
        self.assertEqual(season_choice("90d"), "90D")
        self.assertEqual(season_choice("30D"), "30D")
        self.assertEqual(season_choice("FW26"), "30D")
        self.assertEqual(season_choice(""), "30D")


if __name__ == "__main__":
    unittest.main()
