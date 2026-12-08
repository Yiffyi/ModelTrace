import re
from dataclasses import dataclass


_ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


class ProbeError(RuntimeError):
    """Codex failed to produce a usable probe response."""


class InvalidSample(ProbeError):
    """The response was unsuitable for scoring. Try a fresh challenge."""


@dataclass(frozen=True)
class ProbeOutput:
    text: str
    truncated: bool = False
    received_chars: int | None = None
    timed_out: bool = False


def diagnostic(summary: str, detail: str | None) -> ProbeError:
    if detail:
        detail = _ANSI_ESCAPE.sub("", detail)
        detail = "".join(char for char in detail if char.isprintable() or char.isspace())
        detail = " ".join(detail.split())
    return ProbeError(f"{summary} ({detail})" if detail else summary)
