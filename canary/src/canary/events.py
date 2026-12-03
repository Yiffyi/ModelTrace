from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

from .detection import DetectionResult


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


@dataclass(frozen=True)
class CheckEvent:
    kind: EventType
    expected_model: str
    first: BatchResult
    repeat: BatchResult | None
    time: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def first_id(self) -> int:
        return self.first.id

    @property
    def repeat_id(self) -> int | None:
        return self.repeat.id if self.repeat else None


def build_event(expected_model: str, first: BatchResult, repeat: BatchResult | None = None) -> CheckEvent:
    last = repeat or first
    if first.score is None or last.score is None:
        kind = EventType.CHECK_FAILED
    elif last.score["outcome"] == "match":
        kind = EventType.MATCHED
    elif (
        repeat is not None
        and first.score["outcome"] == last.score["outcome"] == "mismatch"
        and first.score["accepted_model"] is not None
        and first.score["accepted_model"] == last.score["accepted_model"]
    ):
        kind = EventType.DRIFT_CONFIRMED
    else:
        kind = EventType.INCONCLUSIVE
    return CheckEvent(kind, expected_model, first, repeat)


_TITLES = {
    EventType.DRIFT_CONFIRMED: "Canary 指纹偏移",
    EventType.CHECK_FAILED: "Canary 采样失败",
    EventType.INCONCLUSIVE: "Canary 指纹归因待确认",
    EventType.MATCHED: "Canary 指纹匹配",
}


def format_message(event: CheckEvent) -> tuple[str, str]:
    lines = [f"预期模型 {event.expected_model}", event.time.strftime("%Y-%m-%d %H:%M:%S UTC")]
    for label, batch in (("首测", event.first), ("复测", event.repeat)):
        if batch is None:
            continue
        score = batch.score
        if score is None:
            detail = batch.error or "采样失败"
        elif not score["expected_model_in_bank"]:
            detail = f"预期型号尚未收录，第一候选 {score['prediction']}"
        elif score["accepted_model"] is None:
            detail = f"拒绝归因，第一候选 {score['prediction']} ({score['probability']:.1%})"
            if score["reason"]:
                detail += f" · {score['reason']}"
        else:
            detail = f"归因到 {score['accepted_model']} ({score['probability']:.1%})"
        lines.append(f"{label} #{batch.id} · {detail}")
    return _TITLES[event.kind], "\n".join(lines)
