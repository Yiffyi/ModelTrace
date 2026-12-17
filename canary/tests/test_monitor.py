import asyncio
import base64
import hmac
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import tempfile
import time
import unittest
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from itertools import islice
from pathlib import Path
from sys import executable
from threading import Thread
from unittest.mock import patch

from loguru import logger
from typer.testing import CliRunner

from canary.cli import app
from canary.config import ConfigError, CprConfig, load_config
from canary.cpr import CprAccount, CprRound, transferred_group_ids
from canary.detection import Detector
from canary.events import EventType, format_message
from canary.monitor import check, finish_check, monitor, route_account_result, run_probe_workers, sample_account, score_samples
from canary.probe import ProbeError, ProbeOutput, ProbeRuleMatch
from canary.rules import RuleDecision
from canary.storage import prepare_database, record_check


class MonitorTest(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[2] / "tmp"
        scratch.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "home").mkdir()
        # Fails inside the real CLI before inference.
        (self.root / "home/invalid-test-profile.config.toml").write_text(
            'approval_policy = "https://example.invalid/policy"\n'
        )
        self.config = self.root / "canary.toml"
        self.future_cron = f"0 {(datetime.now(UTC).hour + 12) % 24} * * *"
        self.config.write_text(
            'codex_home = "home"\nmodel = "gpt-6.2-sol"\neffort = "high"\n'
            'profile = "invalid-test-profile"\ntimeout_seconds = 10\n'
        )

    @contextmanager
    def capture_notifications(self):
        received = []
        database = self.root / "canary.sqlite3"

        class Capture(BaseHTTPRequestHandler):
            # Reject deliveries after recording the request and committed checks.
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with closing(sqlite3.connect(database)) as db:
                    rows = db.execute("SELECT id, outcome FROM checks ORDER BY id").fetchall()
                received.append((self.path, rows, payload))
                self.send_error(503)

            def log_message(self, *args):
                pass

        with HTTPServer(("127.0.0.1", 0), Capture) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                yield f"http://127.0.0.1:{server.server_port}", received
            finally:
                server.shutdown()
                worker.join()

    def canary_environment(self):
        return {**os.environ, "TMPDIR": str(self.root), "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}

    def feishu_card(self, payload):
        self.assertEqual(payload["msg_type"], "interactive")
        card = payload["card"]
        self.assertEqual(card["schema"], "2.0")
        title = card["header"]["title"]
        self.assertEqual(title["tag"], "plain_text")
        [body] = card["body"]["elements"]
        self.assertEqual(body["tag"], "markdown")
        return title["content"], body["content"]

    def test_config_resolves_relative_paths_and_rejects_misspelled_settings(self):
        self.assertEqual(load_config(self.config).codex_home, self.root / "home")
        with self.config.open("a") as stream:
            stream.write('time_zone = "UTC"\n')
        with self.assertRaisesRegex(ConfigError, "time_zone"):
            load_config(self.config)

    def test_free_worker_takes_remaining_accounts_while_another_probe_is_busy(self):
        settings = CprConfig(base_url="https://example.invalid", admin_api_key="test",
                             probe_prefix="p", workers=2, target_group_name="T")
        routes = [CprRound(settings, f"group{i}", "target", f"key{i}", None, settings.probe_name(i))
                  for i in (1, 2)]
        accounts = [CprAccount(str(i), None, "normal") for i in range(5)]
        assigned = {}
        busy = set()

        async def run():
            release_first = asyncio.Event()

            async def inspect(route, account):
                self.assertNotIn(account.id, assigned)
                self.assertNotIn(route.probe_group_id, busy)
                assigned[account.id] = route
                busy.add(route.probe_group_id)
                if account == accounts[0]:
                    await release_first.wait()
                elif account == accounts[-1]:
                    release_first.set()
                busy.remove(route.probe_group_id)

            async with asyncio.timeout(2):
                await run_probe_workers(routes, accounts, inspect)

        asyncio.run(run())
        self.assertEqual(set(assigned), {account.id for account in accounts})
        self.assertNotEqual(assigned["0"].probe_api_key, assigned["1"].probe_api_key)
        self.assertTrue(all(assigned[account.id] == assigned["1"] for account in accounts[1:]))

    def test_drift_then_recovery_changes_only_the_managed_memberships(self):
        settings = CprConfig(base_url="https://example.invalid", admin_api_key="test", probe_prefix="P",
                             target_group_name="T", drift_group_name="D", recovery_group_name="R")
        route = CprRound(settings, "probe", "target", "test", "drift", "P:1", "review")
        account = CprAccount("account", "test@example.com", "normal")
        config = replace(load_config(self.config), backend="app-server", profile=None, max_samples=1,
                         rules=("fingerprint_drift", "upstream_overloaded"))
        prepare_database(config.database)
        detector = Detector()
        groups = ["other", "target", "probe"]

        async def move(account_id, source, destination):
            self.assertEqual(account_id, account.id)
            groups[:] = transferred_group_ids(groups, source, destination)

        def handle(source, probe, settings=config):
            with patch("canary.monitor.run_probe", side_effect=probe if isinstance(probe, Exception) else None,
                       return_value=probe):
                event = asyncio.run(sample_account(settings, detector, None, route=route,
                                                   account=account, source_group_id=source))
            return asyncio.run(route_account_result(route, source, account, event, move, config.database))

        insufficient = ProbeOutput("")
        disabled = handle("target", insufficient, replace(config, rules=()))
        self.assertEqual(disabled.kind, EventType.DRIFT_CONFIRMED)
        self.assertIsNone(disabled.batch.action)
        self.assertIn("target", groups)

        evidence = {"error": {"additionalDetails": "Our servers are currently overloaded"}, "willRetry": True}
        overloaded = ProbeRuleMatch(RuleDecision("upstream_overloaded", "上游服务过载", "move_to_drift"), evidence)
        isolated = handle("target", overloaded)
        self.assertEqual(isolated.kind, EventType.CHECK_FAILED)
        self.assertEqual(groups, ["other", "probe", "drift"])
        self.assertIn("已移至分组 D", format_message(isolated)[1])
        with closing(sqlite3.connect(config.database)) as db:
            rule, attempt, status, attempts = db.execute("""
                SELECT rule_id, attempt_id, status, attempts FROM check_actions
                JOIN checks ON checks.id = check_actions.check_id WHERE checks.id = ?
            """, (isolated.batch.id,)).fetchone()
        [first] = json.loads(attempts)
        self.assertEqual((rule, attempt, status), ("upstream_overloaded", first["id"], "succeeded"))
        self.assertEqual(first["rule_evidence"], evidence)
        for probe in (insufficient, overloaded):
            self.assertEqual(handle("drift", probe).batch.action.status, "skipped")
            self.assertEqual(groups, ["other", "probe", "drift"])

        reference = Path(__file__).resolve().parents[2] / "data/gpt_reference.jsonl"
        with reference.open() as stream:
            rows = (json.loads(line) for line in stream)
            answer = ProbeOutput(next(row["text"] for row in rows if row["source"] == config.model and row["strict_valid"]))
        groups.append("added-since-drift")
        first = handle("drift", answer)
        self.assertEqual(first.kind, EventType.MATCHED)
        self.assertEqual(first.batch.action.action, "move_to_recovery")
        self.assertEqual(groups, ["other", "probe", "added-since-drift", "review"])
        self.assertIsNone(handle("review", ProbeError("network")).batch.action)
        self.assertEqual(handle("review", overloaded).batch.action.action, "move_to_drift")
        self.assertIn("drift", groups)
        self.assertEqual(handle("drift", answer).batch.action.status, "succeeded")
        recovered = handle("review", answer)
        self.assertEqual(recovered.kind, EventType.RECOVERED)
        self.assertEqual(recovered.target_group_name, "T")
        self.assertEqual(groups, ["other", "probe", "added-since-drift", "target"])
        failed = handle("review", answer)
        self.assertEqual(failed.kind, EventType.MATCHED)
        self.assertEqual(failed.batch.action.status, "failed")
        self.assertEqual(handle("target", insufficient).batch.action.status, "succeeded")
        self.assertEqual(groups, ["other", "probe", "added-since-drift", "drift"])

    def test_target_spot_check_and_drift_recovery_use_one_fingerprint_workflow(self):
        config = replace(load_config(self.config), backend="app-server", profile=None, max_samples=3,
                         early_stop_probability=0, rules=("effort_unsupported",))
        settings = CprConfig("https://example.invalid", "admin", "probe", "normal", spot_check_probability=0)
        route = CprRound(settings, "probe", "normal", "key", "trash", "probe:1", "review")
        account = CprAccount("a", "probe@example.com", "normal")
        detector = Detector()
        prepare_database(config.database)
        with (Path(__file__).resolve().parents[2] / "data/gpt_reference.jsonl").open() as stream:
            row = next(r for r in map(json.loads, stream) if r["source"] == config.model and r["strict_valid"])

        def inspect(probe, *, recovery=False, probability=0, expected=config.model, force_full=False):
            active_route = replace(route, config=replace(settings, spot_check_probability=probability))
            with patch("canary.monitor.run_probe", return_value=probe) as run:
                event = asyncio.run(sample_account(replace(config, model=expected), detector, "codex",
                                                   route=active_route, account=account, source_group_id="review" if recovery else "normal",
                                                   force_full=force_full))
            self.assertEqual(run.await_count, 1)
            return event

        archive = config.database.parent / "effort-samples" / f"{config.model}.jsonl"
        self.assertEqual(inspect(ProbeOutput("", True, 2)).kind, EventType.RESPONSIVE)
        self.assertFalse(archive.exists())
        self.assertEqual(inspect(ProbeOutput(row["text"]), probability=1).kind, EventType.MATCHED)
        self.assertEqual(json.loads(archive.read_text())["text"], row["text"])
        self.assertEqual(inspect(ProbeOutput(row["text"]), force_full=True).kind, EventType.MATCHED)
        recovered = inspect(ProbeOutput(row["text"]), recovery=True)
        self.assertEqual(recovered.batch.action.action, "move_to_target")
        self.assertTrue(recovered.batch.score["threshold_confirmed"])
        mismatch = inspect(ProbeOutput(row["text"]), recovery=True, expected="different-model")
        self.assertIsNone(mismatch.batch.action)
        self.assertEqual(mismatch.batch.score["outcome"], "mismatch")

    def test_check_by_email_requires_cpr(self):
        for flag in ("-a", "--account"):
            with self.subTest(flag=flag):
                result = CliRunner().invoke(app, ["check", "-c", str(self.config), flag, "user@example.org"])
                self.assertEqual(result.exit_code, 2)
        self.assertFalse((self.root / "canary.sqlite3").exists())

    def test_cumulative_detection_with_exact_and_regex_matching(self):
        detector = Detector()
        reference = Path(__file__).resolve().parents[2] / "data/gpt_reference.jsonl"
        with reference.open() as stream:
            rows = (json.loads(line) for line in stream)
            samples = [
                {"text": row["text"], "expected_count": row["requested_count"]}
                for row in islice((row for row in rows if row["source"] == "gpt-6.2-sol" and row["strict_valid"]), 4)
            ]
        model = "gpt-6.2-astra"
        config = replace(load_config(self.config), model=model, max_samples=4)
        with self.config.open("a") as stream:
            stream.write(r"accepted_model_pattern = 'gpt-6\.2-(sol|astra)'" + "\n")
        tolerant = replace(load_config(self.config), model="deployment-alias", max_samples=4)
        threshold = detector.score(model, samples[:1])["probability"]

        # Replay recorded samples at the acquisition boundary; scoring, storage,
        # event classification and the check exit code use the normal entry point.
        consumed = 0
        async def replay(*_, count=None):
            nonlocal consumed
            for sample in samples[:count]:
                consumed += 1
                yield sample

        config.workdir.mkdir()
        prepare_database(config.database)
        cases = [
            (config, threshold, 2, "mismatch"), (config, None, 4, "mismatch"),
            (tolerant, threshold, 2, "match"), (tolerant, None, 4, "match"),
        ]
        with patch("canary.monitor.valid_samples", new=replay):
            for settings, cutoff, count, outcome in cases:
                consumed = 0
                code = asyncio.run(check(replace(settings, early_stop_probability=cutoff), detector))
                self.assertEqual(code, 0 if outcome == "match" else 1)
                self.assertEqual(consumed, count)
        with closing(sqlite3.connect(config.database)) as db:
            results = db.execute("SELECT outcome, score FROM checks ORDER BY id").fetchall()
        for (outcome, stored), (settings, _, count, expected) in zip(results, cases, strict=True):
            score = json.loads(stored)
            self.assertEqual(outcome, expected)
            self.assertEqual(score["expected_model"], settings.model)
            self.assertEqual(score["prediction"], "gpt-6.2-sol")
            if expected == "match":
                self.assertEqual(score["reason"], "accepted_model_pattern")
                self.assertEqual(score["accepted_model_pattern"], tolerant.accepted_model_pattern.pattern)
            self.assertEqual(score["sample_count"], count)
            self.assertEqual(score["threshold_confirmed"], count == 2)
            self.assertAlmostEqual(score["probability"], detector.score(model, samples[:count])["probability"])

        incomplete = replace(tolerant, max_samples=5)
        for count in (0, 4):
            with self.subTest(count=count):
                score = asyncio.run(score_samples(incomplete, detector, replay(count=count)))
                self.assertEqual(score["outcome"], "mismatch")
                self.assertEqual(score["reason"], "insufficient_samples")
                self.assertEqual(score["sample_count"], count)
                self.assertEqual(score["max_samples"], 5)
                self.assertFalse(score["threshold_confirmed"])
                if count:
                    scored = detector.score(
                        incomplete.model, samples[:count], accepted_model_pattern=incomplete.accepted_model_pattern,
                    )
                    self.assertEqual(scored["outcome"], "match")
                    self.assertEqual(score["prediction"], scored["prediction"])
                    self.assertEqual(score["probability"], scored["probability"])
                else:
                    self.assertIsNone(score["prediction"])
                    self.assertIsNone(score["probability"])

    def test_truncated_sample_can_qualify_after_a_short_sample(self):
        config = replace(load_config(self.config), profile=None, backend="app-server",
                         max_output_chars_per_sample=1100, early_stop_probability=0.0)
        reference = Path(__file__).resolve().parents[2] / "data/gpt_reference.jsonl"
        with reference.open() as stream:
            rows = (json.loads(line) for line in stream)
            row = next(row for row in rows if row["source"] == config.model and row["strict_valid"])
        detector = Detector()
        numbers = re.sub(r"\d+\Z", "", row["text"][:1100])
        outputs = [ProbeOutput("17, ", True, 1101), ProbeOutput(numbers, True, 1103, timed_out=True)]
        config.workdir.mkdir()
        prepare_database(config.database)
        with patch("canary.monitor.run_probe", side_effect=outputs):
            code = asyncio.run(check(config, detector))
        self.assertIn(code, (0, 1))
        with closing(sqlite3.connect(config.database)) as db:
            [(attempts, score, error)] = db.execute("SELECT attempts, score, error FROM checks").fetchall()
        self.assertIsNone(error)
        short, usable = json.loads(attempts)
        self.assertTrue(short["truncated"] and usable["truncated"])
        self.assertTrue(usable["timed_out"])
        self.assertFalse(short["accepted"])
        self.assertTrue(usable["accepted"])
        self.assertEqual(usable["kept_chars"], len(numbers))
        result = json.loads(score)
        self.assertEqual(result["sample_count"], 1)
        self.assertTrue(result["threshold_confirmed"])

        with patch("canary.monitor.run_probe", return_value=ProbeOutput("", True, 0, timed_out=True)):
            self.assertEqual(asyncio.run(check(replace(config, max_samples=1), detector)), 1)
        with closing(sqlite3.connect(config.database)) as db:
            attempts, score, error = db.execute(
                "SELECT attempts, score, error FROM checks ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertIsNone(error)
        self.assertEqual(len(json.loads(attempts)), 2)
        self.assertEqual(json.loads(score)["reason"], "insufficient_samples")

    def test_notification_config_defaults_and_invalid_subscription(self):
        self.assertEqual(load_config(self.config).notifications, ())
        with self.config.open("a") as stream:
            stream.write('[[notifications]]\ntype = "bark"\ndevice_key = "private-key"\n')
        [channel] = load_config(self.config).notifications
        self.assertEqual(channel.server, "https://api.day.app")
        self.assertEqual(channel.events, {EventType.DRIFT_CONFIRMED, EventType.CHECK_FAILED, EventType.RECOVERED})
        with self.config.open("a") as stream:
            stream.write('events = ["inconclusive"]\n')
        with self.assertRaisesRegex(ConfigError, "notifications #1: events") as error:
            load_config(self.config)
        self.assertNotIn("private-key", str(error.exception))

    def test_history_displays_cpr_email_alongside_direct_checks(self):
        config = load_config(self.config)
        detector = Detector()
        prepare_database(config.database)
        stamp = "2026-12-03T00:00:00+00:00"
        record_check(config, detector, None, stamp, stamp, [], None, "Direct result")
        record_check(config, detector, None, stamp, stamp, [], None, "Missing email", CprAccount("acct-23", None, "normal"))

        runner = CliRunner()
        args = ["history", "-c", str(self.config)]
        account = CprAccount("acct-24", "backup@example.com", "normal")
        messages = []
        handler = logger.add(messages.append, format="{message}")
        try:
            finish_check(config, detector, None, stamp, [], None, "New result", account)
        finally:
            logger.remove(handler)
        self.assertIn("backup@example.com", messages[0])
        self.assertNotIn("acct-24", messages[0])

        history = runner.invoke(app, args, env={"COLUMNS": "120"})
        self.assertEqual(history.exit_code, 0, history.output)
        self.assertIn("Direct result", history.output)
        self.assertIn("Missing email", history.output)
        self.assertIn("邮箱未提供", history.output)
        self.assertIn("New result", history.output)
        self.assertIn("backup@example.com", history.output)
        for internal_label in ("acct-23", "acct-24"):
            self.assertNotIn(internal_label, history.output)
        with closing(sqlite3.connect(config.database)) as db:
            self.assertEqual(
                db.execute("SELECT account_id, account_email FROM checks ORDER BY id").fetchall(),
                [(None, None), ("acct-23", None), ("acct-24", "backup@example.com")],
            )

    def test_run_waits_for_configured_cron_and_skips_slots_during_round(self):
        with self.config.open("a") as stream:
            stream.write('cron = "*/5 8 * * *"\ntimezone = "Asia/Kathmandu"\n')
        config = load_config(self.config)
        current = datetime(2026, 12, 3, 2, 14, 30, tzinfo=UTC)
        expected = [datetime(2026, 12, 3, 2, minute, tzinfo=UTC) for minute in (15, 30)]
        started = []
        suspend = asyncio.sleep

        async def advance(seconds):
            nonlocal current
            self.assertGreater(seconds, 0)
            current += timedelta(seconds=seconds)
            self.assertLessEqual(current, expected[-1])
            await suspend(0)

        async def scheduled_check(*_):
            nonlocal current
            started.append(current)
            if len(started) == 2:
                raise asyncio.CancelledError
            await suspend(0)
            current += timedelta(minutes=13)
            return 2

        with (
            patch("canary.monitor.utc_now", side_effect=lambda: current),
            patch("canary.monitor.asyncio.sleep", new=advance),
            patch("canary.monitor.check", new=scheduled_check),
            self.assertRaises(asyncio.CancelledError),
        ):
            asyncio.run(monitor(config, once=False))
        self.assertEqual(started, expected)

    @unittest.skipUnless(os.name == "posix", "requires POSIX signals")
    def test_run_stops_on_sigterm_while_waiting_for_cron(self):
        canary = Path(executable).with_name("canary")
        args = [str(canary), "run", "--config", str(self.config)]
        log_path = self.root / "logs/canary.log"
        with self.config.open("a") as stream:
            stream.write(f'cron = "{self.future_cron}"\ntimezone = "UTC"\nlog_file = "logs/canary.log"\n')
        with subprocess.Popen(
            args, cwd=self.root, env=self.canary_environment(), stderr=subprocess.PIPE, text=True,
        ) as daemon:
            try:
                deadline = time.monotonic() + 10
                while daemon.poll() is None and time.monotonic() < deadline:
                    if log_path.exists() and "下次巡检" in log_path.read_text():
                        break
                    time.sleep(0.05)
                else:
                    self.fail("Canary did not enter its scheduled wait")
            finally:
                if daemon.poll() is None:
                    daemon.send_signal(signal.SIGTERM)
                try:
                    _, log = daemon.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    daemon.kill()
                    daemon.communicate()
                    raise
        self.assertEqual(daemon.returncode, 0, log)
        file_log = log_path.read_text()
        self.assertNotIn("开始采样", file_log)
        self.assertIn("巡检已停止", file_log)

    @unittest.skipUnless(shutil.which("codex"), "requires the Codex CLI")
    def test_check_posts_result_before_summary_to_subscribed_channels(self):
        with self.capture_notifications() as (base, received):
            with self.config.open("a") as stream:
                stream.write(f'''
cron = "{self.future_cron}"
timezone = "UTC"
[[notifications]]
type = "bark"
server = "{base}"
device_key = "local-device-key"
[[notifications]]
type = "feishu"
webhook = "{base}/subscribed"
secret = "local-signing-key"
[[notifications]]
type = "feishu"
webhook = "{base}/matched-only"
events = ["matched"]
[[notifications]]
type = "feishu"
webhook = "{base}/summary-only"
events = ["round_summary"]
''')
            check = subprocess.run(
                [str(Path(executable).with_name("canary")), "check", "-c", str(self.config)],
                cwd=self.root, env=self.canary_environment(),
                capture_output=True, text=True, timeout=20,
            )

        self.assertEqual(check.returncode, 2, check.stderr)
        self.assertCountEqual([path for path, _, _ in received], ["/push", "/subscribed", "/summary-only"])
        self.assertEqual(received[-1][0], "/summary-only")
        for _, rows, _ in received:
            self.assertEqual(rows, [(1, "error")])
        payloads = {path: payload for path, _, payload in received}
        bark = payloads["/push"]
        feishu = payloads["/subscribed"]
        self.assertEqual(bark["device_key"], "local-device-key")
        self.assertEqual(bark["group"], "Canary")
        title, markdown = self.feishu_card(feishu)
        self.assertEqual(title, "🔴 Canary 巡检失败")
        self.assertIn("- **检查** #1 · ", markdown)
        self.assertEqual(bark["title"], title)
        self.assertEqual(bark["markdown"], markdown)
        key = f"{feishu['timestamp']}\nlocal-signing-key".encode()
        self.assertEqual(feishu["sign"], base64.b64encode(hmac.digest(key, b"", "sha256")).decode())
        summary_title, summary = self.feishu_card(payloads["/summary-only"])
        self.assertEqual(summary_title, "🔴 Canary 巡检总结 · 匹配 0/1")
        self.assertIn("待测账号 1 · 已检查 1 · 跳过 0", summary)
        self.assertIn("故障 1/1", summary)
        self.assertRegex(check.stderr, r"round_summary.*HTTP 503")
        self.assertNotIn("local-device-key", check.stderr)
        self.assertNotIn("local-signing-key", check.stderr)
        with closing(sqlite3.connect(self.root / "canary.sqlite3")) as db:
            [(attempts, error, version, home)] = db.execute(
                "SELECT attempts, error, codex_version, codex_home FROM checks"
            ).fetchall()
        self.assertEqual(len(json.loads(attempts)), 1)
        self.assertIn("approval_policy", error)
        self.assertIn("https://example.invalid/policy", error)
        self.assertIn("codex", version)
        self.assertEqual(home, str(self.root / "home"))

    def test_cpr_preparation_failure_is_reported_as_a_round_error(self):
        with socket.socket() as unavailable, self.capture_notifications() as (base, received):
            # Reserve an unused loopback port without listening on it.
            unavailable.bind(("127.0.0.1", 0))
            cpr_port = unavailable.getsockname()[1]
            with self.config.open("a") as stream:
                stream.write(f'''
timezone = "Asia/Singapore"
[cpr]
base_url = "http://127.0.0.1:{cpr_port}"
admin_api_key = "local-test-key"
probe_prefix = "probe"
target_group_name = "target"
[[notifications]]
type = "feishu"
webhook = "{base}/subscribed"
events = ["check_failed", "round_summary"]
''')
            result = subprocess.run(
                [str(Path(executable).with_name("canary")), "check", "-c", str(self.config)],
                cwd=self.root, env=self.canary_environment(), capture_output=True, text=True, timeout=20,
            )

        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(len(received), 2)
        (failure_title, failure), (summary_title, summary) = (
            self.feishu_card(payload) for _, _, payload in received
        )
        self.assertEqual(failure_title, "🔴 Canary 巡检失败")
        self.assertEqual(summary_title, "🔴 Canary 巡检总结 · 准备失败")
        self.assertIn("- **检查** #1 · ", failure)
        self.assertIn("- **故障详情** 准备 CPR 巡检", failure)
        self.assertIn("+08:00", failure)
        self.assertIn("+08:00", summary)
        self.assertIn("- **待测分组** target", summary)
        self.assertIn("待测账号 未知 · 已检查 0 · 跳过 0", summary)
        self.assertIn("故障 0/0", summary)
        self.assertIn("**轮级故障**\n\n- 准备 CPR 巡检", summary)
        self.assertEqual(received[-1][1], [(1, "error")])
