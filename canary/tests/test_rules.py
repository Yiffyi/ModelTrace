import unittest

from canary.rules import AppServerError, CheckScored, RuleDecision, evaluate


class RuleTest(unittest.TestCase):
    def test_fingerprint_rule_matches_a_scored_mismatch_if_enabled(self):
        enabled = ("fingerprint_drift",)
        self.assertEqual(
            evaluate(enabled, CheckScored({"outcome": "mismatch"})),
            RuleDecision("fingerprint_drift", "指纹漂移", "move_to_drift"),
        )
        self.assertIsNone(evaluate(enabled, CheckScored({"outcome": "match"})))
        self.assertIsNone(evaluate((), CheckScored({"outcome": "mismatch"})))

    def test_overload_rule_matches_the_literal_in_additional_details(self):
        enabled = ("fingerprint_drift", "upstream_overloaded")
        message = "Our servers are currently overloaded"
        event = AppServerError({"additionalDetails": f"Internal error: {message}. Try again."})
        self.assertEqual(
            evaluate(enabled, event),
            RuleDecision("upstream_overloaded", "上游服务过载", "move_to_drift"),
        )
        self.assertIsNone(evaluate(("fingerprint_drift",), event))
        for error in (
            {"message": message},
            {"additionalDetails": [message]},
            {"additionalDetails": message.lower()},
        ):
            with self.subTest(error=error):
                self.assertIsNone(evaluate(enabled, AppServerError(error)))
