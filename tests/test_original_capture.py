import unittest
from pathlib import Path

from app.folder import largest_capture


class OriginalCaptureTest(unittest.TestCase):
    def test_the_larger_copy_is_the_original(self):
        root = Path(__file__).resolve().parent / "_capture_tmp"
        root.mkdir(exist_ok=True)
        small = root / "small.jpg"
        large = root / "large.jpg"
        small.write_bytes(b"x" * 2000)
        large.write_bytes(b"x" * 8000)
        try:
            self.assertEqual(largest_capture([small, large]), large)
            self.assertIsNone(largest_capture([]))
        finally:
            small.unlink(missing_ok=True)
            large.unlink(missing_ok=True)
            root.rmdir()


if __name__ == "__main__":
    unittest.main()
