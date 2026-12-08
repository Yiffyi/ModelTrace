import asyncio
import os
from collections import Counter
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from itertools import chain

from loguru import logger

from .config import Config, next_run_time
from .cpr import CprAccount, CprClient, CprError, CprRound
from .detection import DetectionResult, Detector, Sample
from .events import CheckEvent, EventType, RoundFailure, RoundSummary, build_event
from .notifiers import notify
from .probe import InvalidSample, ProbeError
from .runner import run_probe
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
        attempt = {"id": challenge["id"], "expected_count": challenge["expected_count"], "backend": config.backend}
        trace_dir = None
        if config.app_server_trace_dir is not None:
            trace_dir = config.app_server_trace_dir / f"{utc_now():%Y%m%dT%H%M%S%fZ}-{challenge['id']}"
            attempt["trace_dir"] = str(trace_dir)
        if config.max_output_chars_per_sample is not None:
            attempt["max_output_chars_per_sample"] = config.max_output_chars_per_sample
        attempts.append(attempt)
        try:
            output = await run_probe(
                challenge["prompt"], codex_home=config.codex_home, cwd=config.workdir,
                model=config.model, effort=config.effort, profile=config.profile,
                timeout_seconds=config.timeout_seconds, cpr=route, backend=config.backend,
                max_output_chars_per_sample=config.max_output_chars_per_sample,
                trace_dir=trace_dir,
            )
        except InvalidSample as exc:
            attempt.update(accepted=False, error=str(exc))
            continue
        except ProbeError as exc:
            attempt.update(accepted=False, error=str(exc))
            raise
        if output.received_chars is not None:
            attempt.update(received_chars=output.received_chars, kept_chars=len(output.text), truncated=output.truncated)
        if output.timed_out:
            attempt["timed_out"] = True
        validation = detector.validate_sample(output.text, challenge["expected_count"])
        attempt.update(validation)
        if output.truncated:
            limit = (f"超时 {config.timeout_seconds}s" if output.timed_out
                     else f"达到字符上限 {config.max_output_chars_per_sample}")
            logger.info("采样{} · 保留 {} 字符 · 完整数字 {}/{}（最低要求）", limit, len(output.text),
                        validation["parsed_numbers"], validation["minimum_numbers"])
        if validation["accepted"]:
            yield {"text": output.text, "expected_count": challenge["expected_count"]}


async def score_samples(config: Config, detector: Detector, source: AsyncIterable[Sample]) -> DetectionResult:
    samples: list[Sample] = []
    score: DetectionResult | None = None
    threshold = config.early_stop_probability
    crossed = False
    async for sample in source:
        samples.append(sample)
        score = detector.score(config.model, samples, accepted_model_pattern=config.accepted_model_pattern)
        probability = score["probability"]
        crossed = threshold is not None and probability is not None and probability > threshold
        logger.info("累计 {}/{} 份有效样本 · 第一候选 {} ({:.2%})",
                    len(samples), config.max_samples, score["prediction"], probability)
        if crossed or len(samples) == config.max_samples:
            break
    else:
        if score is None:
            score = detector.score(config.model, samples, accepted_model_pattern=config.accepted_model_pattern)
        score.update(outcome="mismatch", reason="insufficient_samples")
    score.update(threshold_confirmed=crossed, early_stop_probability=threshold, max_samples=config.max_samples)
    return score


def finish_check(
    config: Config, detector: Detector, version: str | None, started_at: str,
    attempts: list[dict], score: DetectionResult | None, error: str | None, account: CprAccount | None,
) -> CheckEvent:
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
    return event


async def sample_account(
    config: Config, detector: Detector, version: str | None, *,
    route: CprRound | None = None, account: CprAccount | None = None,
) -> CheckEvent:
    started_at = now()
    attempts = []
    error = None
    score = None
    try:
        logger.info("开始采样 {} / {}", config.model, config.effort)
        score = await score_samples(config, detector, valid_samples(config, detector, attempts, route))
    except ProbeError as exc:
        error = str(exc)
    return finish_check(config, detector, version, started_at, attempts, score, error, account)


async def cpr_round_failure(
    config: Config, detector: Detector, version: str | None, summary: RoundSummary,
    stage: RoundFailure, exc: CprError, *, recovery: bool,
) -> None:
    message = f"{stage} · {summary.target_group_name} · {exc}"
    summary.failure = stage
    summary.errors.append(message)
    event = finish_check(config, detector, version, summary.started_at.isoformat(timespec="seconds"),
                         [], None, message, None)
    if not recovery:
        await notify(config.notifications, event)


async def route_account_result(
    route: CprRound, source_group_id: str, account: CprAccount, event: CheckEvent,
    move: Callable[[str, str, str], Awaitable[None]],
) -> CheckEvent | None:
    if source_group_id == route.target_group_id:
        if route.drift_group_id is not None and event.kind == EventType.DRIFT_CONFIRMED:
            await move(account.id, source_group_id, route.drift_group_id)
            logger.info("账号 {} 已移入漂移分组 {}", account.display_email, route.config.drift_group_name)
        return event

    if event.kind != EventType.MATCHED:
        return None
    await move(account.id, source_group_id, route.target_group_id)
    logger.info("账号 {} 已移回待测分组 {}", account.display_email, route.config.target_group_name)
    return replace(event, kind=EventType.RECOVERED, target_group_name=route.config.target_group_name)


async def inspect_cpr_group(
    client: CprClient, route: CprRound, source_group_id: str, config: Config, detector: Detector,
    version: str | None, summary: RoundSummary, inspected: set[str],
) -> None:
    recovery = source_group_id == route.drift_group_id
    try:
        members = await client.members(source_group_id)
    except CprError as exc:
        await cpr_round_failure(config, detector, version, summary, RoundFailure.PREPARE, exc, recovery=recovery)
        return
    summary.account_statuses = Counter(account.status for account in members)
    accounts = [account for account in members if account.status == "normal" and account.id not in inspected]
    summary.planned = len(accounts)
    logger.info("本轮 CPR 分组 {} 中有 {} 个待检查账号", summary.target_group_name, len(accounts))
    try:
        for account in accounts:
            switching_at = now()
            inspected.add(account.id)
            logger.info("切换 CPR 账号 {}", account.display_email)
            try:
                if not await client.select(account.id, route, source_group_id):
                    logger.info("跳过 CPR 账号 {}，状态已变更", account.display_email)
                    summary.skipped += 1
                    continue
            except CprError as exc:
                event = finish_check(config, detector, version, switching_at, [], None, str(exc), account)
            else:
                event = await sample_account(config, detector, version, route=route, account=account)

            summary.counts[event.kind] += 1
            try:
                notice = await route_account_result(route, source_group_id, account, event, client.move)
            except CprError as exc:
                message = f"从分组 {summary.target_group_name} 转组失败 · {exc}"
                summary.errors.append(f"{account.display_email} · {message}")
                failed = finish_check(config, detector, version, now(), [], None, message, account)
                if not recovery:
                    await notify(config.notifications, event)
                    await notify(config.notifications, failed)
            else:
                if notice is not None:
                    await notify(config.notifications, notice)
    finally:
        try:
            await client.clear(route.probe_group_id)
        except CprError as exc:
            await cpr_round_failure(config, detector, version, summary, RoundFailure.CLEANUP, exc, recovery=recovery)


async def report_summary(config: Config, summary: RoundSummary) -> None:
    summary.finished_at = utc_now()
    await notify(config.notifications, summary)


async def check(config: Config, detector: Detector) -> int:
    summary = RoundSummary(
        config.model, timezone=config.timezone,
        target_group_name=config.cpr.target_group_name if config.cpr else None,
    )
    version = await codex_version(config)
    if config.cpr is None:
        summary.planned = 1
        event = await sample_account(config, detector, version)
        summary.counts[event.kind] += 1
        await notify(config.notifications, event)
        await report_summary(config, summary)
        return summary.exit_code

    async with CprClient(config.cpr) as client:
        try:
            route = await client.prepare()
        except CprError as exc:
            await cpr_round_failure(config, detector, version, summary, RoundFailure.PREPARE, exc, recovery=False)
            await report_summary(config, summary)
            return summary.exit_code

        inspected: set[str] = set()
        await inspect_cpr_group(client, route, route.target_group_id, config, detector, version, summary, inspected)
        await report_summary(config, summary)
        if route.drift_group_id is None:
            return summary.exit_code
        recovery = RoundSummary(config.model, timezone=config.timezone, target_group_name=config.cpr.drift_group_name)
        await inspect_cpr_group(client, route, route.drift_group_id, config, detector, version, recovery, inspected)
        return max(summary.exit_code, recovery.exit_code)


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
