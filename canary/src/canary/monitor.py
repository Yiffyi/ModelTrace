import asyncio
import json
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger

from .config import Config
from .detection import CHALLENGE_COUNT, DetectionResult, Detector, Sample
from .runner import InvalidSample, ProbeError, run_probe


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def prepare_database(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS checks (
                id INTEGER PRIMARY KEY,
                repeat_of INTEGER REFERENCES checks(id),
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


async def sample_batch(
    config: Config, detector: Detector, version: str | None, repeat_of: int | None = None
) -> tuple[int, DetectionResult | None]:
    started_at = now()
    attempts = []
    samples: list[Sample] = []
    score = None
    error = None
    try:
        logger.info("开始采样 {} / {}{}", config.model, config.effort, f" · 复测 #{repeat_of}" if repeat_of else "")
        for challenge in detector.generate_challenges(CHALLENGE_COUNT * 2):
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
                samples.append({"text": text, "expected_count": challenge["expected_count"]})
            if len(samples) == CHALLENGE_COUNT:
                break
        if len(samples) != CHALLENGE_COUNT:
            raise ProbeError(f"Only {len(samples)} of {CHALLENGE_COUNT} required samples were usable")
        score = detector.score(config.model, samples)
    except ProbeError as exc:
        error = str(exc)

    outcome = score["outcome"] if score else "error"
    with closing(sqlite3.connect(config.database)) as db, db:
        row = db.execute("""
            INSERT INTO checks (
                repeat_of, started_at, finished_at, model, effort, profile, codex_home, workdir,
                codex_version, bank_sha256, detector_sha256, outcome, attempts, score, error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            repeat_of, started_at, now(), config.model, config.effort, config.profile,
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
    return batch_id, score


async def check(config: Config, detector: Detector) -> int:
    version = await codex_version(config)
    batch_id, first = await sample_batch(config, detector, version)
    if first is None:
        return 2
    if first["outcome"] == "match":
        return 0
    if not first["expected_model_in_bank"]:
        logger.warning("指纹库尚未收录预期型号 {}", config.model)
        return 1
    logger.info("重新采样以复核 #{}", batch_id)
    _, repeat = await sample_batch(config, detector, version, repeat_of=batch_id)
    if repeat is None:
        return 2
    if repeat["outcome"] == "match":
        logger.info("#{} 复测匹配预期型号 {}", batch_id, config.model)
        return 0
    if first["outcome"] == repeat["outcome"] == "mismatch" and first["accepted_model"] == repeat["accepted_model"]:
        logger.warning("#{} 指纹偏移：两组均归因到 {}，预期 {}", batch_id, repeat["accepted_model"], config.model)
    else:
        logger.warning("#{} 复测后归因仍待确认", batch_id)
    return 1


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
