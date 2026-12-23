import unittest

from app.edits import edit_search_text, fold_search


class EditSearchTest(unittest.TestCase):
    def test_one_string_holds_photo_tags_and_shopify_fields(self):
        text = edit_search_text(
            {
                "filename": "annette.jpg",
                "vendor": "Annette Görtz",
                "title": "Flash Knit Dress",
                "sku": "800/black",
            },
            {"keywords": ["editorial", "lint"], "note": "hem"},
            {"productType": "Dresses", "handle": "flash-knit-dress", "tags": ["AW26"], "title": "Flash Knit Dress"},
        )
        folded = fold_search(text)
        self.assertEqual(folded, text)
        for token in ("editorial", "lint", "hem", "dresses", "flash-knit-dress", "aw26", "800/black", "gortz"):
            self.assertIn(token, text)

    def test_a_tag_match_and_a_product_match_share_the_same_string(self):
        tagged = edit_search_text({"filename": "a.jpg", "title": "Coat"}, {"keywords": ["Accessory"]}, {})
        typed = edit_search_text({"filename": "b.jpg", "title": "Scarf", "vendor": "Yohji Yamamoto"}, {}, {"productType": "Scarves"})
        self.assertIn("accessory", tagged)
        self.assertNotIn("scarves", tagged)
        self.assertIn("scarves", typed)
        self.assertIn("yohji yamamoto", typed)
        self.assertNotIn("accessory", typed)


if __name__ == "__main__":
    unittest.main()
