import json
import unittest
from itertools import islice
from pathlib import Path

from canary.detection import Detector, Sample


class DetectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.detector = Detector()
        reference = Path(__file__).resolve().parents[2] / "data" / "gpt_reference.jsonl"
        with reference.open(encoding="utf-8") as file:
            rows = (json.loads(line) for line in file)
            usable = (row for row in rows if row["source"] == "gpt-6.2-sol" and row["strict_valid"])
            cls.samples: list[Sample] = [
                {"text": row["text"], "expected_count": row["requested_count"]}
                for row in islice(usable, 3)
            ]

    def test_challenge_packet_and_length_cutoff(self) -> None:
        challenges = self.detector.generate_challenges()
        self.assertEqual(len(challenges), 3)
        self.assertEqual(len({challenge["id"] for challenge in challenges}), 3)
        self.assertEqual(len({challenge["expected_count"] for challenge in challenges}), 3)
        for challenge in challenges:
            self.assertIn(str(challenge["expected_count"]), challenge["prompt"])

        self.assertEqual(
            self.detector.validate_sample("1 " * 170, 310),
            {"accepted": False, "parsed_numbers": 170, "minimum_numbers": 171},
        )
        self.assertTrue(self.detector.validate_sample("1 " * 171, 310)["accepted"])

    def test_scoring_requires_three_valid_samples(self) -> None:
        with self.assertRaisesRegex(ValueError, "requires 3 samples"):
            self.detector.score("gpt-6.2-sol", self.samples[:2])

        short_answer: Sample = {"text": "42", "expected_count": 325}
        with self.assertRaisesRegex(ValueError, "Sample 3"):
            self.detector.score("gpt-6.2-sol", [*self.samples[:2], short_answer])

    def test_joint_score_compares_accepted_model_against_expectation(self) -> None:
        for expected, outcome in [
            (" GPT-6.2-SOL ", "match"),
            ("gpt-6.2-astra", "mismatch"),
            ("unlisted-model", "abstain"),
        ]:
            with self.subTest(expected=expected):
                result = self.detector.score(expected, self.samples)
                self.assertEqual(result["outcome"], outcome)
                self.assertEqual(result["accepted_model"], "gpt-6.2-sol")
                self.assertEqual(result["expected_model_in_bank"], expected != "unlisted-model")
                json.dumps(result, allow_nan=False)

    def test_joint_score_preserves_v6_rejection(self) -> None:
        degenerate: Sample = {"text": "42 " * 325, "expected_count": 325}
        result = self.detector.score("gpt-6.2-sol", [degenerate] * 3)
        self.assertEqual(result["outcome"], "abstain")
        self.assertIsNone(result["accepted_model"])
        self.assertEqual(result["reject_reason"], "outside_library_or_incompatible")
