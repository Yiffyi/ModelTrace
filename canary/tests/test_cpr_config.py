import tempfile
import unittest
from pathlib import Path

from canary.config import ConfigError, load_config
from canary.cpr import CprError, resolve_name


CPR_SETTINGS = """[cpr]
base_url = "https://cpr.example/gateway/"
admin_api_key = "admin-test-key"
probe_prefix = "Canary 巡检"
target_group_name = "Target Accounts"
"""


class CprNameLookupTest(unittest.TestCase):
    def test_name_must_match_exactly_one_record(self):
        records = [
            {"name": "Probe backup", "id": "backup"},
            {"name": "probe", "id": "lowercase"},
            {"name": "Probe", "id": "current"},
        ]
        self.assertEqual(resolve_name(records, "Probe", "分组")["id"], "current")
        with self.assertRaisesRegex(CprError, "找不到"):
            resolve_name(records, "Pro", "分组")
        records.append({"name": "Probe", "id": "second"})
        with self.assertRaisesRegex(CprError, "同名"):
            resolve_name(records, "Probe", "分组")


class CprConfigTest(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[2] / "tmp"
        scratch.mkdir(exist_ok=True)
        directory = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "canary.toml"

    def load(self, settings=""):
        self.path.write_text('codex_home = "."\nmodel = "test"\neffort = "high"\n' + settings)
        return load_config(self.path)

    def test_cpr_is_optional_and_loads_all_fields(self):
        self.assertIsNone(self.load().cpr)
        cpr = self.load(CPR_SETTINGS).cpr
        self.assertEqual(cpr.base_url, "https://cpr.example/gateway")
        self.assertEqual(cpr.admin_api_key, "admin-test-key")
        self.assertEqual(cpr.probe_prefix, "Canary 巡检")
        self.assertEqual(cpr.target_group_name, "Target Accounts")
        self.assertIsNone(cpr.drift_group_name)
        self.assertEqual(cpr.provider_name, "canary_cpr")
        self.assertEqual(cpr.workers, 1)
        self.assertEqual(cpr.timeout_seconds, 10)
        self.assertEqual(cpr.max_retries, 2)
        self.assertEqual(cpr.retry_delay_seconds, 1)
        self.assertEqual(cpr.spot_check_probability, 1)
        self.assertNotIn(cpr.admin_api_key, repr(cpr))

    def test_cpr_retry_settings_allow_fractional_durations_and_zero_retries(self):
        cpr = self.load(CPR_SETTINGS + "timeout_seconds = 2.5\nmax_retries = 0\nretry_delay_seconds = 0.25\n").cpr
        self.assertEqual(cpr.timeout_seconds, 2.5)
        self.assertEqual(cpr.max_retries, 0)
        self.assertEqual(cpr.retry_delay_seconds, 0.25)
        self.assertEqual(self.load(CPR_SETTINGS + "retry_delay_seconds = 0\n").cpr.retry_delay_seconds, 0)

    def test_substituting_quick_checks_requires_app_server(self):
        settings = CPR_SETTINGS + "spot_check_probability = 0.25\n"
        with self.assertRaisesRegex(ConfigError, "spot_check_probability.*requires backend"):
            self.load(settings)
        for probability in ("0", "0.25", "1"):
            with self.subTest(probability=probability):
                app_server = 'backend = "app-server"\n' + CPR_SETTINGS
                config = self.load(app_server + f"spot_check_probability = {probability}")
                self.assertEqual(config.cpr.spot_check_probability, float(probability))

    def test_cpr_names_use_worker_numbers_with_the_configured_prefix(self):
        cpr = self.load(CPR_SETTINGS + 'workers = 12\ndrift_group_name = "Canary 巡检:13"\nrecovery_group_name = "R"\n').cpr
        self.assertEqual(cpr.workers, 12)
        self.assertEqual(cpr.probe_name(1), "Canary 巡检:1")
        self.assertEqual(cpr.probe_name(12), "Canary 巡检:12")

    def test_cpr_provider_name_preserves_toml_value(self):
        provider_name = 'Canary-CPR 中文.example="probe"'
        cpr = self.load(CPR_SETTINGS + f"provider_name = '{provider_name}'\n").cpr
        self.assertEqual(cpr.provider_name, provider_name)

    def test_cpr_drift_group_uses_configured_name(self):
        cpr = self.load(CPR_SETTINGS + 'drift_group_name = "Canary 漂移"\nrecovery_group_name = "复核"\n').cpr
        self.assertEqual(cpr.drift_group_name, "Canary 漂移")
        self.assertEqual(cpr.recovery_group_name, "复核")

    def test_invalid_cpr_reports_field_without_secrets(self):
        for settings, field in (
            ('cpr = "invalid"\n', "cpr"),
            (CPR_SETTINGS.replace("probe_prefix", "probe_key_id"), "missing required fields: probe_prefix"),
            (CPR_SETTINGS.replace('"admin-test-key"', '"密钥"'), "admin_api_key"),
            (CPR_SETTINGS.replace('"admin-test-key"', '"admin key"'), "admin_api_key"),
            (CPR_SETTINGS.replace('"Canary 巡检"', "1"), "probe_prefix"),
            (CPR_SETTINGS.replace('"Canary 巡检"', '" Canary 巡检"'), "probe_prefix"),
            (CPR_SETTINGS.replace('"Target Accounts"', '" "'), "target_group_name"),
            (CPR_SETTINGS.replace('"Target Accounts"', '"Canary 巡检:1"'), "target_group_name conflicts"),
            (CPR_SETTINGS + 'drift_group_name = ""\n', "drift_group_name"),
            (CPR_SETTINGS + 'drift_group_name = "D"\n', "recovery_group_name"),
            (CPR_SETTINGS + 'recovery_group_name = "R"\n', "drift_group_name"),
            (CPR_SETTINGS + 'drift_group_name = "D"\nrecovery_group_name = "D"\n', "must be different"),
            (CPR_SETTINGS + 'workers = 12\ndrift_group_name = "Canary 巡检:12"\n', "drift_group_name conflicts"),
            (CPR_SETTINGS + 'drift_group_name = "Target Accounts"\n', "must be different"),
            (CPR_SETTINGS.replace("/gateway/", "/gateway/v1/"), "base_url"),
            (CPR_SETTINGS.replace("/gateway/", "/gateway/?key=admin-test-key"), "base_url"),
            (CPR_SETTINGS + 'provider_name = " "\n', "provider_name"),
            (CPR_SETTINGS + 'provider_name = "probe\\nclient"\n', "provider_name"),
            (CPR_SETTINGS + 'probe_api_key = "probe-test-key"\n', "unknown field"),
            (CPR_SETTINGS + 'probe_group_name = "old-group"\n', "unknown field"),
            (CPR_SETTINGS + 'probe_key_name = "old-key"\n', "unknown field"),
            (CPR_SETTINGS + 'workers = 0\n', "workers must be a positive integer"),
            (CPR_SETTINGS + 'workers = true\n', "workers must be a positive integer"),
            (CPR_SETTINGS + 'workers = 1.5\n', "workers must be a positive integer"),
            (CPR_SETTINGS + 'timeout_seconds = 0\n', "timeout_seconds"),
            (CPR_SETTINGS + 'timeout_seconds = true\n', "timeout_seconds"),
            (CPR_SETTINGS + 'timeout_seconds = nan\n', "timeout_seconds"),
            (CPR_SETTINGS + 'max_retries = -1\n', "max_retries"),
            (CPR_SETTINGS + 'max_retries = false\n', "max_retries"),
            (CPR_SETTINGS + 'max_retries = 2.0\n', "max_retries"),
            (CPR_SETTINGS + 'retry_delay_seconds = -0.5\n', "retry_delay_seconds"),
            (CPR_SETTINGS + 'retry_delay_seconds = false\n', "retry_delay_seconds"),
            (CPR_SETTINGS + 'retry_delay_seconds = inf\n', "retry_delay_seconds"),
            (CPR_SETTINGS + 'spot_check_probability = -0.01\n', "spot_check_probability"),
            (CPR_SETTINGS + 'spot_check_probability = 1.01\n', "spot_check_probability"),
            (CPR_SETTINGS + 'spot_check_probability = true\n', "spot_check_probability"),
            (CPR_SETTINGS + 'spot_check_probability = nan\n', "spot_check_probability"),
        ):
            with self.subTest(settings=settings):
                with self.assertRaisesRegex(ConfigError, field) as error:
                    self.load(settings)
                self.assertNotIn("admin-test-key", str(error.exception))
                self.assertNotIn("probe-test-key", str(error.exception))
