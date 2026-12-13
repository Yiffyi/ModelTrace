import json
import tempfile
import unittest
from pathlib import Path

from canary.collection import append_fingerprint_sample
from canary.detection import Detector
from canary.probe import ProbeOutput


class CollectionTest(unittest.TestCase):
    def test_keeps_replies_and_marks_complete_usable_reference_rows(self):
        detector = Detector()
        challenge, = detector.generate_challenges(1)
        text = "17 82 199 314\n" * 80
        outputs = (
            ProbeOutput(text),
            ProbeOutput(text, timed_out=True),
            ProbeOutput(text, truncated=True),
            ProbeOutput("回复过短\u2028但原样保留"),
            ProbeOutput(""),
        )
        scratch = Path(__file__).resolve().parents[2] / "tmp"
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as directory:
            database = Path(directory) / "canary.sqlite3"
            path = Path(directory) / "effort-samples" / "gpt-6.3-astra.jsonl"
            for output in outputs:
                saved = append_fingerprint_sample(
                    database, model="gpt-6.3-astra", effort="persistent", backend="app-server",
                    challenge=challenge, output=output,
                    validation=detector.validate_sample(output.text, challenge["expected_count"]),
                    account_email="probe@example.com",
                )
                self.assertEqual(saved, path if output.text else None)

            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["text"] for row in rows], [output.text for output in outputs[:-1]])
        self.assertEqual([row["strict_valid"] for row in rows], [True, False, False, False])
        self.assertEqual(rows[0]["source"], "gpt-6.3-astra")
        self.assertEqual(rows[0]["condition_id"], "canary-app-server")
        self.assertEqual(rows[0]["reasoning_effort"], "disabled")
        self.assertEqual(rows[0]["account_email"], "probe@example.com")
        self.assertEqual(rows[0]["challenge_id"], challenge["id"])
        self.assertEqual(rows[0]["prompt"], challenge["prompt"])

    def test_models_with_path_separators_use_a_single_archive_filename(self):
        detector = Detector()
        challenge, = detector.generate_challenges(1)
        scratch = Path(__file__).resolve().parents[2] / "tmp"
        with tempfile.TemporaryDirectory(dir=scratch) as directory:
            database = Path(directory) / "canary.sqlite3"
            output = ProbeOutput("17 82 199")
            path = append_fingerprint_sample(
                database, model="../models/local", effort="low", backend="exec", challenge=challenge,
                output=output, validation=detector.validate_sample(output.text, challenge["expected_count"]),
            )
            self.assertEqual(path.parent, database.parent / "effort-samples")
            self.assertEqual(json.loads(path.read_text())["source"], "../models/local")
            path.unlink()
            path.symlink_to(database)
            with self.assertRaises(OSError):
                append_fingerprint_sample(
                    database, model="../models/local", effort="low", backend="exec", challenge=challenge,
                    output=output, validation=detector.validate_sample(output.text, challenge["expected_count"]),
                )
            self.assertFalse(database.exists())
