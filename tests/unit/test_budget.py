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

    def test_quoted_words_make_room_for_rules(self):
        b = block(6).replace("\n  DO:", '\n  SAID:  "' + "word " * 80 + '"\n  DO:')
        out = budget.fit(b, 2300)
        self.assertNotIn("SAID:", out)
        self.assertNotIn("did not fit", out, "all six rules fit once the quotes are gone")
        self.assertIn("SAID:", budget.fit(b, 20000), "a block that fits keeps them")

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


class OwnHandoff(unittest.TestCase):
    """2026-12-21: a compacted session's own handoff came back from the server and the 7,000-byte trim dropped it whole.
    The hook lifts that section out before trimming and prints it after."""

    OWN = (budget.OWN_HANDOFF + "\n\nWritten by this session at 2026-12-21 13:17 UTC (`2a536698`, repo:x).\n"
           "CONSTRAINTS IN FORCE:\n  - don't push to main while we test\nLAST REPORT: tests pass")

    def test_the_own_handoff_is_lifted_out_and_survives_the_trim(self):
        body = block(40) + "\n\n" + self.OWN + "\n"
        rest, own = budget.split_own(body)
        self.assertNotIn(budget.OWN_HANDOFF, rest)
        self.assertIn("don't push to main while we test", own)
        out = budget.fit(rest, 2000) + "\n\n" + own
        self.assertIn("more memories did not fit", out, "the rest was trimmed")
        self.assertTrue(out.endswith("LAST REPORT: tests pass"), "and the handoff is all there, after it")

    def test_a_section_after_it_stays_with_the_rest(self):
        rest, own = budget.split_own(block(2) + "\n\n" + self.OWN + "\n\n## Sessions\n\nboard")
        self.assertIn("## Sessions", rest)
        self.assertNotIn("## Sessions", own)

    def test_an_oversized_handoff_is_cut_by_whole_lines(self):
        own = self.OWN + "\nRECENT ASKS:\n" + "\n".join(f"  - ask number {i} " + "x" * 100 for i in range(40))
        _, out = budget.split_own(block(1) + "\n\n" + own)
        self.assertLessEqual(budget.size(out), budget.OWN_MAX)
        self.assertIn("don't push to main", out)
        self.assertTrue(out.splitlines()[-1].endswith("x" * 100), "no line cut in half")

    def test_no_handoff_leaves_the_body_alone(self):
        b = block(3)
        self.assertEqual(budget.split_own(b), (b, ""))


if __name__ == "__main__":
    unittest.main()


class NotesKeepTheirItems(unittest.TestCase):
    """2026-09-24: condense() took every "    - ..." line out of notes, so session start showed "CONSTRAINTS IN FORCE:"
    with nothing under it. A note's items must survive; a rule's clipped continuation and provenance still go."""

    def test_note_items_survive_and_rule_tails_do_not(self):
        block = ("## recent notes (short-term)\n\n"
                 "- [aaaaaaaa-1111] (repo:x, today, constraint, auto)\n"
                 "  CONSTRAINTS IN FORCE:\n"
                 "    - setup new prod dashboard for web, don't change existing one\n\n"
                 "- [bbbbbbbb-2222] (lesson, global, confidence 0.9, observed, recorded 2d ago)\n"
                 "  WHEN:  pushing a branch\n"
                 "  DO:    run the checks first\n"
                 "    continuation of the rule that clip() already covers\n"
                 "  WHY:   2026-09-01 a push failed\n"
                 "    more of the why\n")
        out = budget.condense(block)
        self.assertIn("don't change existing one", out, "the constraint itself reaches the session")
        self.assertIn("CONSTRAINTS IN FORCE:", out)
        self.assertNotIn("continuation of the rule", out)
        self.assertNotIn("more of the why", out)
        self.assertNotIn("WHY:", out)
