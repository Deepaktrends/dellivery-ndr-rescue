"""Regression checks on the real pilot pack; never prints customer text."""
import json
import unittest
from collections import Counter
from pathlib import Path

from backend.pii import (
    LANGUAGE_HINTS,
    TOPIC_HINTS,
    PrivacyGateError,
    build_safe_model_hints,
)

DATA = Path(__file__).resolve().parents[1] / "eval" / "data" / "sample_conversations.jsonl"


class PilotDatasetTests(unittest.TestCase):
    def test_all_customer_turns_produce_allowed_hints_or_fail_closed(self):
        self.assertTrue(
            DATA.is_file(),
            f"Pilot dataset is missing: {DATA}. Run this test from the project containing eval/data/sample_conversations.jsonl.",
        )
        rows = [
            json.loads(line)
            for line in DATA.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(rows), 300, "Pilot dataset conversation count changed")

        sentinel = "PRIVACYCANARYZXQ73941"
        totals = Counter()
        for row in rows:
            self.assertIsInstance(row.get("customer_turns"), list)
            for turn in row["customer_turns"]:
                self.assertIsInstance(turn, str)
                totals["turns"] += 1
                try:
                    result = build_safe_model_hints(turn + " " + sentinel)
                except PrivacyGateError as exc:
                    self.assertNotIn(sentinel, str(exc))
                    totals["blocked"] += 1
                    continue

                totals["returned"] += 1
                self.assertEqual(
                    set(result),
                    {"schema_version", "language_hint", "topic_hints", "requires_local_confirmation"},
                )
                self.assertEqual(result["schema_version"], 1)
                self.assertIn(result["language_hint"], LANGUAGE_HINTS)
                self.assertTrue(set(result["topic_hints"]).issubset(TOPIC_HINTS))
                self.assertIs(result["requires_local_confirmation"], True)
                self.assertNotIn(sentinel, json.dumps(result, ensure_ascii=False))

        self.assertEqual(totals["turns"], 499, "Pilot dataset customer-turn count changed")
        self.assertEqual(totals["returned"] + totals["blocked"], 499)
        # Counters are useful locally but intentionally omit customer text.
        print(
            "Pilot dataset checks: 300 conversations, 499 customer turns; "
            f"{totals['returned']} hints returned, {totals['blocked']} blocked."
        )


if __name__ == "__main__":
    unittest.main()
