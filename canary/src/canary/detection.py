from __future__ import annotations

import hashlib
import json
import math
import sys
from collections.abc import Sequence
from importlib import import_module
from pathlib import Path
from re import Pattern
from threading import Lock
from types import ModuleType
from typing import Literal, NotRequired, TypedDict

CHALLENGE_COUNT = 3
REPO_ROOT = Path(__file__).resolve().parents[3]
_SOURCE_IMPORT_LOCK = Lock()


class Challenge(TypedDict):
    id: str
    expected_count: int
    prompt: str


class Sample(TypedDict):
    text: str
    expected_count: int


class SampleValidation(TypedDict):
    parsed_numbers: int
    minimum_numbers: int
    accepted: bool


type DetectionReason = Literal["expected_model_not_in_bank", "insufficient_samples", "accepted_model_pattern"]


class DetectionResult(TypedDict):
    outcome: Literal["match", "mismatch"]
    reason: DetectionReason | None
    accepted_model_pattern: str | None
    threshold_confirmed: NotRequired[bool]
    max_samples: NotRequired[int]
    early_stop_probability: NotRequired[float | None]
    sample_count: int
    expected_model: str
    expected_model_in_bank: bool
    expected_probability: float | None
    accepted_model: str | None
    prediction: str | None
    probability: float | None
    in_library_probability: float | None
    unknown_probability: float | None
    runner_up_candidate: str | None
    runner_up_probability: float | None
    rival_dominance_ratio: float | None
    unknown_dominance_ratio: float | None
    reject_reason: str | None
    operating_point: str | None
    thresholds: dict[str, float] | None


def _import_fingerprint(repo_root: Path) -> ModuleType:
    # fingerprint imports v6_portable by its top-level name.
    root_path = str(repo_root)
    with _SOURCE_IMPORT_LOCK:
        sys.path.insert(0, root_path)
        try:
            for name in ("v6_portable", "fingerprint"):
                source = repo_root / f"{name}.py"
                if not source.is_file():
                    raise FileNotFoundError(f"ModelTrace source file is missing: {source}")
                module = import_module(name)
                loaded_file = getattr(module, "__file__", None)
                if not loaded_file or Path(loaded_file).resolve() != source.resolve():
                    raise ImportError(f"{name} was loaded from {loaded_file}, expected {source}")
            return module
        finally:
            sys.path.remove(root_path)


class Detector:
    def __init__(self, repo_root: Path = REPO_ROOT) -> None:
        repo_root = repo_root.resolve()
        self._fingerprint = _import_fingerprint(repo_root)
        digest = hashlib.sha256()
        for name in ("fingerprint.py", "v6_portable.py"):
            digest.update((repo_root / name).read_bytes())
        self.detector_sha256 = digest.hexdigest()
        bank_bytes = (repo_root / "data" / "unified_bank.json").read_bytes()
        self.bank_sha256 = hashlib.sha256(bank_bytes).hexdigest()
        self._bank = json.loads(bank_bytes)
        self._model_ids = {model["id"].casefold(): model["id"] for model in self._bank["models"]}

    def generate_challenges(self, count: int = CHALLENGE_COUNT) -> list[Challenge]:
        """Generate up to 35 challenges with distinct answer lengths per call."""
        return self._fingerprint.generate_challenges(count)

    def validate_sample(self, text: str, expected_count: int) -> SampleValidation:
        minimum_numbers = max(80, math.ceil(expected_count * 0.55))
        try:
            parsed_numbers = len(self._fingerprint.parse_numbers(text))
        except ValueError:
            parsed_numbers = 0
        return {
            "parsed_numbers": parsed_numbers,
            "minimum_numbers": minimum_numbers,
            "accepted": parsed_numbers >= minimum_numbers,
        }

    def score(
        self, expected_model: str, samples: Sequence[Sample], *, accepted_model_pattern: Pattern[str] | None = None,
    ) -> DetectionResult:
        for index, sample in enumerate(samples, start=1):
            validation = self.validate_sample(sample["text"], sample["expected_count"])
            if not validation["accepted"]:
                raise ValueError(
                    f"Sample {index} has {validation['parsed_numbers']} parsed numbers, "
                    f"requires at least {validation['minimum_numbers']}"
                )

        expected_model = expected_model.strip()
        bank_model = self._model_ids.get(expected_model.casefold())
        result = self._fingerprint.analyze_global_outputs(list(samples), self._bank) if samples else {}
        prediction = result.get("prediction")
        expected_probability = next(
            (item["probability"] for item in result.get("results", ()) if item["model"] == bank_model),
            None,
        )

        outcome: Literal["match", "mismatch"] = "mismatch"
        reason: DetectionReason | None = None
        if prediction is None:
            reason = "insufficient_samples"
        elif prediction == bank_model:
            outcome = "match"
        elif accepted_model_pattern is not None and accepted_model_pattern.fullmatch(prediction):
            outcome = "match"
            reason = "accepted_model_pattern"
        elif bank_model is None:
            reason = "expected_model_not_in_bank"

        return {
            "outcome": outcome,
            "reason": reason,
            "accepted_model_pattern": accepted_model_pattern.pattern if accepted_model_pattern is not None else None,
            "sample_count": result.get("used_outputs", 0),
            "expected_model": bank_model or expected_model,
            "expected_model_in_bank": bank_model is not None,
            "expected_probability": expected_probability,
            "accepted_model": prediction,
            "prediction": prediction,
            "probability": result.get("probability"),
            "in_library_probability": result.get("in_library_probability"),
            "unknown_probability": result.get("unknown_probability"),
            "runner_up_candidate": result.get("runner_up_candidate"),
            "runner_up_probability": result.get("runner_up_probability"),
            "rival_dominance_ratio": result.get("rival_dominance_ratio"),
            "unknown_dominance_ratio": result.get("unknown_dominance_ratio"),
            "reject_reason": result.get("reject_reason"),
            "operating_point": result.get("operating_point"),
            "thresholds": result.get("thresholds"),
        }
