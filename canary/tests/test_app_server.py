import asyncio
import json
import unittest

from canary.app_server import _Connection, _run_turn
from canary.probe import ProbeError, ProbeOutput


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
    async def replay(self, events, cap):
        stdout = asyncio.StreamReader()
        for packet in events:
            stdout.feed_data((json.dumps(packet) + "\n").encode())
        stdout.feed_eof()
        stdin = _Stdin()
        output = await _run_turn(_Connection(stdout, stdin), "probe-thread", "probe prompt", "model", "low", cap)
        return output, stdin.packets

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
