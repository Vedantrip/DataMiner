from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pyminer import db, suggest


class SuggestTests(unittest.TestCase):
    def test_returns_keyword_sentences_with_pages(self):
        text = (
            "[PAGE 1]\n"
            "The ministry published a new cyber security framework for all agencies.\n"
            "Page one also has filler text with no keywords at all here.\n"
            "[PAGE 2]\n"
            "CERT-In reported a major cyber attack on critical infrastructure.\n"
        )
        items = suggest.candidate_quotes(text, limit=5)
        self.assertGreaterEqual(len(items), 1)
        pages = {item["page_number"] for item in items}
        self.assertTrue(pages.issubset({1, 2}))
        for item in items:
            self.assertIn("page_number", item)
            self.assertIn("quote", item)
            self.assertIn("score", item)
            self.assertIn("terms", item)
            self.assertGreater(item["score"], 0)

    def test_skips_already_coded_quotes(self):
        from pyminer import verify
        text = "[PAGE 1]\nThe ministry published a new cyber security framework.\n"
        coded = {verify.normalise("The ministry published a new cyber security framework.")}
        items = suggest.candidate_quotes(text, already_coded=coded, limit=5)
        self.assertEqual(items, [])

    def test_empty_text(self):
        self.assertEqual(suggest.candidate_quotes(""), [])
        self.assertEqual(suggest.candidate_quotes(None), [])

    def test_respects_limit(self):
        text = "[PAGE 1]\n" + "\n".join(
            f"Sentence {i} mentions cyber security and policy framework guidelines." for i in range(20)
        )
        items = suggest.candidate_quotes(text, limit=3)
        self.assertEqual(len(items), 3)


if __name__ == "__main__":
    unittest.main()
