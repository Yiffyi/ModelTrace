import asyncio
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch

from canary.app_server import APP_SERVER_TMP_ROOT, _Connection, _Output, _run_turn, run_app_server
from canary.probe import ProbeError, ProbeOutput, ProbeRuleMatch


def event(method, **params):
    return {"method": method, "params": {"threadId": "probe-thread", "turnId": "probe-turn", **params}}


def agent_message(item_id, phase, **fields):
    return {"id": item_id, "type": "agentMessage", "phase": phase, **fields}


class _Stdin:
    def __init__(self):
        self.packets = []

    def write(self, packet):
        self.packets.append(json.loads(packet))

    async def drain(self):
        pass


class AppServerProtocolTest(unittest.IsolatedAsyncioTestCase):
    async def replay(self, events, cap, *, effort="low", rules=(), stop_on_output=False):
        stdout = asyncio.StreamReader()
        for packet in events:
            stdout.feed_data((json.dumps(packet) + "\n").encode())
        stdout.feed_eof()
        stdin = _Stdin()
        output = await _run_turn(
            _Connection(stdout, stdin), "probe-thread", "probe prompt", "model", effort, _Output(cap), rules,
            stop_on_output=stop_on_output,
        )
        return output, stdin.packets

    async def test_first_output_ignores_reasoning_and_discards_the_first_visible_text(self):
        output, requests = await self.replay([
            event("turn/started", turn={"id": "probe-turn"}),
            event("item/reasoning/textDelta", itemId="reason", delta="not visible"),
            event("item/started", item=agent_message("answer", "final_answer")),
            event("item/agentMessage/delta", itemId="answer", delta=" "),
            event("item/agentMessage/delta", itemId="answer", delta="31,"),
        ], cap=None, stop_on_output=True)

        self.assertEqual(output, ProbeOutput("", truncated=True, received_chars=4))
        self.assertEqual([p["method"] for p in requests], ["turn/start", "turn/interrupt"])

    async def test_first_output_mode_rejects_a_whitespace_only_turn(self):
        with self.assertRaisesRegex(ProbeError, "did not return visible output"):
            await self.replay([
                event("turn/started", turn={"id": "probe-turn"}),
                event("item/completed", item=agent_message("answer", "final_answer", text=" \n")),
                event("turn/completed", turn={"id": "probe-turn", "status": "completed"}),
            ], cap=None, stop_on_output=True)

    async def test_effort_rejection_uses_terminal_error_details(self):
        error = {
            "message": "Bad request",
            "additionalDetails": "Unsupported value: 'disabled' is not supported with the 'gpt-6.3-astra' model.",
        }
        with self.assertRaises(ProbeRuleMatch) as raised:
            await self.replay([
                event("turn/started", turn={"id": "probe-turn"}),
                event("turn/completed", turn={"id": "probe-turn", "status": "failed", "error": error}),
            ], cap=None, effort="persistent", rules=("effort_unsupported",))

        self.assertEqual(raised.exception.decision.rule_id, "effort_unsupported")
        self.assertEqual(raised.exception.evidence["error"], error)

    async def test_interrupted_turn_keeps_only_complete_final_answer_numbers(self):
        output, requests = await self.replay([
            # The started notification can arrive before the start reply.
            event("turn/started", turn={"id": "probe-turn"}),
            {"id": 3, "result": {"turn": {"id": "probe-turn"}}},
            event("item/started", item=agent_message("comment", "commentary")),
            event("item/agentMessage/delta", itemId="comment", delta="42"),
            event("item/completed", item=agent_message("comment", "commentary", text="42")),
            event("item/reasoning/textDelta", itemId="reason", delta="not visible"),
            event("item/agentMessage/delta", threadId="other", itemId="other", delta="100"),
            event("item/started", item=agent_message("answer", "final_answer")),
            event("item/agentMessage/delta", itemId="answer", delta="31, 29"),
            event("item/agentMessage/delta", itemId="answer", delta="5, 1"),
            {"id": 4, "result": {}},
            event("item/completed", item=agent_message("answer", "final_answer", text="")),
            event("turn/completed", turn={"id": "probe-turn", "status": "interrupted"}),
        ], cap=8)

        self.assertEqual(output, ProbeOutput("31, ", truncated=True, received_chars=12))
        self.assertEqual([p["method"] for p in requests], ["turn/start", "turn/interrupt"])
        self.assertEqual(requests[1]["params"], {"threadId": "probe-thread", "turnId": "probe-turn"})

    async def test_completion_race_preserves_whole_final_message_at_exact_cap(self):
        output, _ = await self.replay([
            event("turn/started", turn={"id": "probe-turn"}),
            event("item/completed", item=agent_message("answer", "final_answer", text="21,9")),
            {"id": 4, "error": {"code": -32600, "message": "turn already completed"}},
            event("turn/completed", turn={"id": "probe-turn", "status": "completed"}),
        ], cap=4)

        self.assertEqual(output, ProbeOutput("21,9", received_chars=4))

    async def test_commentary_only_at_cap_is_a_truncated_empty_sample(self):
        output, _ = await self.replay([
            event("turn/started", turn={"id": "probe-turn"}),
            event("item/completed", item=agent_message("comment", "commentary", text="abcd")),
            event("turn/completed", turn={"id": "probe-turn", "status": "completed"}),
        ], cap=4)

        self.assertEqual(output, ProbeOutput("", truncated=True, received_chars=4))

    async def test_failed_turn_after_tool_item_remains_an_execution_error(self):
        with self.assertRaisesRegex(ProbeError, "turn failed.*upstream disconnected") as raised:
            await self.replay([
                event("turn/started", turn={"id": "probe-turn"}),
                event("item/started", item={"id": "tool", "type": "commandExecution"}),
                event("turn/completed", turn={
                    "id": "probe-turn", "status": "failed", "error": {"message": "upstream disconnected"},
                }),
            ], cap=20)
        self.assertIs(type(raised.exception), ProbeError)


class AppServerProcessTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[2] / "tmp"
        scratch.mkdir(exist_ok=True)
        directory = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.enterContext(patch("canary.app_server.APP_SERVER_TMP_ROOT", self.root))
        self.trace_dir = self.root / "traces" / "probe"

    async def run_child(self, script, *args, timeout_seconds=10, rules=(), keep_full_reply=False, cap=None):
        return await run_app_server(
            command=[sys.executable, "-c", dedent(script), str(self.root), *args], env=os.environ.copy(),
            prompt="挑战内容", model="local-test-model", effort="low", provider_name=None,
            max_output_chars=cap, timeout_seconds=timeout_seconds, trace_dir=self.trace_dir, rules=rules,
            keep_full_reply=keep_full_reply,
        )

    def read_trace(self):
        return {path.name: path.read_bytes() for path in self.trace_dir.iterdir()}

    async def test_trace_keeps_bytes_on_protocol_failure(self):
        with self.assertRaisesRegex(ProbeError, "Invalid Codex app-server JSONL"):
            await self.run_child(r"""
                import sys
                from pathlib import Path

                root = Path(sys.argv[1])
                (root / "cwd").write_text(str(Path.cwd()), encoding="utf-8")
                (root / "received").write_bytes(sys.stdin.buffer.readline())
                sys.stderr.buffer.write(b"diagnostics\xff\r\n" * 1000)
                sys.stderr.buffer.flush()
                sys.stdout.buffer.write(b" \tinvalid JSON \xff\r\ntrailing stdout without newline")
                sys.stdout.buffer.flush()
            """)

        streams = self.read_trace()
        self.assertEqual(streams, {
            "stdin": (self.root / "received").read_bytes(),
            "stdout": b" \tinvalid JSON \xff\r\ntrailing stdout without newline",
            "stderr": b"diagnostics\xff\r\n" * 1000,
        })
        self.assertEqual(json.loads(streams["stdin"])["method"], "initialize")
        self.assertFalse(Path((self.root / "cwd").read_text(encoding="utf-8")).exists())
        if os.name == "posix":
            for name in streams:
                with self.subTest(stream=name):
                    self.assertEqual(stat.S_IMODE((self.trace_dir / name).stat().st_mode), 0o600)

    async def run_turn(self, events, *, timeout_seconds=10, rules=(), stderr="", environments=(),
                       keep_full_reply=False, cap=None):
        return await self.run_child(r"""
            import json
            import sys
            from pathlib import Path

            root = Path(sys.argv[1])
            cwd = Path.cwd()
            (root / "cwd").write_text(str(cwd), encoding="utf-8")
            (root / "initial-entries").write_text(json.dumps(list(map(str, cwd.iterdir()))), encoding="utf-8")

            def send(message):
                line = json.dumps(message).encode() + b"  \r\n"
                with (root / "sent").open("ab") as sent:
                    sent.write(line)
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()

            with (root / "received").open("wb") as received:
                for line in sys.stdin.buffer:
                    received.write(line)
                    request = json.loads(line)
                    if request["method"] == "initialize":
                        send({"id": request["id"], "result": {}})
                    elif request["method"] == "thread/start":
                        send({"id": request["id"], "result": {"thread": {
                            "id": "probe-thread", "environments": json.loads(sys.argv[4]),
                        }}})
                    elif request["method"] == "turn/start":
                        send({"id": request["id"], "result": {"turn": {"id": "probe-turn"}}})
                        sys.stderr.write(sys.argv[3])
                        sys.stderr.flush()
                        for packet in json.loads(sys.argv[2]):
                            send(packet)
            send({"method": "late/notification"})
        """, json.dumps(events), stderr, json.dumps(environments), timeout_seconds=timeout_seconds, rules=rules,
            keep_full_reply=keep_full_reply, cap=cap)

    async def test_rule_match_stops_at_the_first_overload_retry_for_the_active_turn(self):
        error = {
            "message": "Reconnecting... 1/5",
            "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": None}},
            "additionalDetails": "stream disconnected before completion: Our servers are currently overloaded. "
                                 "Please try again later.",
            "misalignment": None,
        }
        with self.assertRaises(ProbeRuleMatch) as raised:
            await self.run_turn([
                event("error", error=error, threadId="other-thread", willRetry=False),
                event("error", error=error, turnId="other-turn", willRetry=False),
                event("error", error=error, willRetry=True),
            ], rules=("upstream_overloaded",), stderr="diagnostics")

        self.assertEqual(raised.exception.decision.rule_id, "upstream_overloaded")
        self.assertEqual(raised.exception.evidence, {"error": error, "willRetry": True})
        self.assertEqual(self.read_trace()["stderr"], b"diagnostics")

    async def test_trace_includes_stdout_drained_after_turn_completion(self):
        output = await self.run_turn([
            event("item/completed", item=agent_message("answer", "final_answer", text="31, 42")),
            event("turn/completed", turn={"id": "probe-turn", "status": "completed"}),
        ])

        self.assertEqual(output.text, "31, 42")
        streams = self.read_trace()
        self.assertEqual(streams["stdin"], (self.root / "received").read_bytes())
        self.assertEqual(streams["stdout"], (self.root / "sent").read_bytes())
        self.assertIn(b"late/notification", streams["stdout"])
        self.assertEqual(streams["stderr"], b"")
        cwd = Path((self.root / "cwd").read_text(encoding="utf-8"))
        requests = {packet["method"]: packet["params"] for packet in map(json.loads, streams["stdin"].splitlines())}
        self.assertEqual(APP_SERVER_TMP_ROOT, Path("/tmp"))
        self.assertEqual(cwd.parent, self.root.resolve())
        self.assertNotIn("canary-", cwd.name)
        self.assertEqual(json.loads((self.root / "initial-entries").read_text(encoding="utf-8")), [])
        self.assertFalse(cwd.exists())
        self.assertEqual(requests["initialize"]["capabilities"], {"experimentalApi": True})
        client_info = requests["initialize"]["clientInfo"]
        self.assertRegex(client_info["name"], r"\A[0-9a-f]+\Z")
        self.assertRegex(client_info["version"], r"\A[0-9]+\.[0-9]+\.[0-9]+\Z")
        self.assertEqual(Path(requests["thread/start"]["cwd"]).resolve(), cwd)
        self.assertEqual(requests["thread/start"]["environments"], [])

    async def test_unverified_thread_environment_prevents_the_turn(self):
        with self.assertRaisesRegex(ProbeError, "empty thread environment list"):
            await self.run_turn([], environments=[{"environmentId": "local"}])

        requests = [json.loads(line)["method"] for line in self.read_trace()["stdin"].splitlines()]
        self.assertEqual(requests, ["initialize", "initialized", "thread/start"])

    async def test_cancelled_probe_removes_its_working_directory(self):
        cwd_file = self.root / "cwd"
        task = asyncio.create_task(self.run_child("""
            import sys
            from pathlib import Path

            Path(sys.argv[1], "cwd").write_text(str(Path.cwd()), encoding="utf-8")
            sys.stdin.buffer.read()
        """))
        try:
            async with asyncio.timeout(5):
                while not cwd_file.exists() or cwd_file.stat().st_size == 0:
                    await asyncio.sleep(0.01)
            cwd = Path(cwd_file.read_text(encoding="utf-8"))
            self.assertTrue(cwd.is_dir())
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertFalse(cwd.exists())

    async def test_timeout_keeps_only_complete_numbers_from_an_unfinished_final_item(self):
        output = await self.run_turn([
            event("item/started", item=agent_message("answer", "final_answer")),
            event("item/agentMessage/delta", itemId="answer", delta="31, 42"),
        ], timeout_seconds=1)

        self.assertEqual(output, ProbeOutput("31, ", truncated=True, received_chars=6, timed_out=True))

    async def test_timeout_keeps_the_trailing_number_from_a_completed_final_item(self):
        output = await self.run_turn([
            event("item/completed", item=agent_message("answer", "final_answer", text="31, 42")),
        ], timeout_seconds=1)

        self.assertEqual(output, ProbeOutput("31, 42", truncated=True, received_chars=6, timed_out=True))

    async def test_collect_timeout_keeps_the_unmodified_prefix_beyond_the_normal_output_cap(self):
        output = await self.run_turn([
            event("item/started", item=agent_message("answer", "final_answer")),
            event("item/agentMessage/delta", itemId="answer", delta="31, 42"),
        ], timeout_seconds=1, keep_full_reply=True, cap=4)

        self.assertEqual(output, ProbeOutput("31, 42", truncated=True, received_chars=6, timed_out=True))

    async def test_timeout_before_receiving_a_reply_returns_an_empty_sample(self):
        output = await self.run_child("""
            import sys

            sys.stdin.buffer.read()
        """, timeout_seconds=1)

        self.assertEqual(output, ProbeOutput("", truncated=True, received_chars=0, timed_out=True))

    async def test_trace_preserves_frame_rejected_by_the_read_limit(self):
        with self.assertRaisesRegex(ProbeError, "JSONL message exceeds the read limit"):
            await self.run_child("""
                import sys

                sys.stdin.buffer.readline()
                sys.stdout.buffer.write(b"x" * (2**22 + 1))
                sys.stdout.buffer.flush()
                sys.stdin.buffer.read()
            """)
        self.assertEqual(self.read_trace()["stdout"], b"x" * (2**22 + 1))
