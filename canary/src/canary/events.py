from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from itertools import batched
from typing import TYPE_CHECKING, ClassVar, Literal
from zoneinfo import ZoneInfo

from .detection import DetectionResult

if TYPE_CHECKING:
    from .cpr import CprAccount


_UTC_ZONE = ZoneInfo("UTC")


class EventType(StrEnum):
    DRIFT_CONFIRMED = "drift_confirmed"
    CHECK_FAILED = "check_failed"
    MATCHED = "matched"
    RESPONSIVE = "responsive"
    RECOVERED = "recovered"
    ROUND_SUMMARY = "round_summary"


class RoundFailure(StrEnum):
    PREPARE = "准备 CPR 巡检"
    CLEANUP = "清理 probe 组"


@dataclass(frozen=True)
class CheckAction:
    action: Literal["move_to_drift", "move_to_recovery", "move_to_target"]
    reason: str
    rule_id: str | None = None
    attempt_id: str | None = None
    status: Literal["pending", "skipped", "succeeded", "failed"] = "pending"
    detail: str = ""


@dataclass(frozen=True)
class BatchResult:
    id: int
    score: DetectionResult | None
    error: str | None
    account: CprAccount | None = None
    action: CheckAction | None = None
    quick: bool = False

    @property
    def outcome(self) -> str:
        if self.action and self.action.rule_id == "effort_unsupported":
            return "mismatch"
        if self.score is not None:
            return self.score["outcome"]
        if self.quick and self.error is None:
            return "responsive"
        return "error"


@dataclass(frozen=True)
class CheckEvent:
    kind: EventType
    expected_model: str
    batch: BatchResult
    time: datetime = field(default_factory=lambda: datetime.now(UTC))
    timezone: ZoneInfo = _UTC_ZONE
    target_group_name: str | None = None


@dataclass
class RoundSummary:
    kind: ClassVar[EventType] = EventType.ROUND_SUMMARY
    expected_model: str
    planned: int | None = None
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    counts: Counter[EventType] = field(default_factory=Counter)
    skipped: int = 0
    errors: list[str] = field(default_factory=list)
    finished_at: datetime | None = None
    timezone: ZoneInfo = _UTC_ZONE
    target_group_name: str | None = None
    account_statuses: Counter[str] | None = None
    failure: RoundFailure | None = None

    @property
    def exit_code(self) -> int:
        if self.errors or self.counts[EventType.CHECK_FAILED]:
            return 2
        return int(bool(self.counts[EventType.DRIFT_CONFIRMED]))


type NotificationEvent = CheckEvent | RoundSummary


def build_event(expected_model: str, batch: BatchResult, *, timezone: ZoneInfo = _UTC_ZONE) -> CheckEvent:
    kind = _EVENT_OUTCOMES[batch.outcome]
    return CheckEvent(kind, expected_model, batch, timezone=timezone)


_TITLES = {
    EventType.MATCHED: "🟢 Canary 指纹匹配",
    EventType.RESPONSIVE: "🟢 Canary 响应正常",
    EventType.RECOVERED: "🟢 Canary 账号恢复",
    EventType.DRIFT_CONFIRMED: "🔴 Canary 指纹漂移",
    EventType.CHECK_FAILED: "🔴 Canary 巡检失败",
}
_EVENT_OUTCOMES = {
    "match": EventType.MATCHED,
    "mismatch": EventType.DRIFT_CONFIRMED,
    "error": EventType.CHECK_FAILED,
    "responsive": EventType.RESPONSIVE,
}
_OUTCOME_LABELS = {
    EventType.MATCHED: "匹配",
    EventType.RESPONSIVE: "响应正常",
    EventType.DRIFT_CONFIRMED: "漂移",
    EventType.CHECK_FAILED: "故障",
}
_ROUND_FAILURE_LABELS = {
    RoundFailure.PREPARE: "准备失败",
    RoundFailure.CLEANUP: "清理失败",
}
_ACCOUNT_STATUS_LABELS = {
    "normal": "正常",
    "rate_limited": "限流",
    "quota_exhausted": "额度耗尽",
    "quota_paused": "额度暂停",
    "disabled": "已停用",
    "error": "错误",
}
# Feishu card Markdown and CommonMark both accept numeric entities.
_MARKDOWN_ENTITIES = str.maketrans({char: f"&#{ord(char)};" for char in r"\`*_{}[]<>&~|:#$!"})


def _markdown_text(value: str) -> str:
    return " ".join(value.splitlines()).translate(_MARKDOWN_ENTITIES)


def _error_detail(error: str) -> str:
    # A CPR error can include an entire HTTP response body.
    detail = error[:239] + "…" if len(error) > 240 else error
    return _markdown_text(detail)


def _format_time(time: datetime, timezone: ZoneInfo) -> str:
    return time.astimezone(timezone).isoformat(sep=" ", timespec="seconds")


def _format_round_summary(event: RoundSummary) -> tuple[str, str]:
    checked = sum(event.counts[kind] for kind in _OUTCOME_LABELS)
    matched = event.counts[EventType.MATCHED]
    responsive = event.counts[EventType.RESPONSIVE]
    label = f"通过 {matched + responsive}/{checked}" if responsive else f"匹配 {matched}/{checked}"
    if event.failure is not None:
        color, label = "🔴", _ROUND_FAILURE_LABELS[event.failure]
    elif event.errors or event.counts[EventType.CHECK_FAILED] or event.counts[EventType.DRIFT_CONFIRMED]:
        color = "🔴"
    elif not checked and (event.planned == 0 or event.skipped):
        color, label = "🟡", "无可测账号"
    elif event.skipped:
        color = "🟡"
    else:
        color = "🟢"
    title = f"{color} Canary 巡检总结 · {label}"

    planned = "未知" if event.planned is None else event.planned
    lines = [f"- **预期模型** {_markdown_text(event.expected_model)}"]
    if event.target_group_name is not None:
        lines.append(f"- **待测分组** {_markdown_text(event.target_group_name)}")
    lines.append(f"- **开始** {_format_time(event.started_at, event.timezone)}")
    if event.finished_at is not None:
        lines.append(f"- **结束** {_format_time(event.finished_at, event.timezone)}")

    if event.target_group_name is not None or event.account_statuses is not None:
        lines.extend(("", "**CPR 账号状态**", ""))
        statuses = event.account_statuses
        if statuses is None:
            lines.append("未取得")
        else:
            lines.append(f"- 分组账号总数 {statuses.total()}")
            status_counts = [f"{label} {statuses[status]}" for status, label in _ACCOUNT_STATUS_LABELS.items()]
            status_counts.extend(
                f"{_markdown_text(status)} {count}"
                for status, count in sorted(statuses.items()) if status not in _ACCOUNT_STATUS_LABELS
            )
            lines.extend("- " + " · ".join(pair) for pair in batched(status_counts, 2))

    counts = " · ".join(
        f"{label} {event.counts[kind]}/{checked}"
        for kind, label in _OUTCOME_LABELS.items()
        if kind != EventType.RESPONSIVE or responsive
    )
    lines.extend((
        "", "**本轮结果**", "",
        f"- 待测账号 {planned} · 已检查 {checked} · 跳过 {event.skipped}",
        f"- {counts}",
    ))

    if event.errors:
        lines.extend(("", "**轮级故障**", ""))
        lines.extend(f"- {_error_detail(error)}" for error in event.errors)
    return title, "\n".join(lines)


def format_message(event: NotificationEvent) -> tuple[str, str]:
    if isinstance(event, RoundSummary):
        return _format_round_summary(event)

    batch = event.batch
    lines = [f"- **预期模型** {_markdown_text(event.expected_model)}"]
    if batch.account is not None:
        lines.append(f"- **CPR 账号** {_markdown_text(batch.account.display_email)}")
    if event.kind == EventType.RECOVERED and event.target_group_name is not None:
        lines.append(f"- **已移回待测分组** {_markdown_text(event.target_group_name)}")
    lines.append(f"- **检查** #{batch.id} · {_format_time(event.time, event.timezone)}")
    if batch.action and batch.action.rule_id:
        lines.append(f"- **命中规则** {_markdown_text(batch.action.rule_id)}")
        if batch.action.detail:
            lines.append(f"- **处置** {_error_detail(batch.action.detail)}")

    score = batch.score
    title = _TITLES[event.kind]
    if event.kind == EventType.RESPONSIVE:
        lines.append("- **快速检查** 已收到可见回复")
    elif event.kind == EventType.DRIFT_CONFIRMED and batch.action and batch.action.rule_id == "effort_unsupported":
        title = "🔴 Canary 账号漂移"
        lines.append(f"- **漂移原因** {_error_detail(batch.error or batch.action.reason)}")
    elif batch.error or score is None:
        lines.append(f"- **故障详情** {_error_detail(batch.error or '采样失败')}")
    if score is not None:
        samples = str(score["sample_count"])
        if (maximum := score.get("max_samples")) is not None:
            samples += f"/{maximum}"
        if score.get("threshold_confirmed"):
            samples += " · 超过提前结束阈值"
        lines.append(f"- **样本** {samples}")
        prediction, probability = score["prediction"], score["probability"]
        if prediction is not None and probability is not None:
            lines.append(f"- **第一候选** {_markdown_text(prediction)}（{probability:.1%}）")
        if score["reason"] == "accepted_model_pattern":
            lines.append("- **匹配依据** 第一候选符合宽容模式正则")
        if event.kind == EventType.DRIFT_CONFIRMED and score["outcome"] == "mismatch":
            if score["reason"] == "insufficient_samples":
                reason = "样本不足"
            elif not score["expected_model_in_bank"]:
                reason = "预期型号尚未入库"
            else:
                reason = "第一候选与预期模型不同"
            lines.append(f"- **漂移原因** {reason}")
    return title, "\n".join(lines)
