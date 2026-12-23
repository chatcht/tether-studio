import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import pair


class PairChatTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "pair-chats.json"
        self._chats = pair.CHATS_PATH
        pair.CHATS_PATH = self.path

    def tearDown(self):
        pair.CHATS_PATH = self._chats
        self.tmp.cleanup()

    def test_a_season_tag_is_the_season(self):
        self.assertEqual(pair.pair_season(["Men's", "aw26", "Flat"]), "AW26")
        self.assertEqual(pair.pair_season(["SS 25"]), "SS25")
        self.assertEqual(pair.pair_season(["Spring", "Knit"]), "")

    def test_the_chat_is_named_for_the_product_then_the_vendor(self):
        self.assertEqual(
            pair.pair_chat_name("Flash Knit Dress", "Comme des Garçons"),
            "Flash Knit Dress · Comme des Garçons",
        )
        self.assertEqual(pair.pair_chat_name("", "", "flat.jpg"), "flat.jpg")

    def test_edits_stay_on_the_chat_and_the_list_is_newest_first(self):
        first = pair.record_pair_chat(
            {
                "title": "Flash Knit Dress",
                "vendor": "Comme des Garçons",
                "productType": "Dresses",
                "season": "AW26",
                "productId": "gid://shopify/Product/1",
                "prompt": "Lift the hem.",
                "slots": [{"source": "upload", "id": "u1", "preview": "blob:local"}],
            },
            {"id": "a" * 16, "prompt": "Lift the hem.", "label": "Dress"},
        )
        self.assertEqual(first["name"], "Flash Knit Dress · Comme des Garçons")
        self.assertEqual(first["vendor"], "Comme des Garçons")
        self.assertEqual(first["productType"], "Dresses")
        self.assertEqual(first["season"], "AW26")
        self.assertEqual(first["slots"], [None, None, None])

        second = pair.record_pair_chat(
            {
                "id": first["id"],
                "title": "Other",
                "vendor": "Other",
                "prompt": "Keep the collar.",
                "slots": [{
                    "source": "shopify",
                    "productId": "gid://shopify/Product/1",
                    "index": 0,
                    "preview": "https://cdn.shopify.com/dress.jpg",
                    "label": "Comme des Garçons · Flash Knit Dress",
                }],
            },
            {"id": "b" * 16, "prompt": "Keep the collar.", "productId": "gid://shopify/Product/1"},
        )
        self.assertEqual(second["name"], "Flash Knit Dress · Comme des Garçons")
        self.assertEqual([edit["id"] for edit in second["edits"]], ["a" * 16, "b" * 16])
        self.assertEqual(second["edits"][0]["mediaId"], "")
        self.assertEqual(second["slots"][0]["index"], 0)
        self.assertEqual(second["prompt"], "Keep the collar.")

        later = pair.record_pair_chat(
            {"title": "Coat", "vendor": "Yohji Yamamoto", "productType": "Outerwear", "season": "SS25"},
            {"id": "c" * 16, "label": "Coat"},
        )
        names = [chat["name"] for chat in pair.pair_chats()]
        self.assertEqual(names, [later["name"], first["name"]])

    def test_an_edit_remembers_the_product_photo_it_came_from(self):
        media = "gid://shopify/MediaImage/42"
        saved = pair.record_pair_chat(
            {
                "title": "Coat",
                "vendor": "Yohji Yamamoto",
                "productId": "gid://shopify/Product/1",
                "slots": [{
                    "source": "shopify",
                    "productId": "gid://shopify/Product/1",
                    "index": 2,
                    "mediaId": media,
                    "preview": "https://cdn.shopify.com/coat.jpg",
                }],
            },
            {
                "id": "9" * 16,
                "productId": "gid://shopify/Product/1",
                "mediaId": media,
            },
        )
        self.assertEqual(saved["edits"][0]["mediaId"], media)
        self.assertEqual(saved["slots"][0]["mediaId"], media)
        junk = pair.record_pair_chat(
            {"id": saved["id"], "title": "Coat", "vendor": "Yohji Yamamoto"},
            {"id": "8" * 16, "mediaId": "not-a-photo"},
        )
        self.assertEqual(junk["edits"][-1]["mediaId"], "")

    def test_the_pair_page_runs_the_gallery_and_attaches_each_edit(self):
        html = Path("static/pair.html").read_text()
        self.assertIn('id="gallery"', html)
        self.assertIn("Run the gallery", html)
        self.assertIn("data-attach-edit", html)
        self.assertIn("data-attach-media", html)
        self.assertLess(html.index('id="edit-rail"'), html.index('id="edit-targets"'))

    def test_the_same_image_is_not_stored_twice(self):
        saved = pair.record_pair_chat({"title": "Coat", "vendor": "Yohji Yamamoto"}, {"id": "d" * 16})
        again = pair.record_pair_chat({"id": saved["id"], "title": "Coat", "vendor": "Yohji Yamamoto"}, {"id": "d" * 16})
        self.assertEqual(len(again["edits"]), 1)

    def test_a_finished_chat_stays_unseen_until_it_is_opened(self):
        saved = pair.record_pair_chat(
            {"title": "Coat", "vendor": "Yohji Yamamoto"},
            {"id": "e" * 16, "prompt": "Soften the shadow."},
        )
        self.assertTrue(saved["unseen"])
        seen = pair.pair_mark_seen(saved["id"])
        self.assertFalse(seen["unseen"])
        again = pair.record_pair_chat(
            {"id": saved["id"], "title": "Coat", "vendor": "Yohji Yamamoto"},
            {"id": "f" * 16, "prompt": "Keep the collar."},
        )
        self.assertTrue(again["unseen"])
        self.assertEqual([edit["id"] for edit in again["edits"]], ["e" * 16, "f" * 16])

    def test_a_missing_chat_cannot_be_marked_seen(self):
        with self.assertRaises(ValueError):
            pair.pair_mark_seen("nope")

    def test_two_chats_can_be_saved_at_the_same_time(self):
        import threading

        barrier = threading.Barrier(2)
        errors = []

        def save(image_id, title):
            try:
                barrier.wait(2)
                pair.record_pair_chat(
                    {"title": title, "vendor": "Tether Studio", "productType": "Tops", "season": "AW26"},
                    {"id": image_id},
                )
            except Exception as err:
                errors.append(err)

        threads = [
            threading.Thread(target=save, args=("1" * 16, "One")),
            threading.Thread(target=save, args=("2" * 16, "Two")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(
            sorted(chat["name"] for chat in pair.pair_chats()),
            ["One · Tether Studio", "Two · Tether Studio"],
        )

    def test_a_missing_image_is_refused(self):
        with self.assertRaises(ValueError):
            pair.record_pair_chat({"title": "Coat"}, {"id": "nope"})

    def test_making_an_image_files_it_on_the_chat(self):
        with patch("app.pair._source_bytes", return_value=b"\xff\xd8\xff" + b"x" * 20), \
             patch("app.pair.studio_render", return_value=b"\xff\xd8\xff" + b"y" * 20), \
             patch("app.pair.PAIR_DIR", Path(self.tmp.name)):
            result = pair.pair_make(
                [{"source": "shopify", "role": "main", "productId": "gid://shopify/Product/1", "index": 0, "url": "https://cdn.shopify.com/a.jpg"}],
                "Whiten the ground.",
                chat={"title": "Coat", "vendor": "Yohji Yamamoto", "productType": "Outerwear", "season": "AW26"},
            )
        self.assertEqual(result["chat"]["name"], "Coat · Yohji Yamamoto")
        self.assertEqual(result["chat"]["edits"][0]["id"], result["id"])
        self.assertEqual(result["chat"]["season"], "AW26")


if __name__ == "__main__":
    unittest.main()
