import unittest

from canary.events import BatchResult, EventType, build_event, format_message
from canary.notifiers import DeliveryError, verify_receipt


def scored(row_id, outcome, accepted, *, reason=None):
    return BatchResult(id=row_id, score={
        "outcome": outcome,
        "accepted_model": accepted,
        "expected_model_in_bank": reason != "expected_model_not_in_bank",
        "prediction": accepted or "candidate",
        "probability": 0.75,
        "reason": reason,
    }, error=None)


class EventTest(unittest.TestCase):
    def test_round_has_one_final_outcome(self):
        match = scored(11, "match", "expected")
        mismatch = scored(12, "mismatch", "candidate")
        abstention = scored(14, "abstain", None, reason="below_absolute_probability_floor")
        failure = BatchResult(15, None, "Codex timed out")
        for first, repeat, kind in [
            (match, None, EventType.MATCHED),
            (mismatch, match, EventType.MATCHED),
            (mismatch, scored(13, "mismatch", "candidate"), EventType.DRIFT_CONFIRMED),
            (mismatch, scored(13, "mismatch", "other"), EventType.INCONCLUSIVE),
            (abstention, mismatch, EventType.INCONCLUSIVE),
            (mismatch, abstention, EventType.INCONCLUSIVE),
            (scored(16, "abstain", "candidate", reason="expected_model_not_in_bank"), None, EventType.INCONCLUSIVE),
            (failure, None, EventType.CHECK_FAILED),
            (mismatch, failure, EventType.CHECK_FAILED),
        ]:
            with self.subTest(first=first, repeat=repeat):
                event = build_event("expected", first, repeat)
                self.assertEqual(event.kind, kind)
                _, body = format_message(event)
                self.assertIn(f"首测 #{first.id}", body)
                if repeat:
                    self.assertIn(f"复测 #{repeat.id}", body)
                if kind == EventType.CHECK_FAILED:
                    self.assertIn("Codex timed out", body)


class ReceiptTest(unittest.TestCase):
    def test_provider_acknowledgements(self):
        verify_receipt(b'{"code":200,"message":"success"}', success_code=200)
        verify_receipt(b'{"code":0,"msg":"success"}', success_code=0)
        with self.assertRaisesRegex(DeliveryError, "19021"):
            verify_receipt(b'{"code":19021,"msg":"sign match fail"}', success_code=0)
        for body in (b'{"code":0}', b'{}', b'not JSON'):
            with self.subTest(body=body), self.assertRaises(DeliveryError):
                verify_receipt(body, success_code=200)
