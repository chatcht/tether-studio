import unittest

from app.nav import PAGES, apply_chrome, page_for, redirect_target


class PageCollapseTest(unittest.TestCase):
    def test_the_nav_keeps_face_card_and_drops_the_folded_pages(self):
        labels = [label for _href, label, _name, _blurb in PAGES]
        self.assertEqual(
            labels,
            ["Home", "Setup", "Shoot list", "Tether", "Edits", "Normalize", "Retouch", "Studio", "Search", "Pair", "Face card"],
        )

    def test_old_addresses_point_at_the_page_that_absorbed_them(self):
        self.assertEqual(redirect_target("/shots"), "/shoot-list?mode=type")
        self.assertEqual(redirect_target("/prompt-lab"), "/edits?mode=try")
        self.assertEqual(redirect_target("/find"), "/editorial?mode=read")
        self.assertEqual(redirect_target("/phone"), "/tether?mode=phone")
        self.assertIsNone(redirect_target("/face-card"))

    def test_a_mode_serves_the_folded_page(self):
        self.assertEqual(page_for("/shoot-list", "mode=type").name, "index.html")
        self.assertEqual(page_for("/edits", "mode=try").name, "prompt-lab.html")
        self.assertEqual(page_for("/editorial", "").name, "find.html")
        self.assertEqual(page_for("/editorial", "mode=read").name, "find.html")
        self.assertEqual(page_for("/retouch", "mode=fix").name, "pair.html")
        self.assertEqual(page_for("/retouch", "").name, "oneshot.html")
        self.assertEqual(page_for("/face-card", "").name, "face-card.html")

    def test_the_mode_bar_marks_the_open_mode(self):
        html = apply_chrome(b"<html><head></head><body><p>Hi</p></body></html>", "/editorial").decode()
        self.assertIn("Face card", html)
        self.assertNotIn(">Find<", html)
        self.assertNotIn('<div class="app-modes"', html)
        self.assertIn('href="/editorial" aria-current="page"', html)


if __name__ == "__main__":
    unittest.main()
