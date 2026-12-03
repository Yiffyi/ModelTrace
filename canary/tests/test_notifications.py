import unittest

from canary.cpr import CprAccount
from canary.events import BatchResult, EventType, build_event, format_message
from canary.notifiers import DeliveryError, verify_receipt


def scored(row_id, outcome, prediction, *, in_bank=True, threshold_confirmed=False):
    return BatchResult(id=row_id, score={
        "outcome": outcome,
        "expected_model_in_bank": in_bank,
        "prediction": prediction,
        "probability": 0.75,
        "sample_count": 3,
        "threshold_confirmed": threshold_confirmed,
        "reason": None if in_bank else "expected_model_not_in_bank",
    }, error=None)


class EventTest(unittest.TestCase):
    def test_message_uses_one_check_result(self):
        match = scored(11, "match", "expected")
        mismatch = scored(12, "mismatch", "candidate")
        confirmed = scored(13, "mismatch", "candidate", threshold_confirmed=True)
        unlisted = scored(14, "abstain", "candidate", in_bank=False)
        failure = BatchResult(15, None, "Codex timed out", CprAccount("acct-15", "Backup"))
        for batch, kind, detail in [
            (match, EventType.MATCHED, "3 份样本 · 第一候选 expected (75.0%)"),
            (mismatch, EventType.DRIFT_CONFIRMED, "3 份样本 · 第一候选 candidate (75.0%)"),
            (confirmed, EventType.DRIFT_CONFIRMED, "3 份样本 · 第一候选 candidate (75.0%) · 超过提前结束阈值"),
            (unlisted, EventType.INCONCLUSIVE, "3 份样本 · 第一候选 candidate (75.0%) · 预期型号尚未收录"),
            (failure, EventType.CHECK_FAILED, "Codex timed out"),
        ]:
            with self.subTest(batch=batch):
                event = build_event("expected", batch)
                self.assertEqual(event.kind, kind)
                _, body = format_message(event)
                lines = [f"检查 #{batch.id} · {detail}"]
                if kind == EventType.CHECK_FAILED:
                    lines.insert(0, "CPR 账号 Backup (acct-15)")
                self.assertEqual(body.splitlines()[2:], lines)


class ReceiptTest(unittest.TestCase):
    def test_provider_acknowledgements(self):
        verify_receipt(b'{"code":200,"message":"success"}', success_code=200)
        verify_receipt(b'{"code":0,"msg":"success"}', success_code=0)
        with self.assertRaisesRegex(DeliveryError, "19021"):
            verify_receipt(b'{"code":19021,"msg":"sign match fail"}', success_code=0)
        for body in (b'{"code":0}', b'{}', b'not JSON'):
            with self.subTest(body=body), self.assertRaises(DeliveryError):
                verify_receipt(body, success_code=200)
