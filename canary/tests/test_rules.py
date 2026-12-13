import unittest

from canary.rules import CheckScored, CodexError, RuleDecision, evaluate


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
        event = CodexError({"additionalDetails": f"Internal error: {message}. Try again."})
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
                self.assertIsNone(evaluate(enabled, CodexError(error)))

    def test_effort_rule_requires_the_configured_wire_value_and_a_nonretryable_rejection(self):
        enabled = ("effort_unsupported",)
        error = {
            "additionalDetails": "Unsupported value: 'disabled' is not supported with the 'gpt-6.3-astra' model.",
        }
        self.assertEqual(
            evaluate(enabled, CodexError(error, effort="persistent")),
            RuleDecision("effort_unsupported", "上游拒绝 disabled 档位", "move_to_drift"),
        )
        self.assertIsNone(evaluate(enabled, CodexError(error, effort="low")))
        self.assertIsNone(evaluate(enabled, CodexError(error, effort="persistent", will_retry=True)))
        self.assertIsNone(evaluate(enabled, CodexError({"message": "HTTP 400"}, effort="persistent")))
