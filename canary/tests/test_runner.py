import json
import unittest

from canary.probe import InvalidSample, ProbeError
from canary.runner import _final_message


class ProbeResultTest(unittest.TestCase):
    def test_tool_event_requires_a_successful_turn_to_be_retryable(self):
        events = [
            {"type": "thread.started", "thread_id": "probe"},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "command_execution"}},
        ]
        scenarios = (
            ({"type": "turn.completed"}, 0, InvalidSample, "Codex emitted a tool"),
            ({"type": "turn.completed"}, 1, ProbeError, "Codex exited with status 1"),
            ({"type": "turn.failed", "error": {"message": "execution failed"}}, 1, ProbeError, "Codex turn failed"),
        )
        for terminal, status, error, detail in scenarios:
            with self.subTest(terminal=terminal, status=status):
                stdout = "\n".join(json.dumps(event) for event in [*events, terminal]).encode()
                with self.assertRaisesRegex(error, detail):
                    _final_message(stdout, b"", status)
