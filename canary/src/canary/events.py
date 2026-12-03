from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from .detection import DetectionResult

if TYPE_CHECKING:
    from .cpr import CprAccount


class EventType(StrEnum):
    DRIFT_CONFIRMED = "drift_confirmed"
    CHECK_FAILED = "check_failed"
    INCONCLUSIVE = "inconclusive"
    MATCHED = "matched"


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


def build_event(expected_model: str, batch: BatchResult) -> CheckEvent:
    if batch.score is None:
        kind = EventType.CHECK_FAILED
    elif batch.score["outcome"] == "match":
        kind = EventType.MATCHED
    elif batch.score["outcome"] == "mismatch":
        kind = EventType.DRIFT_CONFIRMED
    else:
        kind = EventType.INCONCLUSIVE
    return CheckEvent(kind, expected_model, batch)


_TITLES = {
    EventType.DRIFT_CONFIRMED: "Canary 指纹偏移",
    EventType.CHECK_FAILED: "Canary 巡检失败",
    EventType.INCONCLUSIVE: "Canary 指纹归因待确认",
    EventType.MATCHED: "Canary 指纹匹配",
}


def format_message(event: CheckEvent) -> tuple[str, str]:
    lines = [f"预期模型 {event.expected_model}", event.time.strftime("%Y-%m-%d %H:%M:%S UTC")]
    batch = event.batch
    if batch.account is not None:
        lines.append(f"CPR 账号 {batch.account.name} ({batch.account.id})")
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
