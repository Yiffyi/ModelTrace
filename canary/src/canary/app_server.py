import asyncio
import json
import os
import re
import secrets
import signal
import tempfile
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .app_server_trace import RecordIO, open_trace
from .probe import InvalidSample, ProbeError, ProbeOutput, ProbeRuleMatch, check_probe_rules, diagnostic


APP_SERVER_TMP_ROOT = Path("/tmp")
_TRAILING_DIGITS = re.compile(r"\d+\Z")
_TURN_START_ID = 3
_INTERRUPT_ID = 4


def _message(value: object) -> str | None:
    if isinstance(value, dict) and isinstance(value.get("message"), str):
        return value["message"]
    return None


class _Connection:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, record: RecordIO | None = None) -> None:
        self.reader = reader
        self.writer = writer
        self.record = record

    async def send(self, method: str, params: dict[str, Any], request_id: int | None = None) -> None:
        packet: dict[str, Any] = {"method": method, "params": params}
        if request_id is not None:
            packet["id"] = request_id
        await self.write(packet)

    async def write(self, packet: dict[str, Any]) -> None:
        data = (json.dumps(packet) + "\n").encode("utf-8")
        self.writer.write(data)
        if self.record is not None:
            self.record("stdin", data)
        await self.writer.drain()

    async def read(self) -> dict[str, Any]:
        while True:
            try:
                line = await self.reader.readuntil(b"\n")
            except asyncio.LimitOverrunError as exc:
                # readuntil leaves the oversized frame buffered for the shutdown drain.
                raise ProbeError("Codex app-server JSONL message exceeds the read limit") from exc
            except asyncio.IncompleteReadError as exc:
                line = exc.partial
            if not line:
                raise ProbeError("Codex app-server closed stdout before completing the probe")
            if self.record is not None:
                self.record("stdout", line)
            try:
                packet = json.loads(line)
            except (ValueError, RecursionError) as exc:
                raise ProbeError("Invalid Codex app-server JSONL message") from exc
            if not isinstance(packet, dict):
                raise ProbeError("Invalid Codex app-server packet")
            if "method" not in packet or "id" not in packet:
                return packet
            # Canary never handles tool calls, approvals, or user interaction.
            await self.write({
                "id": packet["id"], "error": {"code": -32601, "message": "Unsupported by Canary"},
            })

    async def call(self, method: str, params: dict[str, Any], request_id: int) -> dict[str, Any]:
        await self.send(method, params, request_id)
        while (packet := await self.read()).get("id") != request_id:
            pass
        return _result(packet, method)


def _result(packet: dict[str, Any], method: str) -> dict[str, Any]:
    result = packet.get("result")
    if isinstance(result, dict):
        return result
    raise diagnostic(f"Codex app-server {method} failed", _message(packet.get("error")))


def _identifier(item: object, kind: str) -> str:
    if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]:
        return item["id"]
    raise ProbeError(f"Codex app-server returned an invalid {kind} ID")


@dataclass
class _AgentMessage:
    final: bool
    chars: int = 0
    parts: list[str] = field(default_factory=list)
    complete: bool = False


class _Output:
    def __init__(self, limit: int | None, *, keep_partial: bool = False) -> None:
        self.limit = limit
        self.keep_partial = keep_partial
        self.messages: dict[str, _AgentMessage] = {}
        self.received_chars = 0
        self.unsupported_item = False

    def item(self, method: str, item: Any, *, preserve_prefix: bool) -> bool:
        item_type = item.get("type") if isinstance(item, dict) else None
        if not isinstance(item_type, str):
            raise ProbeError("Codex app-server returned an invalid item")
        if item_type in ("userMessage", "reasoning"):
            return False
        if item_type != "agentMessage":
            self.unsupported_item = True
            return False

        item_id = _identifier(item, "item")
        phase = item.get("phase")
        agent_message = self.messages.setdefault(item_id, _AgentMessage(phase != "commentary"))
        if phase is not None:
            agent_message.final = phase != "commentary"
        if method == "item/completed":
            text = item.get("text")
            if not isinstance(text, str):
                raise ProbeError("Codex app-server returned an invalid agent message")
            other_chars = self.received_chars - agent_message.chars
            # Interrupted items can finish without the full streamed text.
            if not preserve_prefix or not agent_message.chars:
                remaining = len(text) if self.limit is None else max(0, self.limit - other_chars)
                agent_message.parts[:] = [text[:remaining]] if agent_message.final else []
            agent_message.complete = len(text) >= agent_message.chars
            agent_message.chars = max(agent_message.chars, len(text))
            self.received_chars = other_chars + agent_message.chars
            return bool(text.strip())
        return False

    def delta(self, params: dict[str, Any]) -> bool:
        item_id, delta = params.get("itemId"), params.get("delta")
        if not isinstance(item_id, str) or item_id not in self.messages or not isinstance(delta, str):
            raise ProbeError("Codex app-server returned an invalid agent message delta")
        self._append(self.messages[item_id], delta)
        return bool(delta.strip())

    def _append(self, agent_message: _AgentMessage, text: str) -> None:
        if agent_message.final:
            remaining = len(text) if self.limit is None else max(0, self.limit - self.received_chars)
            if remaining:
                agent_message.parts.append(text[:remaining])
        self.received_chars += len(text)
        agent_message.chars += len(text)

    def hit_limit(self) -> bool:
        return self.limit is not None and self.received_chars >= self.limit

    def finish(self, *, interrupted: bool = False, timed_out: bool = False) -> ProbeOutput:
        if self.unsupported_item:
            raise InvalidSample("Codex app-server emitted a tool or unsupported item during the probe")
        last_final = next((item for item in reversed(self.messages.values()) if item.final), None)
        text = "".join(last_final.parts) if last_final is not None else ""
        full_answer = (
            last_final is not None and last_final.complete and len(text) == last_final.chars and bool(text.strip())
        )
        truncated = interrupted or timed_out or (
            self.hit_limit() and (self.received_chars != self.limit or not full_answer)
        )
        if truncated:
            # A complete final item may arrive before the turn completion or the deadline.
            if not self.keep_partial and not (timed_out and full_answer):
                text = _TRAILING_DIGITS.sub("", text)
        elif not text.strip():
            raise ProbeError("Codex app-server did not return a final message")
        return ProbeOutput(text, truncated=truncated, received_chars=self.received_chars, timed_out=timed_out)


async def _run_turn(
    connection: _Connection, thread_id: str, prompt: str, model: str, effort: str, output: _Output,
    rules: tuple[str, ...], *, stop_on_output: bool = False,
) -> ProbeOutput:
    await connection.send("turn/start", {
        "threadId": thread_id, "model": model, "effort": effort,
        "input": [{"type": "text", "text": prompt}],
    }, _TURN_START_ID)
    turn_id = None
    interrupt_requested = False
    interrupt_error = None
    reported_error = None
    while True:
        packet = await connection.read()
        if packet.get("id") == _TURN_START_ID:
            check_probe_rules(rules, packet.get("error"), effort)
            started_id = _identifier(_result(packet, "turn/start").get("turn"), "turn")
            if turn_id is not None and started_id != turn_id:
                raise ProbeError("Codex app-server returned conflicting turn IDs")
            turn_id = started_id
            continue
        if packet.get("id") == _INTERRUPT_ID:
            interrupt_error = _message(packet.get("error"))
            continue

        params = packet.get("params")
        if not isinstance(params, dict) or params.get("threadId") != thread_id:
            continue
        method = packet.get("method")
        if method == "turn/started":
            started_id = _identifier(params.get("turn"), "turn")
            if turn_id is not None and started_id != turn_id:
                raise ProbeError("Codex app-server returned conflicting turn IDs")
            turn_id = started_id
            continue

        if turn_id is None:
            continue
        if method == "turn/completed":
            turn = params.get("turn")
            if _identifier(turn, "turn") != turn_id:
                continue
            status = turn.get("status")
            if status == "failed":
                error = turn.get("error")
                check_probe_rules(rules, error, effort)
                raise diagnostic("Codex app-server turn failed", _message(error) or reported_error)
            if status == "interrupted" and interrupt_error:
                raise diagnostic("Codex app-server rejected the interrupt request", interrupt_error)
            if status != "completed" and not (status == "interrupted" and interrupt_requested):
                raise ProbeError(f"Unexpected Codex app-server turn status {status!r}")
            if stop_on_output and not output.unsupported_item:
                raise ProbeError("Codex app-server did not return visible output")
            return output.finish(interrupted=status == "interrupted")
        if params.get("turnId") != turn_id:
            continue

        visible_output = False
        if method in ("item/started", "item/completed"):
            visible_output = output.item(
                method, params.get("item"), preserve_prefix=interrupt_requested and output.hit_limit(),
            )
        elif method == "item/agentMessage/delta":
            visible_output = output.delta(params)
        elif method == "error":
            error = params.get("error")
            reported_error = _message(error)
            check_probe_rules(rules, error, effort, params.get("willRetry"))

        if stop_on_output and visible_output and not output.unsupported_item:
            with suppress(BrokenPipeError, ConnectionResetError):
                await connection.send("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, _INTERRUPT_ID)
            return ProbeOutput("", truncated=True, received_chars=output.received_chars)
        if not interrupt_requested and (output.hit_limit() or output.unsupported_item):
            await connection.send("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, _INTERRUPT_ID)
            interrupt_requested = True


async def _drain(
    reader: asyncio.StreamReader, stream: str, record: RecordIO | None, tail: bytearray | None = None,
) -> None:
    while chunk := await reader.read(4096):
        if record is not None:
            record(stream, chunk)
        if tail is not None:
            tail.extend(chunk)
            del tail[:-8192]


async def _close(
    process: asyncio.subprocess.Process, connection: _Connection, stderr_task: asyncio.Task[None], *, graceful: bool,
) -> int | None:
    connection.writer.close()
    # Process.wait can wait for pipe EOF. Keep reading after the last turn event.
    stdout_task = asyncio.create_task(_drain(connection.reader, "stdout", connection.record))
    try:
        if graceful:
            try:
                await asyncio.wait_for(process.wait(), 2)
            except TimeoutError:
                pass
    finally:
        returncode = process.returncode
        if process.returncode is None or os.name == "posix":
            with suppress(ProcessLookupError):
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
        await process.wait()
        await asyncio.gather(stdout_task, stderr_task)
    return returncode


async def run_app_server(
    command: list[str], env: dict[str, str], prompt: str, model: str, effort: str,
    provider_name: str | None, max_output_chars: int | None, timeout_seconds: int, trace_dir: Path | None = None,
    rules: tuple[str, ...] = (), *, stop_on_output: bool = False, keep_full_reply: bool = False,
) -> ProbeOutput:
    """Run an independent Codex app-server process and ephemeral probe turn."""
    with open_trace(trace_dir) as record, tempfile.TemporaryDirectory(dir=APP_SERVER_TMP_ROOT, prefix="") as cwd:
        try:
            process = await asyncio.create_subprocess_exec(
                *command, env=env, cwd=cwd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, start_new_session=os.name == "posix", limit=2**22,
            )
        except (OSError, ValueError) as exc:
            raise diagnostic("Could not start Codex app-server", str(exc)) from exc
        return await _exchange(
            process, record, cwd, prompt, model, effort, provider_name, max_output_chars, timeout_seconds, rules,
            stop_on_output=stop_on_output, keep_full_reply=keep_full_reply,
        )


async def _exchange(
    process: asyncio.subprocess.Process, record: RecordIO | None, cwd: str, prompt: str, model: str, effort: str,
    provider_name: str | None, max_output_chars: int | None, timeout_seconds: int, rules: tuple[str, ...],
    *, stop_on_output: bool, keep_full_reply: bool,
) -> ProbeOutput:
    assert process.stdin is not None and process.stdout is not None and process.stderr is not None
    connection = _Connection(process.stdout, process.stdin, record)
    stderr = bytearray()
    stderr_task = asyncio.create_task(_drain(process.stderr, "stderr", record, stderr))
    failure = None
    output = None
    partial = _Output(None if stop_on_output or keep_full_reply else max_output_chars, keep_partial=keep_full_reply)
    try:
        async with asyncio.timeout(timeout_seconds):
            await connection.call("initialize", {
                "clientInfo": {
                    "name": secrets.token_hex(8),
                    "version": ".".join(str(secrets.randbelow(1000)) for _ in range(3)),
                },
                "capabilities": {"experimentalApi": True},
            }, 1)
            await connection.send("initialized", {})
            params = {"ephemeral": True, "model": model, "cwd": cwd, "environments": [],
                      "approvalPolicy": "never", "sandbox": "read-only"}
            if provider_name is not None:
                params["modelProvider"] = provider_name
            thread = (await connection.call("thread/start", params, 2)).get("thread")
            thread_id = _identifier(thread, "thread")
            if thread.get("environments") != []:
                raise ProbeError("Codex app-server did not confirm an empty thread environment list")
            output = await _run_turn(
                connection, thread_id, prompt, model, effort, partial, rules, stop_on_output=stop_on_output,
            )
    except TimeoutError:
        if stop_on_output:
            raise ProbeError("Codex app-server timed out before returning visible output") from None
        return partial.finish(timed_out=True)
    except (InvalidSample, ProbeRuleMatch):
        raise
    except (ProbeError, OSError) as exc:
        failure = exc
    finally:
        returncode = await _close(process, connection, stderr_task, graceful=output is not None)
    if failure is not None:
        detail = stderr.decode("utf-8", errors="replace").strip()
        if detail or isinstance(failure, OSError):
            raise diagnostic(str(failure) or "Codex app-server transport failed", detail) from failure
        raise failure
    if returncode not in (None, 0) and not stop_on_output:
        raise diagnostic(f"Codex app-server exited with status {returncode}", stderr.decode("utf-8", errors="replace"))
    assert output is not None
    return output
