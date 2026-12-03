from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, ClassVar
from zoneinfo import ZoneInfo

from .detection import DetectionResult

if TYPE_CHECKING:
    from .cpr import CprAccount


_UTC_ZONE = ZoneInfo("UTC")


class EventType(StrEnum):
    DRIFT_CONFIRMED = "drift_confirmed"
    CHECK_FAILED = "check_failed"
    INCONCLUSIVE = "inconclusive"
    MATCHED = "matched"
    ROUND_SUMMARY = "round_summary"


@dataclass(frozen=True)
class BatchResult:
    id: int
    score: DetectionResult | None
    error: str | None
    account: CprAccount | None = None


@dataclass(frozen=True)
class CheckEvent:
    kind: EventType
    expected_model: str
    batch: BatchResult
    time: datetime = field(default_factory=lambda: datetime.now(UTC))
    timezone: ZoneInfo = _UTC_ZONE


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


type NotificationEvent = CheckEvent | RoundSummary


def build_event(expected_model: str, batch: BatchResult, *, timezone: ZoneInfo = _UTC_ZONE) -> CheckEvent:
    if batch.score is None:
        kind = EventType.CHECK_FAILED
    elif batch.score["outcome"] == "match":
        kind = EventType.MATCHED
    elif batch.score["outcome"] == "mismatch":
        kind = EventType.DRIFT_CONFIRMED
    else:
        kind = EventType.INCONCLUSIVE
    return CheckEvent(kind, expected_model, batch, timezone=timezone)


_TITLES = {
    EventType.DRIFT_CONFIRMED: "Canary 指纹偏移",
    EventType.CHECK_FAILED: "Canary 巡检失败",
    EventType.INCONCLUSIVE: "Canary 指纹归因待确认",
    EventType.MATCHED: "Canary 指纹匹配",
    EventType.ROUND_SUMMARY: "Canary 巡检总结",
}
_OUTCOME_LABELS = {
    EventType.MATCHED: "匹配",
    EventType.DRIFT_CONFIRMED: "指纹偏移",
    EventType.INCONCLUSIVE: "待确认",
    EventType.CHECK_FAILED: "检查失败",
}


def _format_time(time: datetime, timezone: ZoneInfo) -> str:
    return time.astimezone(timezone).isoformat(sep=" ", timespec="seconds")


def _format_round_summary(event: RoundSummary) -> str:
    planned = "未知" if event.planned is None else event.planned
    completed = sum(event.counts[kind] for kind in _OUTCOME_LABELS)
    counts = " · ".join(f"{label} {event.counts[kind]}" for kind, label in _OUTCOME_LABELS.items())
    lines = [f"预期模型 {event.expected_model}"]
    if event.target_group_name is not None:
        lines.append(f"待测分组 {event.target_group_name}")
    lines.append(f"开始 {_format_time(event.started_at, event.timezone)}")
    if event.finished_at is not None:
        lines.append(f"结束 {_format_time(event.finished_at, event.timezone)}")
    lines.extend((f"待测账号 {planned} · 已检查 {completed} · 跳过 {event.skipped}", counts))

    for error in event.errors:
        # A CPR error can include an entire HTTP response body.
        detail = error[:239] + "…" if len(error) > 240 else error
        lines.append(f"轮级故障 · {detail}")
    return "\n".join(lines)


def format_message(event: NotificationEvent) -> tuple[str, str]:
    if isinstance(event, RoundSummary):
        return _TITLES[event.kind], _format_round_summary(event)

    lines = [f"预期模型 {event.expected_model}", _format_time(event.time, event.timezone)]
    batch = event.batch
    if batch.account is not None:
        lines.append(f"CPR 账号 {batch.account.display_email}")
    score = batch.score
    if score is None:
        detail = batch.error or "采样失败"
    else:
        detail = f"{score['sample_count']} 份样本 · 第一候选 {score['prediction']} ({score['probability']:.1%})"
        if not score["expected_model_in_bank"]:
            detail += " · 预期型号尚未收录"
        elif score["reason"]:
            detail += f" · {score['reason']}"
        if score.get("threshold_confirmed"):
            detail += " · 超过提前结束阈值"
    lines.append(f"检查 #{batch.id} · {detail}")
    return _TITLES[event.kind], "\n".join(lines)
