import unittest
from pathlib import Path

from app.find import _is_read, _wants_unread


class FindUnreadTest(unittest.TestCase):
    def test_a_photo_is_unread_until_it_has_a_saved_read(self):
        self.assertFalse(_is_read(None))
        self.assertFalse(_is_read({}))
        self.assertFalse(_is_read({"read": None}))
        self.assertTrue(_is_read({"read": {"channel": "editorial"}}))

    def test_the_unread_query_is_a_switch(self):
        self.assertTrue(_wants_unread("1"))
        self.assertTrue(_wants_unread("yes"))
        self.assertFalse(_wants_unread(""))
        self.assertFalse(_wants_unread("0"))

    def test_the_find_page_has_the_unread_control_and_the_shopify_photo(self):
        html = Path("static/find.html").read_text()
        self.assertIn('id="unread"', html)
        self.assertIn('id="viewer-shop"', html)
        self.assertIn("/api/pair/product?id=", html)


if __name__ == "__main__":
    unittest.main()
