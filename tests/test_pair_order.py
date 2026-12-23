import unittest

from app.pair import _edit_images, _edit_instruction, _source_bytes


class PairOrderTest(unittest.TestCase):
    def test_the_main_photo_is_sent_at_both_ends(self):
        ordered = [{"role": "main", "id": "main"}, {"role": "reference", "id": "ref"}]
        framed = _edit_images(ordered)
        self.assertEqual([item["id"] for item in framed], ["main", "ref", "main"])

    def test_an_add_in_stays_between_the_two_copies(self):
        ordered = [
            {"role": "main", "id": "main"},
            {"role": "reference", "id": "ref"},
            {"role": "addin", "id": "add"},
        ]
        framed = _edit_images(ordered)
        self.assertEqual([item["id"] for item in framed], ["main", "ref", "add", "main"])

    def test_one_photo_is_not_copied(self):
        ordered = [{"role": "main", "id": "main"}]
        self.assertEqual(_edit_images(ordered), ordered)

    def test_the_instruction_edits_the_main_photo(self):
        ordered = [{"role": "main"}, {"role": "reference"}, {"role": "addin"}]
        text = _edit_instruction(ordered, "use the collar from the other photo")
        self.assertIn("Image 1 is the photograph to edit.", text)
        self.assertIn("Image 4 is that same photograph again.", text)
        self.assertIn("Leave Image 2's person, pose, framing, and garment out of the output.", text)
        self.assertIn("Image 3 is an object to place into Image 1", text)
        self.assertTrue(text.endswith("The output is wrong if it shows a middle image instead of Image 1."))

    def test_a_search_photo_needs_a_real_id(self):
        with self.assertRaises(ValueError):
            _source_bytes({"source": "find", "id": "not-a-photo"})


if __name__ == "__main__":
    unittest.main()
