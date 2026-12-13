import re
from dataclasses import dataclass

from .rules import CodexError, RuleDecision, evaluate


_ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


class ProbeError(RuntimeError):
    """Codex failed to produce a usable probe response."""


class InvalidSample(ProbeError):
    """The response was unsuitable for scoring. Try a fresh challenge."""


class ProbeRuleMatch(ProbeError):
    """An active rule matched while Codex was producing the probe response."""

    def __init__(self, decision: RuleDecision, evidence: dict[str, object]) -> None:
        super().__init__(decision.reason)
        self.decision = decision
        self.evidence = evidence


@dataclass(frozen=True)
class ProbeOutput:
    text: str
    truncated: bool = False
    received_chars: int | None = None
    timed_out: bool = False


def check_probe_rules(rules: tuple[str, ...], error: object, effort: str, will_retry: bool | None = None) -> None:
    if isinstance(error, dict) and (decision := evaluate(rules, CodexError(error, will_retry, effort))):
        raise ProbeRuleMatch(decision, {"error": error, "willRetry": will_retry})


def diagnostic(summary: str, detail: str | None) -> ProbeError:
    if detail:
        detail = _ANSI_ESCAPE.sub("", detail)
        detail = "".join(char for char in detail if char.isprintable() or char.isspace())
        detail = " ".join(detail.split())
    return ProbeError(f"{summary} ({detail})" if detail else summary)
