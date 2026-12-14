import unittest
from fractions import Fraction

import cookn8_to_mealie as c


class QuantityTests(unittest.TestCase):
    def test_normalize_fixes_typos_but_keeps_ranges(self):
        self.assertEqual(c.normalize_qty("1-1/2"), "1 1/2")
        self.assertEqual(c.normalize_qty("1 /2"), "1/2")
        self.assertEqual(c.normalize_qty("1//8"), "1/8")
        self.assertEqual(c.normalize_qty("1/2-3/4"), "1/2-3/4")

    def test_parse_rejects_ranges_and_ambiguous_fractions(self):
        self.assertEqual(c.parse_qty("1 1/2"), Fraction(3, 2))
        for text in ("2 to 3", "2-3", "11/2", "4 41/2", "Sauce:"):
            self.assertIsNone(c.parse_qty(text), text)

    def test_plural_detection_on_ranges(self):
        self.assertTrue(c.is_plural_qty("1 to 2"))
        self.assertFalse(c.is_plural_qty("1/2"))


class PackageUnitTests(unittest.TestCase):
    def setUp(self):
        self.conv = c.Converter.__new__(c.Converter)
        self.conv.base_unit = lambda name: name

    def test_package_sizes_become_real_units(self):
        self.assertEqual(self.conv.split_package("(15-ounce) can", Fraction(2)), (30, "ounce", "(2 cans)"))
        self.assertEqual(self.conv.split_package("(1/4-ounce) package", None), (Fraction(1, 4), "ounce", "(1 package)"))
        self.assertEqual(self.conv.split_package("(1-pound 3.5-oz) package", Fraction(1))[:2], (Fraction(39, 2), "ounce"))
        self.assertEqual(self.conv.split_package("(2-liter) bottle", Fraction(1))[:2], (2, "liter"))
        self.assertIsNone(self.conv.split_package("cup", Fraction(1)))


class TextTests(unittest.TestCase):
    def test_steps_drop_existing_numbering_and_blank_lines(self):
        steps = c.split_steps("  1. Mix.\r\n\r\n2) Bake 350°.\r\nServe.")
        self.assertEqual(steps, ["Mix.", "Bake 350°.", "Serve."])

    def test_times_parsed_from_description(self):
        self.assertEqual(c.parse_times("PREP: 10 MIN   BAKE: 1 HR 5 MIN   STAND: 5 MIN"), (10, 65))

    def test_dsv_cells_cannot_break_delimiters(self):
        out = c.dsv(["A", "B"], [["x||||y", "z!@#%^&*()"]]).decode()
        self.assertEqual(out.count(c.ROW_SEP), 1)
        self.assertEqual(out.split(c.ROW_SEP)[1].count(c.COL_SEP), 1)


if __name__ == "__main__":
    unittest.main()
