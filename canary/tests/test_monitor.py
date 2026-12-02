import json
import os
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from sys import executable

from canary.config import ConfigError, load_config


class MonitorTest(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[2] / "tmp"
        scratch.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "home").mkdir()
        self.config = self.root / "canary.toml"
        self.config.write_text(
            'codex_home = "home"\nmodel = "gpt-6.2-sol"\neffort = "high"\n'
            'profile = "invalid-test-profile"\ninterval_seconds = 1\ntimeout_seconds = 10\n'
        )

    def test_config_resolves_relative_paths_and_rejects_misspelled_settings(self):
        self.assertEqual(load_config(self.config).codex_home, self.root / "home")
        with self.config.open("a") as stream:
            stream.write("interval_second = 5\n")
        with self.assertRaisesRegex(ConfigError, "interval_second"):
            load_config(self.config)

    @unittest.skipUnless(shutil.which("codex") and os.name == "posix", "requires the Codex CLI and POSIX signals")
    def test_failed_exec_is_recorded_and_daemon_checks_again(self):
        # An invalid local profile fails inside the real CLI before inference.
        (self.root / "home/invalid-test-profile.config.toml").write_text("approval_policy = 42\n")
        canary = Path(executable).with_name("canary")
        args = [str(canary), "run", "--config", str(self.config)]
        env = {**os.environ, "TMPDIR": str(self.root)}
        db_path = self.root / "canary.sqlite3"
        with subprocess.Popen(args, cwd=self.root, env=env, stderr=subprocess.PIPE, text=True) as daemon:
            try:
                deadline = time.monotonic() + 20
                while daemon.poll() is None and time.monotonic() < deadline:
                    if db_path.exists():
                        with closing(sqlite3.connect(db_path)) as db:
                            if db.execute("SELECT 1 FROM sqlite_master WHERE name='checks'").fetchone():
                                rows = db.execute("SELECT outcome, attempts, error, codex_version, codex_home FROM checks").fetchall()
                                if len(rows) >= 2:
                                    break
                    time.sleep(0.1)
                else:
                    self.fail("Canary did not persist two scheduled checks")
            finally:
                daemon.send_signal(signal.SIGTERM)
                _, log = daemon.communicate(timeout=10)
        self.assertEqual(daemon.returncode, 0, log)
        for outcome, attempts, error, version, home in rows:
            self.assertEqual(outcome, "error")
            self.assertEqual(len(json.loads(attempts)), 1)
            self.assertIn("approval_policy", error)
            self.assertIn("codex", version)
            self.assertEqual(home, str(self.root / "home"))
        history = subprocess.run(
            [str(canary), "history", "-c", str(self.config)], cwd=self.root, env=env,
            check=True, capture_output=True, text=True,
        )
        self.assertIn("error", history.stdout)
