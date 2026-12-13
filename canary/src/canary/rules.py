import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from .detection import DetectionResult


@dataclass(frozen=True)
class CodexError:
    error: dict[str, object]
    will_retry: bool | None = None
    effort: str | None = None


@dataclass(frozen=True)
class CheckScored:
    score: DetectionResult


@dataclass(frozen=True)
class RuleDecision:
    rule_id: str
    reason: str
    action: Literal["move_to_drift"]


type RuleEvent = CodexError | CheckScored

_DISABLED_REJECTION = re.compile(
    r"""Unsupported value:\s*['"]disabled['"]\s+is not supported with the ['"][^'"]+['"] model\b""",
    re.IGNORECASE,
)
_QUOTED_DISABLED = re.compile(r"""['"]disabled['"]""")


def _fingerprint_drift(event: RuleEvent) -> RuleDecision | None:
    if isinstance(event, CheckScored) and event.score["outcome"] == "mismatch":
        return RuleDecision("fingerprint_drift", "指纹漂移", "move_to_drift")
    return None


def _upstream_overloaded(event: RuleEvent) -> RuleDecision | None:
    if isinstance(event, CodexError):
        details = event.error.get("additionalDetails")
        if isinstance(details, str) and "Our servers are currently overloaded" in details:
            return RuleDecision("upstream_overloaded", "上游服务过载", "move_to_drift")
    return None


def _effort_unsupported(event: RuleEvent) -> RuleDecision | None:
    if (not isinstance(event, CodexError) or event.will_retry is True
            or event.effort not in ("persistent", "disabled")):
        return None
    error = event.error
    if error.get("param") not in (None, "reasoning.effort"):
        return None
    structured = error.get("code") == "unsupported_value" and error.get("param") == "reasoning.effort"
    for field in ("message", "additionalDetails"):
        detail = error.get(field)
        if isinstance(detail, str) and (
            _DISABLED_REJECTION.search(detail) or (structured and _QUOTED_DISABLED.search(detail))
        ):
            return RuleDecision("effort_unsupported", "上游拒绝 disabled 档位", "move_to_drift")
    return None


RULES: dict[str, Callable[[RuleEvent], RuleDecision | None]] = {
    "fingerprint_drift": _fingerprint_drift,
    "upstream_overloaded": _upstream_overloaded,
    "effort_unsupported": _effort_unsupported,
}
DEFAULT_RULES = ("fingerprint_drift",)


def evaluate(enabled: tuple[str, ...], event: RuleEvent) -> RuleDecision | None:
    for rule_id in enabled:
        decision = RULES[rule_id](event)
        if decision is not None:
            return decision
    return None
