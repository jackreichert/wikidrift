"""Idea comparison. No model client."""

import inspect
import unittest
from pathlib import Path

from wikidrift.config.thresholds import confirmation_thresholds
from wikidrift.ideas import compare_ideas, normalize


def idea(thing, relation, value, sentence, **extra):
    row = {"thing": thing, "relation": relation, "value": value, "sentence": sentence}
    row.update(extra)
    return row


class IdeaComparison(unittest.TestCase):
    def test_reversed_order_is_not_a_change(self):
        first = idea("province", "name", "Judaea", "The province was Judaea.")
        second = idea("emperor", "response", "sent legions", "The emperor sent legions.")
        third = idea("war", "result", "many deaths", "The war caused many deaths.")
        before = [first, second, third]
        after = [third, first, second]

        self.assertEqual(compare_ideas(before, after), [])

    def test_different_ideas_in_the_same_positions_stay_apart(self):
        before = [idea("province", "name", "Judaea", "The province was Judaea.")]
        after = [idea("emperor", "response", "sent legions", "The emperor sent legions.")]

        rows = compare_ideas(before, after)

        self.assertEqual([row["kind"] for row in rows], ["removed", "added"])
        self.assertNotIn("changed", [row["kind"] for row in rows])

    def test_different_value_keeps_both_sentences(self):
        before = [idea("province", "name", "Judaea", "The province was Judaea.")]
        after = [idea("province", "name", "Syria Palaestina", "The province was Syria Palaestina.")]

        rows = compare_ideas(before, after)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "changed")
        self.assertEqual(rows[0]["before_sentence"], "The province was Judaea.")
        self.assertEqual(rows[0]["after_sentence"], "The province was Syria Palaestina.")
        self.assertEqual(rows[0]["before_value"], "Judaea")
        self.assertEqual(rows[0]["after_value"], "Syria Palaestina")

    def test_one_sided_key_is_an_addition_or_a_removal(self):
        removed = compare_ideas(
            [idea("province", "name", "Judaea", "The province was Judaea.")],
            [],
        )
        added = compare_ideas(
            [],
            [idea("emperor", "response", "sent legions", "The emperor sent legions.")],
        )

        self.assertEqual([row["kind"] for row in removed], ["removed"])
        self.assertEqual([row["kind"] for row in added], ["added"])

    def test_two_values_for_one_key_are_both_kept(self):
        before = [
            idea("province", "name", "roman province", "It was a roman province."),
            idea("province", "name", "jewish province", "It was a jewish province."),
        ]

        rows = compare_ideas(before, [])

        self.assertEqual([row["kind"] for row in rows], ["removed", "removed"])
        self.assertEqual(
            {row["before_value"] for row in rows},
            {"roman province", "jewish province"},
        )

    def test_two_values_against_one_are_not_collapsed_into_a_change(self):
        before = [
            idea("province", "name", "roman province", "It was a roman province."),
            idea("province", "name", "jewish province", "It was a jewish province."),
        ]
        after = [idea("province", "name", "Syria Palaestina", "It was Syria Palaestina.")]

        rows = compare_ideas(before, after)

        self.assertEqual(sorted(row["kind"] for row in rows), ["added", "removed", "removed"])

    def test_naming_miss_stays_a_removal_and_an_addition(self):
        before = [idea("Judaea", "renamed to", "Syria Palaestina", "Hadrian renamed Judaea.")]
        after = [idea("the province", "renamed to", "Syria Palaestina", "Hadrian renamed the province.")]

        rows = compare_ideas(before, after)

        self.assertEqual(sorted(row["kind"] for row in rows), ["added", "removed"])

    def test_same_thing_under_another_key_lowers_the_score(self):
        before = [idea("province", "name", "roman province", "It was a roman province.")]
        after = [idea("province", "called", "roman territory", "It was called a roman territory.")]

        rows = compare_ideas(before, after)

        self.assertEqual(sorted(row["kind"] for row in rows), ["added", "removed"])
        self.assertEqual({row["confidence"] for row in rows}, {0.67})

    def test_low_changed_score_is_kept(self):
        before = [idea("province", "name", "roman province", "It was a roman province.")]
        after = [idea("province", "name", "roman province today", "It is a roman province today.")]

        rows = compare_ideas(before, after)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "changed")
        self.assertEqual(rows[0]["confidence"], 0.33)

    def test_judaea_and_judea_stay_different(self):
        self.assertNotEqual(normalize("Judaea"), normalize("Judea"))
        before = [idea("Judaea", "name", "the province", "Judaea was the province.")]
        after = [idea("Judea", "name", "the province", "Judea was the province.")]

        rows = compare_ideas(before, after)

        self.assertEqual(sorted(row["kind"] for row in rows), ["added", "removed"])
        self.assertEqual({row["thing"] for row in rows}, {"Judaea", "Judea"})

    def test_normalization_is_only_case_punctuation_and_whitespace(self):
        self.assertEqual(normalize("  Judaea! "), normalize("judaea"))
        before = [idea("province", "name", "Judaea!", "The province was Judaea.")]
        after = [idea("Province", "Name", "  judaea ", "The province was Judaea.")]

        self.assertEqual(compare_ideas(before, after), [])

    def test_comparison_does_not_call_a_model(self):
        import wikidrift.ideas as ideas

        source = inspect.getsource(ideas)
        self.assertNotRegex(source, r"(?m)^\s*(import|from)\s+\S*(llm|openai|anthropic)")
        self.assertNotIn("ideas", confirmation_thresholds())
        feature = Path("tests/features/l2_lexical.feature").read_text(encoding="utf-8")
        self.assertIn("Vocabulary change is not meaning change", feature)
        self.assertEqual(compare_ideas([], []), [])
