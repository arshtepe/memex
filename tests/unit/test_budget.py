"""A hook block that does not fit is shown to the model as a 2KB preview, so it has to fit (hooks/budget.py)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "hooks"))
import budget  # noqa: E402

ITEM = "- [{i:08x}] (preference, global, confidence 0.50)\n  WHEN:  situation number {n}\n  DO:    {body}\n"


def block(n, body="x" * 200, heading="## From memory, before you act"):
    return heading + "\n\n" + "\n".join(ITEM.format(i=k, n=k, body=body) for k in range(n))


class Fit(unittest.TestCase):
    def test_a_block_that_fits_is_untouched(self):
        b = block(2)
        self.assertEqual(budget.fit(b, 7000), b.rstrip())

    def test_items_are_dropped_from_the_tail_and_counted(self):
        out = budget.fit(block(40), 2000)
        self.assertLessEqual(budget.size(out), 2000)
        self.assertIn("- [00000000]", out, "the first memories are the ones kept")
        self.assertNotIn("- [00000027]", out)
        self.assertIn("more memories did not fit", out)

    def test_no_item_is_cut_in_half(self):
        """Half a rule is how 'never delete X' becomes 'delete X'."""
        out = budget.fit(block(30, body="never delete the production bucket"), 1200)
        for line in out.splitlines():
            if line.startswith("  DO:"):
                self.assertTrue(line.endswith("never delete the production bucket"), line)

    def test_whole_sections_go_when_items_are_not_enough(self):
        b = block(3) + "\n" + block(3, heading="## Also in memory") + "\n" + block(3, heading="## Sessions")
        out = budget.fit(b, 1500)
        self.assertLessEqual(budget.size(out), 1500)
        self.assertIn("## From memory, before you act", out, "the first section survives")
        self.assertNotIn("## Sessions", out)

    def test_a_shortened_rule_says_it_was_shortened(self):
        """Half a rule can mean its opposite, so a session must see that there is more to fetch."""
        out = budget.fit(block(1, body="Only use his API keys for running or testing the app. " * 40), 1000)
        self.assertLessEqual(budget.size(out), 1000)
        self.assertIn("shortened", out)
        self.assertIn("lessons_get", out)

    def test_shortening_stops_at_a_sentence(self):
        long_rule = "Never delete the production bucket. " + "Details follow. " * 60
        out = budget.condense(block(1, body=long_rule))
        do = [l for l in out.splitlines() if l.strip().startswith("DO:")][0]
        self.assertIn("Never delete the production bucket.", do)
        self.assertRegex(do, r"[.;:] …\[shortened", "the text before the marker ends at a sentence boundary")

    def test_prose_with_no_items_is_cut_with_a_marker(self):
        out = budget.fit("## Guidance\n\n" + "sentence. " * 500, 400)
        self.assertLessEqual(budget.size(out), 400)
        self.assertIn("cut here", out)

    def test_budget_is_bytes_not_characters(self):
        """Windows paths and non-ASCII memories make the two diverge; the limit is on the bytes sent."""
        out = budget.fit(block(20, body="Лучшая ночь " * 20), 2000)
        self.assertLessEqual(budget.size(out), 2000)

    def test_empty_stays_empty(self):
        self.assertEqual(budget.fit("", 7000), "")


if __name__ == "__main__":
    unittest.main()
