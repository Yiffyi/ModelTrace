import asyncio
import base64
import hmac
import json
import os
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
from canary.config import ConfigError, load_config
from canary.cpr import CprAccount
from canary.detection import Detector
from canary.events import EventType
from canary.monitor import check, finish_check, monitor, score_samples
from canary.runner import ProbeError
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

    def test_config_resolves_relative_paths_and_rejects_misspelled_settings(self):
        self.assertEqual(load_config(self.config).codex_home, self.root / "home")
        with self.config.open("a") as stream:
            stream.write('time_zone = "UTC"\n')
        with self.assertRaisesRegex(ConfigError, "time_zone"):
            load_config(self.config)

    def test_cumulative_threshold_confirms_mismatch_without_further_sampling(self):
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
        threshold = detector.score(model, samples[:1])["probability"]

        # Replay recorded samples at the acquisition boundary; scoring, storage,
        # event classification and the check exit code use the normal entry point.
        consumed = 0
        async def replay(*_):
            nonlocal consumed
            for sample in samples:
                consumed += 1
                yield sample

        config.workdir.mkdir()
        prepare_database(config.database)
        with patch("canary.monitor.valid_samples", new=replay):
            for cutoff, count in ((threshold, 2), (None, 4)):
                consumed = 0
                self.assertEqual(asyncio.run(check(replace(config, early_stop_probability=cutoff), detector)), 1)
                self.assertEqual(consumed, count)
        with closing(sqlite3.connect(config.database)) as db:
            early, capped = db.execute("SELECT outcome, score FROM checks ORDER BY id").fetchall()
        for (outcome, stored), count in ((early, 2), (capped, 4)):
            score = json.loads(stored)
            self.assertEqual(outcome, "mismatch")
            self.assertEqual(score["sample_count"], count)
            self.assertEqual(score["threshold_confirmed"], count == 2)
            self.assertAlmostEqual(score["probability"], detector.score(model, samples[:count])["probability"])

        with self.assertRaisesRegex(ProbeError, "Only 4 of 5"):
            asyncio.run(score_samples(replace(config, max_samples=5), detector, replay()))

    def test_notification_config_defaults_and_invalid_subscription(self):
        self.assertEqual(load_config(self.config).notifications, ())
        with self.config.open("a") as stream:
            stream.write('[[notifications]]\ntype = "bark"\ndevice_key = "private-key"\n')
        [channel] = load_config(self.config).notifications
        self.assertEqual(channel.server, "https://api.day.app")
        self.assertEqual(channel.events, {EventType.DRIFT_CONFIRMED, EventType.CHECK_FAILED})
        with self.config.open("a") as stream:
            stream.write('events = ["mismatch"]\n')
        with self.assertRaisesRegex(ConfigError, "notifications #1: events") as error:
            load_config(self.config)
        self.assertNotIn("private-key", str(error.exception))

    def test_history_displays_cpr_email_alongside_direct_checks(self):
        config = load_config(self.config)
        detector = Detector()
        prepare_database(config.database)
        stamp = "2026-12-03T00:00:00+00:00"
        record_check(config, detector, None, stamp, stamp, [], None, "Direct result")
        record_check(config, detector, None, stamp, stamp, [], None, "Missing email", CprAccount("acct-23", None))

        runner = CliRunner()
        args = ["history", "-c", str(self.config)]
        account = CprAccount("acct-24", "backup@example.com")
        messages = []
        handler = logger.add(messages.append, format="{message}")
        try:
            asyncio.run(finish_check(config, detector, None, stamp, [], None, "New result", account))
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
        self.assertEqual(feishu["msg_type"], "text")
        self.assertIn("#1", bark["body"])
        self.assertIn(bark["title"], feishu["content"]["text"])
        self.assertIn(bark["body"], feishu["content"]["text"])
        key = f"{feishu['timestamp']}\nlocal-signing-key".encode()
        self.assertEqual(feishu["sign"], base64.b64encode(hmac.digest(key, b"", "sha256")).decode())
        summary = payloads["/summary-only"]["content"]["text"]
        self.assertIn("Canary 巡检总结", summary)
        self.assertIn("待测账号 1 · 已检查 1 · 跳过 0", summary)
        self.assertIn("检查失败 1", summary)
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
probe_group_name = "probe"
target_group_name = "target"
probe_key_name = "probe-key"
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
        failure, summary = (payload["content"]["text"] for _, _, payload in received)
        self.assertIn("检查 #1 · 准备 CPR 巡检", failure)
        self.assertIn("+08:00", failure)
        self.assertIn("+08:00", summary)
        self.assertIn("待测分组 target", summary)
        self.assertIn("待测账号 未知 · 已检查 0 · 跳过 0", summary)
        self.assertIn("检查失败 0", summary)
        self.assertIn("轮级故障 · 准备 CPR 巡检", summary)
        self.assertEqual(received[-1][1], [(1, "error")])
