import asyncio
import os
from collections import Counter
from collections.abc import AsyncIterable, AsyncIterator
from datetime import UTC, datetime
from itertools import chain

from loguru import logger

from .config import Config, next_run_time
from .cpr import CprAccount, CprClient, CprError, CprRound
from .detection import DetectionResult, Detector, Sample
from .events import EventType, RoundFailure, RoundSummary, build_event
from .notifiers import notify
from .runner import InvalidSample, ProbeError, run_probe
from .storage import prepare_database, record_check


def utc_now() -> datetime:
    return datetime.now(UTC)


def now() -> str:
    return utc_now().isoformat(timespec="seconds")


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


async def valid_samples(
    config: Config, detector: Detector, attempts: list[dict], route: CprRound | None,
) -> AsyncIterator[Sample]:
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
                timeout_seconds=config.timeout_seconds, cpr=route,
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
    score: DetectionResult | None = None
    threshold = config.early_stop_probability
    crossed = False
    async for sample in source:
        samples.append(sample)
        score = detector.score(config.model, samples)
        probability = score["probability"]
        crossed = threshold is not None and probability is not None and probability > threshold
        logger.info("累计 {}/{} 份有效样本 · 第一候选 {} ({:.2%})",
                    len(samples), config.max_samples, score["prediction"], probability)
        if crossed or len(samples) == config.max_samples:
            break
    else:
        if score is None:
            score = detector.score(config.model, samples)
        score.update(outcome="mismatch", reason="insufficient_samples")
    score.update(threshold_confirmed=crossed, early_stop_probability=threshold, max_samples=config.max_samples)
    return score


async def finish_check(
    config: Config, detector: Detector, version: str | None, started_at: str,
    attempts: list[dict], score: DetectionResult | None, error: str | None, account: CprAccount | None,
) -> EventType:
    batch = record_check(config, detector, version, started_at, now(), attempts, score, error, account)
    event = build_event(config.model, batch, timezone=config.timezone)
    subject = f"{config.model} · {account.display_email}" if account else config.model
    if error:
        logger.error("#{} {} · {}", batch.id, subject, error)
    elif score:
        detail = "无有效样本"
        if score["prediction"] is not None:
            detail = (f"第一候选 {score['prediction']} ({score['probability']:.1%})"
                      f" · 库外概率 {score['unknown_probability']:.1%}")
        logger.log("INFO" if score["outcome"] == "match" else "WARNING",
                   "#{} {} · {} · {}{}", batch.id, subject, score["outcome"], detail,
                   f" · {score['reason']}" if score["reason"] else "")
    await notify(config.notifications, event)
    return event.kind


async def sample_account(
    config: Config, detector: Detector, version: str | None, *,
    route: CprRound | None = None, account: CprAccount | None = None,
) -> EventType:
    started_at = now()
    attempts = []
    error = None
    score = None
    try:
        logger.info("开始采样 {} / {}", config.model, config.effort)
        score = await score_samples(config, detector, valid_samples(config, detector, attempts, route))
    except ProbeError as exc:
        error = str(exc)
    return await finish_check(config, detector, version, started_at, attempts, score, error, account)


async def inspect_cpr_accounts(
    client: CprClient, config: Config, detector: Detector, version: str | None, summary: RoundSummary,
) -> None:
    async def round_error(stage: RoundFailure, exc: CprError) -> None:
        message = f"{stage} · {exc}"
        summary.failure = stage
        summary.errors.append(message)
        started_at = summary.started_at.isoformat(timespec="seconds")
        await finish_check(config, detector, version, started_at, [], None, message, None)

    try:
        route = await client.prepare()
        members = await client.members(route.target_group_id)
    except CprError as exc:
        await round_error(RoundFailure.PREPARE, exc)
        return
    summary.account_statuses = Counter(account.status for account in members)
    accounts = [account for account in members if account.status == "normal"]
    summary.planned = len(accounts)
    logger.info("本轮 CPR 待测组中有 {} 个正常账号", len(accounts))
    try:
        for account in accounts:
            switching_at = now()
            logger.info("切换 CPR 账号 {}", account.display_email)
            try:
                if not await client.select(account.id, route):
                    logger.info("跳过 CPR 账号 {}，状态已变更", account.display_email)
                    summary.skipped += 1
                    continue
            except CprError as exc:
                result = await finish_check(config, detector, version, switching_at, [], None, str(exc), account)
            else:
                result = await sample_account(config, detector, version, route=route, account=account)
            summary.counts[result] += 1
    finally:
        try:
            await client.clear(route.probe_group_id)
        except CprError as exc:
            await round_error(RoundFailure.CLEANUP, exc)


async def check(config: Config, detector: Detector) -> int:
    summary = RoundSummary(
        config.model, timezone=config.timezone,
        target_group_name=config.cpr.target_group_name if config.cpr else None,
    )
    version = await codex_version(config)
    if config.cpr is None:
        summary.planned = 1
        result = await sample_account(config, detector, version)
        summary.counts[result] += 1
    else:
        async with CprClient(config.cpr) as client:
            await inspect_cpr_accounts(client, config, detector, version, summary)
    summary.finished_at = datetime.now(UTC)
    await notify(config.notifications, summary)
    if summary.errors or summary.counts[EventType.CHECK_FAILED]:
        return 2
    if summary.counts[EventType.DRIFT_CONFIRMED]:
        return 1
    return 0


async def monitor(config: Config, *, once: bool) -> int:
    config.workdir.mkdir(parents=True, exist_ok=True)
    prepare_database(config.database)
    detector = Detector()
    if once:
        return await check(config, detector)
    while True:
        scheduled = next_run_time(config.cron, config.timezone, utc_now())
        logger.info("下次巡检 {} ({})", scheduled.isoformat(timespec="seconds"), config.timezone.key)
        # Recheck wall time after sleep so clock adjustments are reflected promptly.
        while (remaining := scheduled.timestamp() - utc_now().timestamp()) > 0:
            await asyncio.sleep(min(remaining, 60))
        await check(config, detector)
