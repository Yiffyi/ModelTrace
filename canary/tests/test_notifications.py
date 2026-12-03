import unittest
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from canary.cpr import CprAccount
from canary.events import BatchResult, EventType, RoundSummary, build_event, format_message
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
        time = datetime(2026, 12, 3, 20, 17, 3, tzinfo=UTC)
        timezone = ZoneInfo("Asia/Singapore")
        match = scored(11, "match", "expected")
        mismatch = scored(12, "mismatch", "candidate")
        confirmed = scored(13, "mismatch", "candidate", threshold_confirmed=True)
        unlisted = replace(
            scored(14, "abstain", "candidate", in_bank=False),
            account=CprAccount("acct-14", None),
        )
        failure = BatchResult(15, None, "Codex timed out", CprAccount("acct-15", "backup@example.com"))
        for batch, kind, detail, email in [
            (match, EventType.MATCHED, "3 份样本 · 第一候选 expected (75.0%)", None),
            (mismatch, EventType.DRIFT_CONFIRMED, "3 份样本 · 第一候选 candidate (75.0%)", None),
            (confirmed, EventType.DRIFT_CONFIRMED, "3 份样本 · 第一候选 candidate (75.0%) · 超过提前结束阈值", None),
            (unlisted, EventType.INCONCLUSIVE, "3 份样本 · 第一候选 candidate (75.0%) · 预期型号尚未收录", "邮箱未提供"),
            (failure, EventType.CHECK_FAILED, "Codex timed out", "backup@example.com"),
        ]:
            with self.subTest(batch=batch):
                event = replace(build_event("expected", batch, timezone=timezone), time=time)
                self.assertEqual(event.kind, kind)
                _, body = format_message(event)
                lines = ["预期模型 expected", "2026-12-04 04:17:03+08:00"]
                if email:
                    lines.append(f"CPR 账号 {email}")
                lines.append(f"检查 #{batch.id} · {detail}")
                self.assertEqual(body.splitlines(), lines)

    def test_round_summary_counts_and_errors(self):
        started_at = datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
        summary = RoundSummary(
            "expected", planned=9, started_at=started_at, finished_at=started_at + timedelta(hours=1),
            counts=Counter({EventType.MATCHED: 2, EventType.DRIFT_CONFIRMED: 1,
                            EventType.INCONCLUSIVE: 3, EventType.CHECK_FAILED: 2}),
            skipped=1, errors=["CPR 准备失败 HTTP 503", "CPR 清理失败 " + "详情" * 150],
            timezone=ZoneInfo("America/New_York"), target_group_name="运营",
        )
        title, body = format_message(summary)
        self.assertEqual(summary.kind, EventType.ROUND_SUMMARY)
        self.assertEqual(title, "Canary 巡检总结")
        self.assertEqual(body.splitlines()[:7], [
            "预期模型 expected", "待测分组 运营", "开始 2026-11-01 01:30:00-04:00", "结束 2026-11-01 01:30:00-05:00",
            "待测账号 9 · 已检查 8 · 跳过 1", "匹配 2 · 指纹偏移 1 · 待确认 3 · 检查失败 2",
            "轮级故障 · CPR 准备失败 HTTP 503",
        ])
        self.assertTrue(body.splitlines()[7].startswith("轮级故障 · CPR 清理失败"))
        self.assertTrue(body.endswith("…"))

    def test_round_summary_distinguishes_empty_and_unknown_counts(self):
        started_at = datetime(2026, 12, 3, 1, 2, 3, tzinfo=UTC)
        for planned, label in [(0, "0"), (None, "未知")]:
            with self.subTest(planned=planned):
                _, body = format_message(RoundSummary("expected", planned=planned, started_at=started_at))
                self.assertEqual(body.splitlines(), [
                    "预期模型 expected", "开始 2026-12-03 01:02:03+00:00",
                    f"待测账号 {label} · 已检查 0 · 跳过 0", "匹配 0 · 指纹偏移 0 · 待确认 0 · 检查失败 0",
                ])


class ReceiptTest(unittest.TestCase):
    def test_provider_acknowledgements(self):
        verify_receipt(b'{"code":200,"message":"success"}', success_code=200)
        verify_receipt(b'{"code":0,"msg":"success"}', success_code=0)
        with self.assertRaisesRegex(DeliveryError, "19021 · sign match fail"):
            verify_receipt(b'{"code":19021,"msg":"sign match fail"}', success_code=0)
        for body in (b'{"code":0}', b'{}', b'not JSON'):
            with self.subTest(body=body), self.assertRaises(DeliveryError):
                verify_receipt(body, success_code=200)
