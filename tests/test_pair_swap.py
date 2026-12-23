import unittest
from pathlib import Path
from unittest.mock import patch

from app.pair import _product_images, pair_swap_product


OLD = "gid://shopify/MediaImage/11"
NEW = "gid://shopify/MediaImage/22"
PRODUCT = "gid://shopify/Product/9"


def _shot(media_id, position, index):
    return {
        "id": media_id,
        "position": position,
        "index": index,
        "url": f"https://cdn.shopify.com/{index}.jpg",
        "alt": "",
    }


class PairSwapTest(unittest.TestCase):
    def test_a_video_keeps_the_next_photo_in_its_real_slot(self):
        images = _product_images({
            "media": {"nodes": [
                {"id": "gid://shopify/MediaImage/1", "image": {"url": "https://cdn.shopify.com/a.jpg", "altText": "Front"}},
                {"id": "gid://shopify/Video/2"},
                {"id": "gid://shopify/MediaImage/3", "image": {"url": "https://cdn.shopify.com/b.jpg", "altText": ""}},
            ]},
        })
        self.assertEqual(images[0]["position"], 0)
        self.assertEqual(images[1]["index"], 1)
        self.assertEqual(images[1]["position"], 2)
        self.assertEqual(images[1]["id"], "gid://shopify/MediaImage/3")

    def test_swap_needs_a_photo_that_is_on_the_product(self):
        with self.assertRaisesRegex(ValueError, "Pick a photo"):
            pair_swap_product("a" * 16, PRODUCT, "gid://shopify/Product/9")
        current = {"productId": PRODUCT, "images": [_shot("gid://shopify/MediaImage/10", 0, 0)]}
        with patch("app.pair.pair_file"), patch("app.pair.pair_product", return_value=current), patch("app.pair._attach_pair_image") as attach:
            with self.assertRaisesRegex(ValueError, "no longer on the product"):
                pair_swap_product("b" * 16, PRODUCT, OLD)
        attach.assert_not_called()

    def test_the_edit_takes_the_photos_place_and_the_old_one_is_removed(self):
        before = {
            "productId": PRODUCT,
            "title": "Coat",
            "vendor": "Yohji Yamamoto",
            "imageAlt": "Coat",
            "imageName": "coat.jpg",
            "images": [_shot("gid://shopify/MediaImage/10", 0, 0), _shot(OLD, 2, 1)],
        }
        shifted = {
            **before,
            "images": [_shot("gid://shopify/MediaImage/10", 0, 0), _shot(OLD, 3, 1), _shot(NEW, 4, 2)],
        }
        done = {
            **before,
            "images": [_shot("gid://shopify/MediaImage/10", 0, 0), _shot(NEW, 2, 1)],
        }
        seen = {"n": 0}

        def product(_product_id):
            seen["n"] += 1
            if seen["n"] == 1:
                return before
            if seen["n"] == 2:
                return shifted
            return done

        with patch("app.pair.pair_file"), \
             patch("app.pair.pair_product", side_effect=product), \
             patch("app.pair._attach_pair_image", return_value=NEW) as attach, \
             patch("app.pair._reorder_media") as reorder, \
             patch("app.pair._delete_media") as delete, \
             patch("app.pair.time.sleep"):
            result = pair_swap_product("c" * 16, PRODUCT, OLD)
        attach.assert_called_once()
        reorder.assert_called_once_with(PRODUCT, NEW, 3)
        delete.assert_called_once_with(PRODUCT, OLD)
        self.assertEqual([image["id"] for image in result["product"]["images"]], ["gid://shopify/MediaImage/10", NEW])
        self.assertNotIn(OLD, [image["id"] for image in result["product"]["images"]])
        self.assertEqual(result["note"], "The edit replaced that photo.")

    def test_a_failed_move_leaves_the_old_photo(self):
        current = {
            "productId": PRODUCT,
            "imageAlt": "Coat",
            "imageName": "coat.jpg",
            "images": [_shot(OLD, 1, 0)],
        }
        with patch("app.pair.pair_file"), \
             patch("app.pair.pair_product", return_value=current), \
             patch("app.pair._attach_pair_image", return_value=NEW), \
             patch("app.pair._reorder_media", side_effect=RuntimeError("Shopify said no")), \
             patch("app.pair._delete_media") as delete:
            with self.assertRaisesRegex(RuntimeError, "did not take that photo's place"):
                pair_swap_product("d" * 16, PRODUCT, OLD)
        delete.assert_not_called()

    def test_the_pair_page_puts_shopify_photos_under_the_edit(self):
        html = Path("static/pair.html").read_text()
        self.assertLess(html.index('id="stage"'), html.index('id="live-photos"'))
        self.assertIn("/api/pair/swap", html)
        self.assertIn("The edit takes its place", html)
        self.assertIn("const disabled = swapping", html)
        self.assertNotIn("busy || !image.id", html)


if __name__ == "__main__":
    unittest.main()
