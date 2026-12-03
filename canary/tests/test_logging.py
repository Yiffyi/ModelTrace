import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from sys import executable

from canary.config import ConfigError, load_config


class LoggingTest(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[2] / "tmp"
        scratch.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / "canary.toml"

    def configure(self, settings=""):
        self.config.write_text('codex_home = "."\nmodel = "test"\neffort = "high"\n' + settings)

    def invoke(self, command, *, force_color=""):
        return subprocess.run(
            [str(Path(executable).with_name("canary")), command, "-c", str(self.config)],
            cwd=self.root.parent,
            env={**os.environ, "FORCE_COLOR": force_color, "NO_COLOR": ""},
            capture_output=True, text=True, timeout=10,
        )

    def test_log_file_is_optional_and_requires_a_path_string(self):
        self.configure()
        self.assertIsNone(load_config(self.config).log_file)
        for value in ("42", '""'):
            with self.subTest(value=value), self.assertRaisesRegex(ConfigError, "log_file"):
                self.configure(f"log_file = {value}\n")
                load_config(self.config)

    def test_check_and_history_append_plain_logs_with_optional_console_color(self):
        self.configure('log_file = "logs/canary{test}.log"\nworkdir = "occupied"\ndatabase = "occupied"\n')
        (self.root / "occupied").write_text("not a directory or database")
        log_file = self.root / "logs/canary{test}.log"
        log_file.parent.mkdir()
        log_file.write_text("previous run\n")

        check = self.invoke("check")
        self.assertEqual(check.returncode, 2, check.stderr)
        self.assertEqual(check.stdout, "")
        self.assertIn(" | ERROR    | canary.cli:", check.stderr)
        self.assertIn("occupied", check.stderr)
        self.assertNotIn("\x1b", check.stderr)

        history = self.invoke("history", force_color="1")
        self.assertEqual(history.returncode, 2, history.stderr)
        self.assertEqual(history.stdout, "")
        self.assertIn("\x1b[", history.stderr)

        log = log_file.read_text()
        self.assertTrue(log.startswith("previous run\n" + check.stderr))
        self.assertIn("file is not a database", log)
        self.assertNotIn("\x1b", log)
