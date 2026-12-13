import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from canary.probe import InvalidSample, ProbeError, ProbeOutput, ProbeRuleMatch
from canary.runner import _probe_output, run_probe


TURN_START = (
    {"type": "thread.started", "thread_id": "probe"},
    {"type": "turn.started"},
)


def jsonl(*events):
    return "".join(json.dumps(event) + "\n" for event in events).encode()


class ProbeResultTest(unittest.TestCase):
    def test_exec_uses_the_terminal_rejection_message_for_effort_rules(self):
        message = "Bad request (Unsupported value: 'disabled' is not supported with the 'gpt-6.3-astra' model.)"
        with self.assertRaises(ProbeRuleMatch) as raised:
            _probe_output(
                jsonl(*TURN_START, {"type": "turn.failed", "error": {"message": message}}), b"", 1,
                effort="persistent", rules=("effort_unsupported",),
            )
        self.assertEqual(raised.exception.decision.rule_id, "effort_unsupported")

    def test_tool_event_requires_a_successful_turn_to_be_retryable(self):
        events = [
            *TURN_START,
            {"type": "item.completed", "item": {"type": "command_execution"}},
        ]
        scenarios = (
            ({"type": "turn.completed"}, 0, InvalidSample, "Codex emitted a tool"),
            ({"type": "turn.completed"}, 1, ProbeError, "Codex exited with status 1"),
            ({"type": "turn.failed", "error": {"message": "execution failed"}}, 1, ProbeError, "Codex turn failed"),
        )
        for terminal, status, error, detail in scenarios:
            for timed_out in (False, True):
                with self.subTest(terminal=terminal, status=status, timed_out=timed_out):
                    with self.assertRaisesRegex(error, detail):
                        _probe_output(jsonl(*events, terminal), b"", status, timed_out=timed_out)

    def test_timeout_without_final_returns_empty_sample(self):
        stdout = jsonl(
            *TURN_START,
            {"type": "item.completed", "item": {"type": "agent_message", "phase": "commentary", "text": "10,20"}},
            {"type": "error", "message": "Reconnecting"},
        )

        self.assertEqual(_probe_output(stdout, b"", 0, timed_out=True),
                         ProbeOutput("", truncated=True, received_chars=5, timed_out=True))

    def test_timeout_still_rejects_a_malformed_complete_line(self):
        with self.assertRaisesRegex(ProbeError, "Invalid Codex JSONL on line 3"):
            _probe_output(jsonl(*TURN_START) + b'{"type":\n', b"", 0, timed_out=True)


@unittest.skipUnless(os.name == "posix", "requires a local Codex executable script")
class ExecTimeoutTest(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_keeps_complete_final_text(self):
        stdout = jsonl(
            *TURN_START,
            {"type": "item.completed", "item": {"type": "reasoning", "text": "100,200,300"}},
            {"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": "731,25"}},
            {"type": "item.completed", "item": {"type": "agent_message", "phase": "commentary", "text": "96"}},
        ) + b'{"type":"item.completed","item":{"type":"agent_message","text":"733'
        scratch = Path(__file__).resolve().parents[2] / "tmp"
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as directory:
            root = Path(directory)
            child = root / "codex"
            child.write_text(
                f"#!{sys.executable}\n"
                "import sys\n"
                "import time\n"
                "sys.stdin.buffer.read()\n"
                f"sys.stdout.buffer.write({stdout!r})\n"
                "sys.stdout.buffer.flush()\n"
                "time.sleep(60)\n",
                encoding="utf-8",
            )
            child.chmod(0o700)
            with patch.dict(os.environ, {"PATH": str(root)}):
                output = await run_probe(
                    "challenge", codex_home=root, cwd=root, model="local-test-model", effort="low",
                    profile=None, timeout_seconds=1,
                )

        self.assertEqual(output, ProbeOutput("731,25", truncated=True, received_chars=8, timed_out=True))
