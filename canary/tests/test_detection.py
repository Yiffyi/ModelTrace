import json
import re
import unittest
from itertools import islice
from pathlib import Path

from canary.detection import Detector, Sample


class DetectionTest(unittest.TestCase):
    reference = Path(__file__).resolve().parents[2] / "data" / "gpt_reference.jsonl"

    @classmethod
    def setUpClass(cls) -> None:
        cls.detector = Detector()
        with cls.reference.open(encoding="utf-8") as file:
            rows = (json.loads(line) for line in file)
            usable = (row for row in rows if row["source"] == "gpt-6.2-sol" and row["strict_valid"])
            cls.samples: list[Sample] = [
                {"text": row["text"], "expected_count": row["requested_count"]}
                for row in islice(usable, 5)
            ]

    def test_challenge_packet_and_length_cutoff(self) -> None:
        for count in (1, 2, 3, 5, 35):
            with self.subTest(count=count):
                challenges = self.detector.generate_challenges(count)
                self.assertEqual(len(challenges), count)
                self.assertEqual(len({challenge["id"] for challenge in challenges}), count)
                self.assertEqual(len({challenge["expected_count"] for challenge in challenges}), count)
                for challenge in challenges:
                    self.assertIn(str(challenge["expected_count"]), challenge["prompt"])

        self.assertEqual(
            self.detector.validate_sample("1 " * 170, 310),
            {"accepted": False, "parsed_numbers": 170, "minimum_numbers": 171},
        )
        self.assertTrue(self.detector.validate_sample("1 " * 171, 310)["accepted"])

    def test_empty_sample_set_has_no_candidate_or_probabilities(self) -> None:
        result = self.detector.score(" GPT-6.2-SOL ", [])
        self.assertEqual(result["outcome"], "mismatch")
        self.assertEqual(result["reason"], "insufficient_samples")
        self.assertEqual(result["sample_count"], 0)
        self.assertEqual(result["expected_model"], "gpt-6.2-sol")
        self.assertTrue(result["expected_model_in_bank"])
        for key in ("prediction", "accepted_model", "probability", "expected_probability", "unknown_probability"):
            self.assertIsNone(result[key])

    def test_scoring_validates_every_sample(self) -> None:
        short_answer: Sample = {"text": "42", "expected_count": 325}
        with self.assertRaisesRegex(ValueError, "Sample 5"):
            self.detector.score("gpt-6.2-sol", [*self.samples[:4], short_answer])

    def test_joint_score_uses_all_valid_samples(self) -> None:
        previous_probability = 0.0
        for count in range(1, 6):
            with self.subTest(count=count):
                result = self.detector.score("gpt-6.2-sol", self.samples[:count])
                self.assertEqual(result["sample_count"], count)
                self.assertEqual(result["outcome"], "match")
                self.assertNotAlmostEqual(result["probability"], previous_probability)
                previous_probability = result["probability"]

    def test_joint_score_compares_accepted_model_against_expectation(self) -> None:
        # A prefix alone does not admit gpt-6.2-sol, but an exact model match still succeeds.
        prefix = re.compile(r"gpt-6\.2")
        for expected, outcome in [
            (" GPT-6.2-SOL ", "match"),
            ("gpt-6.2-astra", "mismatch"),
            ("unlisted-model", "mismatch"),
        ]:
            with self.subTest(expected=expected):
                result = self.detector.score(expected, self.samples[:3], accepted_model_pattern=prefix)
                self.assertEqual(result["outcome"], outcome)
                self.assertEqual(result["accepted_model"], "gpt-6.2-sol")
                self.assertEqual(result["expected_model_in_bank"], expected != "unlisted-model")
                json.dumps(result, allow_nan=False)

    def test_joint_score_records_outside_library_rejection(self) -> None:
        degenerate: Sample = {"text": "42 " * 325, "expected_count": 325}
        result = self.detector.score("gpt-6.2-sol", [degenerate] * 3)
        self.assertGreater(result["unknown_probability"], result["probability"])
        self.assertEqual(result["outcome"], "mismatch")
        self.assertEqual(result["accepted_model"], result["prediction"])
        self.assertEqual(result["reject_reason"], "outside_library_or_incompatible")

    def test_joint_score_compares_top_candidate_when_v6_rejects(self) -> None:
        with self.reference.open(encoding="utf-8") as file:
            rows = (json.loads(line) for line in file)
            row = next(row for row in rows if row["row_id"] == "gpt-6-astra__query-01")
        samples: list[Sample] = [{"text": row["text"], "expected_count": row["requested_count"]}]

        for expected, outcome, reason in [
            ("gpt-6-astra", "match", None),
            ("gpt-6.2-sol", "mismatch", None),
            ("unlisted-model", "mismatch", "expected_model_not_in_bank"),
        ]:
            with self.subTest(expected=expected):
                result = self.detector.score(expected, samples)
                self.assertEqual(result["outcome"], outcome)
                self.assertEqual(result["accepted_model"], "gpt-6-astra")
                self.assertEqual(result["prediction"], result["accepted_model"])
                self.assertEqual(result["reason"], reason)
                self.assertEqual(result["reject_reason"], "insufficient_margin_over_rival")
