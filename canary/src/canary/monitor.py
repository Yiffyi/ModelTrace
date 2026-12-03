import asyncio
import json
import os
import sqlite3
from collections.abc import AsyncIterable, AsyncIterator
from contextlib import closing
from datetime import UTC, datetime
from itertools import chain
from pathlib import Path

from loguru import logger

from .config import Config
from .detection import DetectionResult, Detector, Sample
from .events import BatchResult, EventType, build_event
from .notifiers import notify
from .runner import InvalidSample, ProbeError, run_probe


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def prepare_database(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS checks (
                id INTEGER PRIMARY KEY,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL,
                model TEXT NOT NULL,
                effort TEXT NOT NULL,
                profile TEXT,
                codex_home TEXT NOT NULL,
                workdir TEXT NOT NULL,
                codex_version TEXT,
                bank_sha256 TEXT NOT NULL,
                detector_sha256 TEXT NOT NULL,
                outcome TEXT NOT NULL,
                attempts TEXT NOT NULL,
                score TEXT,
                error TEXT
            )
        """)


async def codex_version(config: Config) -> str | None:
    try:
        process = await asyncio.create_subprocess_exec(
            "codex", "--version", cwd=config.workdir,
            env={**os.environ, "CODEX_HOME": str(config.codex_home)},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return None
    try:
        async with asyncio.timeout(5):
            stdout, _ = await process.communicate()
        if process.returncode == 0:
            return stdout.decode(errors="replace").strip()
        return None
    except TimeoutError:
        return None
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()


async def valid_samples(config: Config, detector: Detector, attempts: list[dict]) -> AsyncIterator[Sample]:
    budget = 2 * config.max_samples
    # Draw small packets to vary the prompts without preparing the entire budget.
    packets = (detector.generate_challenges(min(3, budget - start)) for start in range(0, budget, 3))
    for challenge in chain.from_iterable(packets):
        attempt = {"id": challenge["id"], "expected_count": challenge["expected_count"]}
        attempts.append(attempt)
        try:
            text = await run_probe(
                challenge["prompt"], codex_home=config.codex_home, cwd=config.workdir,
                model=config.model, effort=config.effort, profile=config.profile,
                timeout_seconds=config.timeout_seconds,
            )
        except InvalidSample as exc:
            attempt.update(accepted=False, error=str(exc))
            continue
        validation = detector.validate_sample(text, challenge["expected_count"])
        attempt.update(validation)
        if validation["accepted"]:
            yield {"text": text, "expected_count": challenge["expected_count"]}


async def score_samples(config: Config, detector: Detector, source: AsyncIterable[Sample]) -> DetectionResult:
    samples: list[Sample] = []
    async for sample in source:
        samples.append(sample)
        score = detector.score(config.model, samples)
        threshold = config.early_stop_probability
        crossed = threshold is not None and score["probability"] > threshold
        logger.info("累计 {}/{} 份有效样本 · 第一候选 {} ({:.2%})",
                    len(samples), config.max_samples, score["prediction"], score["probability"])
        if crossed or len(samples) == config.max_samples:
            score.update(threshold_confirmed=crossed, early_stop_probability=threshold, max_samples=config.max_samples)
            return score
    raise ProbeError(f"Only {len(samples)} of {config.max_samples} required samples were usable")


async def sample_batch(config: Config, detector: Detector, version: str | None) -> BatchResult:
    started_at = now()
    attempts = []
    score = None
    error = None
    try:
        logger.info("开始采样 {} / {}", config.model, config.effort)
        score = await score_samples(config, detector, valid_samples(config, detector, attempts))
    except ProbeError as exc:
        error = str(exc)

    outcome = score["outcome"] if score else "error"
    with closing(sqlite3.connect(config.database)) as db, db:
        row = db.execute("""
            INSERT INTO checks (
                started_at, finished_at, model, effort, profile, codex_home, workdir,
                codex_version, bank_sha256, detector_sha256, outcome, attempts, score, error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            started_at, now(), config.model, config.effort, config.profile,
            str(config.codex_home), str(config.workdir), version, detector.bank_sha256, detector.detector_sha256, outcome,
            json.dumps(attempts), json.dumps(score, allow_nan=False) if score else None, error,
        ))
        batch_id = row.lastrowid

    if error:
        logger.error("#{} {} · 采样失败 · {}", batch_id, config.model, error)
    else:
        logger.log("INFO" if outcome == "match" else "WARNING",
                   "#{} {} · {} · 第一候选 {} ({:.1%}) · 库外概率 {:.1%}{}",
                   batch_id, config.model, outcome, score["prediction"], score["probability"],
                   score["unknown_probability"], f" · {score['reason']}" if score["reason"] else "")
    return BatchResult(id=batch_id, score=score, error=error)


async def check(config: Config, detector: Detector) -> int:
    version = await codex_version(config)
    batch = await sample_batch(config, detector, version)
    event = build_event(config.model, batch)
    await notify(config.notifications, event)
    if event.kind == EventType.CHECK_FAILED:
        return 2
    return 0 if event.kind == EventType.MATCHED else 1


async def monitor(config: Config, *, once: bool) -> int:
    config.workdir.mkdir(parents=True, exist_ok=True)
    prepare_database(config.database)
    detector = Detector()
    loop = asyncio.get_running_loop()
    deadline = loop.time()
    while True:
        result = await check(config, detector)
        if once:
            return result
        deadline += config.interval_seconds
        current = loop.time()
        if deadline < current:
            missed = int((current - deadline) // config.interval_seconds) + 1
            deadline += missed * config.interval_seconds
        await asyncio.sleep(max(0, deadline - current))
