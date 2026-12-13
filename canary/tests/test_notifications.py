import unittest
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from canary.cpr import CprAccount
from canary.events import BatchResult, CheckAction, EventType, RoundFailure, RoundSummary, build_event, format_message
from canary.notifiers import DeliveryError, verify_receipt


def scored(row_id, outcome, prediction, *, in_bank=True, threshold_confirmed=False, sample_count=3, reason=None):
    return BatchResult(id=row_id, score={
        "outcome": outcome,
        "expected_model_in_bank": in_bank,
        "prediction": prediction,
        "probability": 0.75 if prediction is not None else None,
        "sample_count": sample_count,
        "max_samples": 3,
        "threshold_confirmed": threshold_confirmed,
        "reason": reason,
    }, error=None)


class EventTest(unittest.TestCase):
    def test_message_uses_one_check_result(self):
        time = datetime(2026, 12, 3, 20, 17, 3, tzinfo=UTC)
        timezone = ZoneInfo("Asia/Singapore")
        match = scored(11, "match", "expected")
        mismatch = scored(12, "mismatch", "candidate_v2")
        confirmed = scored(13, "mismatch", "candidate", threshold_confirmed=True, sample_count=2)
        unlisted = replace(
            scored(14, "mismatch", "candidate", in_bank=False, reason="expected_model_not_in_bank"),
            account=CprAccount("acct-14", None, status="normal"),
        )
        failure = BatchResult(
            15, None, "Codex timed out\n<at id=all></at>",
            CprAccount("acct-15", "backup_user@example.com", status="normal"),
        )
        partial = scored(16, "mismatch", "expected", sample_count=1, reason="insufficient_samples")
        no_samples = scored(17, "mismatch", None, in_bank=False, sample_count=0, reason="insufficient_samples")
        drift = EventType.DRIFT_CONFIRMED
        drift_title = "🔴 Canary 指纹漂移"
        for batch, kind, title, email, details in [
            (match, EventType.MATCHED, "🟢 Canary 指纹匹配", None, [
                "- **样本** 3/3", "- **第一候选** expected（75.0%）",
            ]),
            (mismatch, drift, drift_title, None, [
                "- **样本** 3/3", "- **第一候选** candidate&#95;v2（75.0%）", "- **漂移原因** 第一候选与预期模型不同",
            ]),
            (confirmed, drift, drift_title, None, [
                "- **样本** 2/3 · 超过提前结束阈值", "- **第一候选** candidate（75.0%）", "- **漂移原因** 第一候选与预期模型不同",
            ]),
            (unlisted, drift, drift_title, "邮箱未提供", [
                "- **样本** 3/3", "- **第一候选** candidate（75.0%）", "- **漂移原因** 预期型号尚未入库",
            ]),
            (failure, EventType.CHECK_FAILED, "🔴 Canary 巡检失败", "backup&#95;user@example.com", [
                "- **故障详情** Codex timed out &#60;at id=all&#62;&#60;/at&#62;",
            ]),
            (partial, drift, drift_title, None, [
                "- **样本** 1/3", "- **第一候选** expected（75.0%）", "- **漂移原因** 样本不足",
            ]),
            (no_samples, drift, drift_title, None, ["- **样本** 0/3", "- **漂移原因** 样本不足"]),
        ]:
            with self.subTest(batch=batch):
                event = replace(build_event("expected", batch, timezone=timezone), time=time)
                self.assertEqual(event.kind, kind)
                actual_title, body = format_message(event)
                self.assertEqual(actual_title, title)
                lines = ["- **预期模型** expected"]
                if email:
                    lines.append(f"- **CPR 账号** {email}")
                lines.append(f"- **检查** #{batch.id} · 2026-12-04 04:17:03+08:00")
                lines.extend(details)
                self.assertEqual(body.splitlines(), lines)

    def test_recovery_notification_names_the_account_and_destination_group(self):
        batch = replace(
            scored(18, "match", "candidate", reason="accepted_model_pattern"),
            account=CprAccount("acct-18", "recovered@example.com", status="normal"),
        )
        event = replace(build_event("expected", batch), kind=EventType.RECOVERED, target_group_name="运营 [组]")
        title, body = format_message(event)
        self.assertEqual(title, "🟢 Canary 账号恢复")
        self.assertIn("- **CPR 账号** recovered@example.com", body)
        self.assertIn("- **已移回待测分组** 运营 &#91;组&#93;", body)
        self.assertIn("- **第一候选** candidate（75.0%）", body)
        self.assertIn("- **匹配依据** 第一候选符合宽容模式正则", body)
        self.assertIn("- **检查** #18 · ", body)

    def test_quick_check_and_error_rule_results(self):
        unsupported = CheckAction("move_to_drift", "上游拒绝推理档位", "effort_unsupported")
        overload = CheckAction("move_to_drift", "上游过载", "upstream_overloaded")
        for quick, error, action, kind, title, detail in [
            (True, None, None, EventType.RESPONSIVE, "🟢 Canary 响应正常", "**快速检查** 已收到可见回复"),
            (True, "响应超时", None, EventType.CHECK_FAILED, "🔴 Canary 巡检失败", "**故障详情** 响应超时"),
            (True, "档位被拒绝", unsupported, EventType.DRIFT_CONFIRMED, "🔴 Canary 账号漂移", "**漂移原因** 档位被拒绝"),
            (False, "档位被拒绝", unsupported, EventType.DRIFT_CONFIRMED, "🔴 Canary 账号漂移", "**漂移原因** 档位被拒绝"),
            (False, "上游过载", overload, EventType.CHECK_FAILED, "🔴 Canary 巡检失败", "**故障详情** 上游过载"),
        ]:
            with self.subTest(quick=quick, kind=kind, action=action):
                batch = BatchResult(19, None, error, action=action, quick=quick)
                event = build_event("expected", batch)
                self.assertEqual(event.kind, kind)
                actual_title, body = format_message(event)
                self.assertEqual(actual_title, title)
                self.assertIn(f"- {detail}", body)
                self.assertNotIn("**样本**", body)

    def test_round_summary_counts_and_errors(self):
        started_at = datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
        summary = RoundSummary(
            "expected", planned=9, started_at=started_at, finished_at=started_at + timedelta(hours=1),
            counts=Counter({EventType.MATCHED: 2, EventType.RESPONSIVE: 1, EventType.DRIFT_CONFIRMED: 3,
                            EventType.CHECK_FAILED: 2}),
            skipped=1,
            errors=["清理 probe 组 · HTTP 503 " + "详情" * 150],
            failure=RoundFailure.CLEANUP,
            timezone=ZoneInfo("America/New_York"),
            target_group_name="运营 [组]",
            account_statuses=Counter(normal=9, rate_limited=1, quota_exhausted=2, disabled=1, future_status=2),
        )
        title, body = format_message(summary)
        self.assertEqual(summary.kind, EventType.ROUND_SUMMARY)
        self.assertEqual(title, "🔴 Canary 巡检总结 · 清理失败")
        self.assertIn("- **待测分组** 运营 &#91;组&#93;", body)
        self.assertIn("- **开始** 2026-11-01 01:30:00-04:00\n- **结束** 2026-11-01 01:30:00-05:00", body)
        self.assertIn(
            "**CPR 账号状态**\n\n- 分组账号总数 15\n- 正常 9 · 限流 1\n- 额度耗尽 2 · 额度暂停 0\n"
            "- 已停用 1 · 错误 0\n- future&#95;status 2\n\n**本轮结果**",
            body,
        )
        self.assertIn("- 待测账号 9 · 已检查 8 · 跳过 1\n- 匹配 2/8 · 响应正常 1/8 · 漂移 3/8 · 故障 2/8", body)
        self.assertIn("**轮级故障**\n\n- 清理 probe 组 · HTTP 503", body)
        self.assertTrue(body.endswith("…"))

    def test_round_summary_distinguishes_empty_and_unknown_counts(self):
        empty = RoundSummary("expected", planned=0, target_group_name="运营", account_statuses=Counter())
        title, body = format_message(empty)
        self.assertEqual(title, "🟡 Canary 巡检总结 · 无可测账号")
        self.assertIn("- 待测账号 0 · 已检查 0 · 跳过 0", body)
        self.assertIn("- 分组账号总数 0\n- 正常 0 · 限流 0\n- 额度耗尽 0 · 额度暂停 0\n- 已停用 0 · 错误 0", body)

        unavailable = RoundSummary("expected", target_group_name="运营", failure=RoundFailure.PREPARE)
        title, body = format_message(unavailable)
        self.assertEqual(title, "🔴 Canary 巡检总结 · 准备失败")
        self.assertIn("- 待测账号 未知 · 已检查 0 · 跳过 0", body)
        self.assertIn("**CPR 账号状态**\n\n未取得", body)

    def test_round_summary_title_counts_only_checked_accounts(self):
        for matches, responsive, drifts, failures, skipped, expected_title in [
            (12, 0, 0, 0, 0, "🟢 Canary 巡检总结 · 匹配 12/12"),
            (10, 0, 2, 0, 0, "🔴 Canary 巡检总结 · 匹配 10/12"),
            (10, 0, 0, 2, 1, "🔴 Canary 巡检总结 · 匹配 10/12"),
            (10, 0, 0, 0, 2, "🟡 Canary 巡检总结 · 匹配 10/10"),
            (1, 9, 1, 1, 0, "🔴 Canary 巡检总结 · 通过 10/12"),
            (0, 12, 0, 0, 0, "🟢 Canary 巡检总结 · 通过 12/12"),
            (0, 0, 0, 0, 12, "🟡 Canary 巡检总结 · 无可测账号"),
        ]:
            with self.subTest(matches=matches, responsive=responsive, drifts=drifts, failures=failures, skipped=skipped):
                summary = RoundSummary(
                    "expected", planned=matches + responsive + drifts + failures + skipped, skipped=skipped,
                    counts=Counter({EventType.MATCHED: matches, EventType.RESPONSIVE: responsive,
                                    EventType.DRIFT_CONFIRMED: drifts,
                                    EventType.CHECK_FAILED: failures}),
                )
                title, _ = format_message(summary)
                self.assertEqual(title, expected_title)


class ReceiptTest(unittest.TestCase):
    def test_provider_acknowledgements(self):
        verify_receipt(b'{"code":200,"message":"success"}', success_code=200)
        verify_receipt(b'{"code":0,"msg":"success"}', success_code=0)
        with self.assertRaisesRegex(DeliveryError, "19021 · sign match fail"):
            verify_receipt(b'{"code":19021,"msg":"sign match fail"}', success_code=0)
        for body in (b'{"code":0}', b'{}', b'not JSON'):
            with self.subTest(body=body), self.assertRaises(DeliveryError):
                verify_receipt(body, success_code=200)
