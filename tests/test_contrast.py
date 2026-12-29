"""Check palette parsing and luminance math. The site job gates the actual CSS pairs."""
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "viewer"))  # check_contrast isn't installed
import check_contrast as cc  # noqa: E402


class ContrastAA(unittest.TestCase):
    def test_last_root_declaration_wins(self):
        colors = cc.palette(":root {--ink:#fff; --bg:oklch(100% 0 0)} :root{--ink:#123456}")
        self.assertEqual(colors["ink"], (18, 52, 86))
        self.assertEqual(colors["bg"], (255, 255, 255))

    def test_reference_luminance(self):
        self.assertEqual(cc.rel_luminance((0, 0, 0)), 0)
        self.assertAlmostEqual(cc.rel_luminance((255, 255, 255)), 1)
        self.assertAlmostEqual(cc.rel_luminance((255, 0, 0)), 0.2126)

    def test_body_text_is_high_contrast(self):
        self.assertGreater(cc.contrast("ink", "paper"), 12.0)


if __name__ == "__main__":
    unittest.main()
