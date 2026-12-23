import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.face import FACE_PROMPT, face_instruction, face_make, face_order, rename_face_prompt, save_face_prompt
from app.pair import _edit_images


class FaceCardTest(unittest.TestCase):
    def test_the_product_photo_is_the_one_that_gets_edited(self):
        face = {"source": "find", "id": "a" * 16}
        main = {"source": "shopify", "productId": "gid://shopify/Product/1", "index": 0}
        ordered = face_order(face, main)
        framed = _edit_images(ordered)
        self.assertEqual([item["role"] for item in framed], ["main", "reference", "main"])
        self.assertEqual(framed[0]["productId"], "gid://shopify/Product/1")
        self.assertEqual(framed[1]["id"], "a" * 16)
        self.assertIs(framed[0], framed[2])

    def test_the_prompt_replaces_the_main_face_with_the_reference_face(self):
        text = face_instruction({"source": "find"}, {"source": "shopify"})
        self.assertIn(FACE_PROMPT, text)
        self.assertEqual(FACE_PROMPT, "replace main product model face with reference model face")
        self.assertIn("Image 1 is the photograph to edit.", text)
        self.assertIn("Image 3 is that same photograph again.", text)
        self.assertIn("Leave Image 2's person, pose, framing, and garment out of the output.", text)

    def test_a_rewritten_prompt_is_the_instruction(self):
        text = face_instruction({"source": "find"}, {"source": "shopify"}, "keep the jacket and use the reference face")
        self.assertIn("keep the jacket and use the reference face", text)
        self.assertNotIn(FACE_PROMPT, text)

    def test_each_prompt_edit_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "prompts.json"
            with patch("app.face.PROMPT_PATH", path):
                first = save_face_prompt("keep the jacket")
                save_face_prompt("soften the light")
                again = save_face_prompt("keep the jacket")
            self.assertEqual([row["text"] for row in again], ["keep the jacket", "soften the light"])
            self.assertEqual(again[0]["id"], first[0]["id"])

    def test_a_saved_prompt_can_be_renamed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "prompts.json"
            with patch("app.face.PROMPT_PATH", path):
                saved = save_face_prompt("keep the jacket")
                renamed = rename_face_prompt(saved[0]["id"], "Jacket face")
                again = save_face_prompt("keep the jacket")
            self.assertEqual(renamed[0]["name"], "Jacket face")
            self.assertEqual(renamed[0]["text"], "keep the jacket")
            self.assertEqual(again[0]["name"], "Jacket face")
            with self.assertRaisesRegex(ValueError, "Name the prompt"):
                rename_face_prompt(saved[0]["id"], "   ")

    def test_a_face_card_has_to_come_from_shopify_or_the_library(self):
        with self.assertRaisesRegex(ValueError, "face card"):
            face_make({"source": "upload"}, {"source": "find", "id": "a" * 16})


if __name__ == "__main__":
    unittest.main()
