import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from canary.config import ConfigError, load_config


class ConfigTest(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[2] / "tmp"
        scratch.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "canary.toml"

    def load(self, settings=""):
        self.path.write_text('codex_home = "."\nmodel = "test"\neffort = "high"\n' + settings)
        return load_config(self.path)

    def test_schedule_defaults_to_every_six_hours_in_utc(self):
        config = self.load()
        self.assertEqual(config.cron, "0 */6 * * *")
        self.assertEqual(config.timezone, ZoneInfo("UTC"))

    def test_configured_schedule_and_timezone(self):
        for schedule in ("15 9 * * MON-FRI", "0 0 29 2 *", "0 0 31 2 SUN"):
            with self.subTest(schedule=schedule):
                config = self.load(f'cron = "{schedule}"\ntimezone = "Asia/Singapore"\n')
                self.assertEqual(config.cron, schedule)
                self.assertEqual(config.timezone, ZoneInfo("Asia/Singapore"))

    def test_cron_requires_a_five_field_expression_with_a_future_occurrence(self):
        for value in (
            "60", '""', '"@daily"', '"0 0 * * * *"', '"0 0 * * * 0 2030"',
            '"60 0 * * *"', '"0 0 31 2 *"',
        ):
            with self.subTest(value=value), self.assertRaisesRegex(ConfigError, "cron"):
                self.load(f"cron = {value}\n")

    def test_timezone_requires_an_iana_name(self):
        for value in ("8", '"+08:00"', '"Asia/Unknown"', '"/etc/localtime"'):
            with self.subTest(value=value), self.assertRaisesRegex(ConfigError, "timezone"):
                self.load(f"timezone = {value}\n")

    def test_interval_seconds_is_an_unknown_field(self):
        with self.assertRaisesRegex(ConfigError, "unknown configuration fields: 'interval_seconds'"):
            self.load("interval_seconds = 60\n")

    def test_rules_default_to_fingerprint_drift(self):
        self.assertEqual(self.load().rules, ("fingerprint_drift",))
        self.assertEqual(self.load("[rules]\n").rules, ("fingerprint_drift",))

    def test_full_reply_collection_accepts_a_boolean(self):
        self.assertFalse(self.load().keep_full_replies)
        self.assertTrue(self.load("keep_full_replies = true").keep_full_replies)
        with self.assertRaisesRegex(ConfigError, "keep_full_replies"):
            self.load('keep_full_replies = "false"')

    def test_explicit_rules_replace_the_default_in_configured_order(self):
        self.assertEqual(
            self.load('[rules]\nenabled = ["upstream_overloaded"]\n').rules,
            ("upstream_overloaded",),
        )
        self.assertEqual(
            self.load('[rules]\nenabled = ["upstream_overloaded", "fingerprint_drift"]\n').rules,
            ("upstream_overloaded", "fingerprint_drift"),
        )
        self.assertEqual(self.load("[rules]\nenabled = []\n").rules, ())

    def test_invalid_rules_name_the_setting(self):
        for settings, message in (
            ('rules = ["fingerprint_drift"]', "expected a \\[rules\\] table"),
            ('[rules]\nunknown = []', "unknown fields.*unknown"),
            ('[rules]\nenabled = "fingerprint_drift"', "enabled must be an array"),
            ('[rules]\nenabled = [true]', "enabled must be an array"),
            ('[rules]\nenabled = ["unknown"]', "enabled contains unknown rule IDs.*unknown"),
            ('[rules]\nenabled = ["fingerprint_drift", "fingerprint_drift"]', "duplicate rule IDs"),
        ):
            with self.subTest(settings=settings), self.assertRaisesRegex(ConfigError, message):
                self.load(settings)

    def test_sampling_settings_default_to_three_samples_without_early_stop(self):
        config = self.load()
        self.assertEqual(config.max_samples, 3)
        self.assertIsNone(config.early_stop_probability)
        self.assertIsNone(config.accepted_model_pattern)

    def test_sampling_backend_defaults_to_exec(self):
        config = self.load()
        self.assertEqual(config.backend, "exec")
        self.assertIsNone(config.max_output_chars_per_sample)
        self.assertIsNone(config.app_server_trace_dir)
        with self.assertRaisesRegex(ConfigError, "'backend' must be 'exec' or 'app-server'"):
            self.load('backend = "stdio"\n')

    def test_app_server_accepts_an_optional_output_limit(self):
        config = self.load('backend = "app-server"\n')
        self.assertEqual(config.backend, "app-server")
        self.assertIsNone(config.max_output_chars_per_sample)
        config = self.load('backend = "app-server"\nmax_output_chars_per_sample = 1800\n')
        self.assertEqual(config.max_output_chars_per_sample, 1800)

    def test_output_limit_requires_app_server_and_a_positive_integer(self):
        with self.assertRaisesRegex(ConfigError, "max_output_chars_per_sample.*requires backend"):
            self.load("max_output_chars_per_sample = 1800\n")
        for value in ("0", "-1", "1.5", "true", '"1800"'):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(ConfigError, "max_output_chars_per_sample.*positive integer"),
            ):
                self.load(f'backend = "app-server"\nmax_output_chars_per_sample = {value}\n')

    def test_trace_directory_resolves_relative_to_config(self):
        config = self.load('backend = "app-server"\napp_server_trace_dir = "logs/app-server"\n')
        self.assertEqual(config.app_server_trace_dir, self.path.parent / "logs/app-server")

    def test_trace_directory_requires_app_server_and_a_path(self):
        with self.assertRaisesRegex(ConfigError, "app_server_trace_dir.*requires backend"):
            self.load('app_server_trace_dir = "logs/app-server"\n')
        with self.assertRaisesRegex(ConfigError, "app_server_trace_dir.*non-empty string"):
            self.load('backend = "app-server"\napp_server_trace_dir = ""\n')

    def test_profile_uses_exec_backend(self):
        self.assertEqual(self.load('profile = "probe"\n').profile, "probe")
        with self.assertRaisesRegex(ConfigError, "profile.*CODEX_HOME/config.toml"):
            self.load('backend = "app-server"\nprofile = "probe"\n')

    def test_configured_cap_and_threshold(self):
        for value in ("0", "0.25", "1"):
            with self.subTest(value=value):
                config = self.load(f"max_samples = 1\nearly_stop_probability = {value}\n")
                self.assertEqual(config.max_samples, 1)
                self.assertIsInstance(config.early_stop_probability, float)
                self.assertEqual(config.early_stop_probability, float(value))

    def test_max_samples_requires_positive_integer(self):
        for value in ("0", "-1", "1.0", "true"):
            with self.subTest(value=value), self.assertRaisesRegex(ConfigError, "max_samples"):
                self.load(f"max_samples = {value}\n")

    def test_threshold_requires_number_in_unit_interval(self):
        for value in ("-0.01", "1.01", "nan", "inf", "true", '"0.5"'):
            with self.subTest(value=value), self.assertRaisesRegex(ConfigError, "early_stop_probability"):
                self.load(f"early_stop_probability = {value}\n")

    def test_accepted_model_pattern_accepts_toml_literal_regex(self):
        pattern = r"gpt-6\.2-(sol|astra)"
        config = self.load(f"accepted_model_pattern = '{pattern}'\n")
        self.assertIsNotNone(config.accepted_model_pattern.fullmatch("gpt-6.2-astra"))

    def test_invalid_accepted_model_pattern_names_the_setting(self):
        for value in ("true", '""', '"  "', '"["', '"a{99999999999999999999}"'):
            with self.subTest(value=value), self.assertRaisesRegex(ConfigError, "accepted_model_pattern"):
                self.load(f"accepted_model_pattern = {value}\n")
