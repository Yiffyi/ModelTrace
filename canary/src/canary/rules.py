from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from .detection import DetectionResult


@dataclass(frozen=True)
class AppServerError:
    error: dict[str, object]
    will_retry: bool | None = None


@dataclass(frozen=True)
class CheckScored:
    score: DetectionResult


@dataclass(frozen=True)
class RuleDecision:
    rule_id: str
    reason: str
    action: Literal["move_to_drift"]


type RuleEvent = AppServerError | CheckScored


def _fingerprint_drift(event: RuleEvent) -> RuleDecision | None:
    if isinstance(event, CheckScored) and event.score["outcome"] == "mismatch":
        return RuleDecision("fingerprint_drift", "指纹漂移", "move_to_drift")
    return None


def _upstream_overloaded(event: RuleEvent) -> RuleDecision | None:
    if isinstance(event, AppServerError):
        details = event.error.get("additionalDetails")
        if isinstance(details, str) and "Our servers are currently overloaded" in details:
            return RuleDecision("upstream_overloaded", "上游服务过载", "move_to_drift")
    return None


RULES: dict[str, Callable[[RuleEvent], RuleDecision | None]] = {
    "fingerprint_drift": _fingerprint_drift,
    "upstream_overloaded": _upstream_overloaded,
}
DEFAULT_RULES = ("fingerprint_drift",)


def evaluate(enabled: tuple[str, ...], event: RuleEvent) -> RuleDecision | None:
    for rule_id in enabled:
        decision = RULES[rule_id](event)
        if decision is not None:
            return decision
    return None
