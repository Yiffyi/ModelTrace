import hashlib
import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from .detection import Challenge, SampleValidation
from .probe import ProbeOutput


def append_fingerprint_sample(
    database: Path,
    *,
    model: str,
    effort: str,
    backend: str,
    challenge: Challenge,
    output: ProbeOutput,
    validation: SampleValidation,
    codex_version: str | None = None,
    account_email: str | None = None,
) -> Path | None:
    """Append a candidate reference row with the requested model and original reply."""
    if not output.text:
        return None
    path = database.parent / "effort-samples" / f"{quote(model, safe='')}.jsonl"
    prompt = challenge["prompt"]
    row = {
        "row_id": uuid4().hex,
        "bank_id": "gpt",
        "source": model,
        "condition_id": f"canary-{backend}",
        "provider": "codex",
        "cli_version": codex_version,
        "reasoning_effort": "disabled" if effort == "persistent" else effort,
        "challenge_id": challenge["id"],
        "prompt_key": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "prompt": prompt,
        "requested_count": challenge["expected_count"],
        "parsed_count": validation["parsed_numbers"],
        "strict_threshold": validation["minimum_numbers"],
        "strict_valid": validation["accepted"] and not output.truncated and not output.timed_out,
        "truncated": output.truncated,
        "timed_out": output.timed_out,
        "text": output.text,
        "account_email": account_email,
        "collected_at": datetime.now(UTC).isoformat(),
    }
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.is_symlink():
        raise OSError(f"Reply archive directory is a symbolic link: {path.parent}")
    with open(path, "a", encoding="utf-8", opener=_open_archive) as handle:
        handle.write(json.dumps(row) + "\n")
    return path


def _open_archive(path: str, flags: int) -> int:
    if os.path.lexists(path) and not stat.S_ISREG(os.lstat(path).st_mode):
        raise OSError(f"Reply archive is not a regular file: {path}")
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(f"Reply archive is not a regular file: {path}")
    return fd
