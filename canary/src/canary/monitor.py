import asyncio
import os
import random
import re
from collections import Counter
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from itertools import chain
from pathlib import Path

from loguru import logger

from .collection import append_fingerprint_sample
from .config import Config, ConfigError, next_run_time
from .cpr import CprAccount, CprClient, CprError, CprRound
from .detection import Challenge, DetectionResult, Detector, Sample
from .events import CheckAction, CheckEvent, EventType, RoundFailure, RoundSummary, build_event
from .notifiers import notify
from .probe import InvalidSample, ProbeError, ProbeOutput, ProbeRuleMatch
from .rules import CheckScored, evaluate
from .runner import run_probe
from .storage import finish_action, prepare_database, record_check


def utc_now() -> datetime:
    return datetime.now(UTC)


def now() -> str:
    return utc_now().isoformat(timespec="seconds")


async def codex_version(config: Config) -> str | None:
    try:
        process = await asyncio.create_subprocess_exec(
            "codex", "--version", cwd=config.workdir if config.backend == "exec" else None,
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


async def request_challenge(
    config: Config, challenge: Challenge, attempts: list[dict], route: CprRound | None,
    *, quick: bool = False, keep_reply: bool = False,
) -> tuple[ProbeOutput, dict]:
    attempt = {"id": challenge["id"], "expected_count": challenge["expected_count"], "backend": config.backend}
    if quick:
        attempt["kind"] = "quick"
    attempts.append(attempt)
    trace_dir = None
    if config.app_server_trace_dir is not None:
        trace_dir = config.app_server_trace_dir / f"{utc_now():%Y%m%dT%H%M%S%fZ}-{challenge['id']}"
        attempt["trace_dir"] = str(trace_dir)
    limit = None if quick or keep_reply else config.max_output_chars_per_sample
    if limit is not None:
        attempt["max_output_chars_per_sample"] = limit
    try:
        output = await run_probe(
            challenge["prompt"], codex_home=config.codex_home, cwd=config.workdir,
            model=config.model, effort=config.effort, profile=config.profile, backend=config.backend,
            timeout_seconds=config.timeout_seconds, cpr=route, max_output_chars_per_sample=limit,
            trace_dir=trace_dir, rules=config.rules, stop_on_output=quick, keep_full_reply=keep_reply,
        )
    except ProbeError as exc:
        attempt.update(accepted=False, error=str(exc))
        if isinstance(exc, ProbeRuleMatch):
            attempt["rule_evidence"] = exc.evidence
        raise
    if output.received_chars is not None:
        attempt.update(received_chars=output.received_chars, kept_chars=len(output.text), truncated=output.truncated)
    if output.timed_out:
        attempt["timed_out"] = True
    return output, attempt


async def valid_samples(
    config: Config, detector: Detector, attempts: list[dict], route: CprRound | None,
    keep_reply: bool, account: CprAccount | None, version: str | None,
) -> AsyncIterator[Sample]:
    budget = 2 * config.max_samples
    packets = (detector.generate_challenges(min(3, budget - start)) for start in range(0, budget, 3))
    for challenge in chain.from_iterable(packets):
        try:
            output, attempt = await request_challenge(config, challenge, attempts, route, keep_reply=keep_reply)
        except InvalidSample:
            continue
        # Keep the raw reply for enrollment, and score only unambiguously complete numbers.
        text = re.sub(r"\d+\Z", "", output.text) if keep_reply and output.truncated else output.text
        validation = detector.validate_sample(text, challenge["expected_count"])
        if keep_reply:
            try:
                path = append_fingerprint_sample(
                    config.database, model=config.model, effort=config.effort, backend=config.backend,
                    challenge=challenge, output=output, validation=validation, codex_version=version,
                    account_email=account.email if account else None,
                )
            except OSError as exc:
                attempt["error"] = f"保存指纹回复失败 · {exc}"
                raise ProbeError(attempt["error"]) from exc
            if path is not None:
                attempt["sample_path"] = str(path)
        attempt.update(validation)
        if output.truncated:
            limit = (f"超时 {config.timeout_seconds}s" if output.timed_out
                     else f"达到字符上限 {config.max_output_chars_per_sample}")
            logger.info("采样{} · 保留 {} 字符 · 完整数字 {}/{}（最低要求）", limit, len(output.text),
                        validation["parsed_numbers"], validation["minimum_numbers"])
        if validation["accepted"]:
            yield {"text": text, "expected_count": challenge["expected_count"]}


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
    action: CheckAction | None = None, *, quick: bool = False,
) -> CheckEvent:
    batch = record_check(config, detector, version, started_at, now(), attempts, score, error, account, action, quick=quick)
    event = build_event(config.model, batch, timezone=config.timezone)
    subject = f"{config.model} · {account.display_email}" if account else config.model
    if error:
        logger.error("#{} {} · {}", batch.id, subject, error)
    elif quick:
        logger.info("#{} {} · 快速检查收到回复", batch.id, subject)
    elif score:
        detail = "无有效样本"
        if score["prediction"] is not None:
            detail = (f"第一候选 {score['prediction']} ({score['probability']:.1%})"
                      f" · 库外概率 {score['unknown_probability']:.1%}")
        logger.log("INFO" if batch.outcome == "match" else "WARNING",
                   "#{} {} · {} · 指纹 {}{}", batch.id, subject, batch.outcome, detail,
                   f" · {score['reason']}" if score["reason"] else "")
    return event


async def sample_account(
    config: Config, detector: Detector, version: str | None, *,
    route: CprRound | None = None, account: CprAccount | None = None, source_group_id: str | None = None,
    force_full: bool = False,
) -> CheckEvent:
    started_at = now()
    attempts = []
    error = None
    score = None
    decision = None
    attempt_id = None
    target = route is not None and source_group_id == route.target_group_id
    quick = target and not force_full and random.random() >= route.config.spot_check_probability
    try:
        if quick:
            challenge, = detector.generate_challenges(1)
            await request_challenge(config, challenge, attempts, route, quick=True)
        else:
            logger.info("开始采样 {} / {}", config.model, config.effort)
            source = valid_samples(config, detector, attempts, route, target or config.keep_full_replies, account, version)
            score = await score_samples(config, detector, source)
            decision = evaluate(config.rules, CheckScored(score))
    except ProbeRuleMatch as exc:
        decision = exc.decision
        error = str(exc)
        attempt_id = attempts[-1]["id"]
    except ProbeError as exc:
        error = str(exc)

    action = None
    if decision:
        action = CheckAction(decision.action, decision.reason, decision.rule_id, attempt_id)
        logger.info("命中规则 {} · {}", decision.rule_id, decision.reason)
        if route is None or route.drift_group_id is None:
            action = replace(action, status="skipped", detail="未配置 CPR 漂移分组")
        elif source_group_id == route.drift_group_id:
            action = replace(action, status="skipped", detail="账号已在漂移分组")
    elif route and source_group_id and score and score["outcome"] == "match":
        if source_group_id == route.drift_group_id:
            action = CheckAction("move_to_recovery", "首次匹配，移入中间组等待下一轮复核")
        elif source_group_id == route.recovery_group_id:
            action = CheckAction("move_to_target", "中间组复核匹配")
    return finish_check(config, detector, version, started_at, attempts, score, error, account, action, quick=quick)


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
    move: Callable[[str, str, str], Awaitable[None]], database: Path,
) -> CheckEvent:
    action = event.batch.action
    if action is None or action.status != "pending":
        return event
    if action.action == "move_to_drift":
        destination = route.drift_group_id
        name = route.config.drift_group_name
        assert destination is not None
    elif action.action == "move_to_recovery":
        destination = route.recovery_group_id
        name = route.config.recovery_group_name
        assert destination is not None
    elif action.action == "move_to_target":
        destination = route.target_group_id
        name = route.config.target_group_name
    else:
        raise ValueError(f"Unknown check action {action.action!r}")
    try:
        await move(account.id, source_group_id, destination)
    except CprError as exc:
        action = replace(action, status="failed", detail=f"转至分组 {name} 失败 · {exc}")
        logger.error("账号 {} · {}", account.display_email, action.detail)
    else:
        action = replace(action, status="succeeded", detail=f"已移至分组 {name}")
        logger.info("账号 {} · {}", account.display_email, action.detail)
        if action.action == "move_to_target":
            event = replace(event, kind=EventType.RECOVERED, target_group_name=name)
    finish_action(database, event.batch.id, action)
    return replace(event, batch=replace(event.batch, action=action))


async def run_probe_workers(
    routes: list[CprRound], accounts: list[CprAccount],
    inspect_account: Callable[[CprRound, CprAccount], Awaitable[None]],
) -> None:
    # A worker takes the next account synchronously, then owns it through the whole check.
    pending = iter(accounts)

    async def worker(route: CprRound) -> None:
        for account in pending:
            await inspect_account(route, account)

    async with asyncio.TaskGroup() as tasks:
        for route in routes[:len(accounts)]:
            tasks.create_task(worker(route), name=route.probe_name)


async def inspect_cpr_group(
    client: CprClient, routes: list[CprRound], source_group_id: str, config: Config, detector: Detector,
    version: str | None, summary: RoundSummary, inspected: set[str],
    *, selected_account: CprAccount | None = None,
) -> None:
    recovery = source_group_id != routes[0].target_group_id
    try:
        members = [selected_account] if selected_account else await client.members(source_group_id)
    except CprError as exc:
        await cpr_round_failure(config, detector, version, summary, RoundFailure.PREPARE, exc, recovery=recovery)
        return
    summary.account_statuses = Counter(account.status for account in members)
    accounts = []
    for account in members:
        if account.status == "normal" and account.id not in inspected:
            inspected.add(account.id)
            accounts.append(account)
    summary.planned = len(accounts)
    logger.info("本轮 CPR 分组 {} 中有 {} 个待检查账号", summary.target_group_name, len(accounts))

    async def inspect_account(route: CprRound, account: CprAccount) -> None:
        switching_at = now()
        logger.info("{} 切换 CPR 账号 {}", route.probe_name, account.display_email)
        try:
            if not await client.select(account.id, route, source_group_id):
                logger.info("跳过 CPR 账号 {}，状态已变更", account.display_email)
                summary.skipped += 1
                if selected_account is not None:
                    summary.errors.append(f"{account.display_email} 状态已变更，未执行检测")
                return
        except CprError as exc:
            event = finish_check(config, detector, version, switching_at, [], None, str(exc), account)
        else:
            event = await sample_account(
                config, detector, version, route=route, account=account, source_group_id=source_group_id,
                force_full=selected_account is not None,
            )

        summary.counts[event.kind] += 1
        event = await route_account_result(route, source_group_id, account, event, client.move, config.database)
        move_failed = event.batch.action is not None and event.batch.action.status == "failed"
        if move_failed:
            summary.errors.append(f"{account.display_email} · {event.batch.action.detail}")
        if not recovery or event.kind == EventType.RECOVERED:
            await notify(config.notifications, event)
            if move_failed and event.kind != EventType.CHECK_FAILED:
                await notify(config.notifications, replace(event, kind=EventType.CHECK_FAILED))

    try:
        await run_probe_workers(routes, accounts, inspect_account)
    finally:
        for route in routes[:len(accounts)]:
            try:
                await client.clear(route.probe_group_id)
            except CprError as exc:
                failure = CprError(f"{route.probe_name} · {exc}")
                await cpr_round_failure(config, detector, version, summary, RoundFailure.CLEANUP, failure,
                                        recovery=recovery)


async def report_summary(config: Config, summary: RoundSummary) -> None:
    summary.finished_at = utc_now()
    await notify(config.notifications, summary)


async def check(config: Config, detector: Detector, *, account_email: str | None = None) -> int:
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
        if account_email is not None:
            try:
                route, source_id, account = await client.prepare_account(account_email)
            except CprError as exc:
                logger.error("单账号巡检失败 · {}", exc)
                return 2
            if source_id == route.drift_group_id:
                summary.target_group_name = config.cpr.drift_group_name
            elif source_id == route.recovery_group_id:
                summary.target_group_name = config.cpr.recovery_group_name
            await inspect_cpr_group(client, [route], source_id, config, detector, version, summary, set(),
                                    selected_account=account)
            return summary.exit_code
        try:
            routes = await client.prepare()
        except CprError as exc:
            await cpr_round_failure(config, detector, version, summary, RoundFailure.PREPARE, exc, recovery=False)
            await report_summary(config, summary)
            return summary.exit_code

        inspected: set[str] = set()
        await inspect_cpr_group(client, routes, routes[0].target_group_id, config, detector, version, summary, inspected)
        await report_summary(config, summary)
        exit_code = summary.exit_code
        for group_id, name in ((routes[0].recovery_group_id, config.cpr.recovery_group_name),
                               (routes[0].drift_group_id, config.cpr.drift_group_name)):
            if group_id is not None:
                stage = RoundSummary(config.model, timezone=config.timezone, target_group_name=name)
                await inspect_cpr_group(client, routes, group_id, config, detector, version, stage, inspected)
                exit_code = max(exit_code, stage.exit_code)
        return exit_code


async def monitor(config: Config, *, once: bool, account_email: str | None = None) -> int:
    if account_email is not None:
        account_email = account_email.strip()
        if not account_email:
            raise ConfigError("--account 需要提供完整邮箱")
        if config.cpr is None:
            raise ConfigError("--account 需要配置 [cpr]")
    if config.backend == "exec":
        config.workdir.mkdir(parents=True, exist_ok=True)
    prepare_database(config.database)
    detector = Detector()
    if once:
        return await check(config, detector, account_email=account_email)
    while True:
        scheduled = next_run_time(config.cron, config.timezone, utc_now())
        logger.info("下次巡检 {} ({})", scheduled.isoformat(timespec="seconds"), config.timezone.key)
        # Recheck wall time after sleep so clock adjustments are reflected promptly.
        while (remaining := scheduled.timestamp() - utc_now().timestamp()) > 0:
            await asyncio.sleep(min(remaining, 60))
        await check(config, detector)
