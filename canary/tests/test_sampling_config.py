import tempfile
import unittest
from pathlib import Path

from canary.config import ConfigError, load_config


class SamplingConfigTest(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[2] / "tmp"
        scratch.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "canary.toml"

    def load(self, settings=""):
        self.path.write_text('codex_home = "."\nmodel = "test"\neffort = "high"\n' + settings)
        return load_config(self.path)

    def test_sampling_settings_default_to_three_samples_without_early_stop(self):
        config = self.load()
        self.assertEqual(config.max_samples, 3)
        self.assertIsNone(config.early_stop_probability)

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
