import asyncio
import json
import os
import re
import signal
from contextlib import suppress
from pathlib import Path

from .app_server import run_app_server
from .cpr import CprRound
from .probe import InvalidSample, ProbeError, ProbeOutput, check_probe_rules, diagnostic


_CPR_PROBE_ENV = "CANARY_CPR_PROBE_API_KEY"


async def run_probe(
    prompt: str,
    *,
    codex_home: Path,
    cwd: Path,
    model: str,
    effort: str,
    profile: str | None,
    timeout_seconds: int,
    cpr: CprRound | None = None,
    backend: str = "exec",
    max_output_chars_per_sample: int | None = None,
    trace_dir: Path | None = None,
    rules: tuple[str, ...] = (),
    stop_on_output: bool = False,
    keep_full_reply: bool = False,
) -> ProbeOutput:
    if stop_on_output and keep_full_reply:
        raise ProbeError("stop_on_output and keep_full_reply are mutually exclusive")
    if backend == "app-server":
        if profile is not None:
            raise ProbeError("Configure app-server through its dedicated CODEX_HOME/config.toml")
        command = ["codex", "app-server", "--stdio"]
    elif backend == "exec":
        if stop_on_output:
            raise ProbeError("stop_on_output requires the app-server backend")
        if max_output_chars_per_sample is not None:
            raise ProbeError("max_output_chars_per_sample requires the app-server backend")
        command = ["codex", "exec", "--ephemeral", "--json", "--skip-git-repo-check",
                   "--model", model, "--sandbox", "read-only"]
    else:
        raise ProbeError(f"Unknown Codex backend: {backend}")
    command.extend([
        "--config", f"model_reasoning_effort={json.dumps(effort)}",
        "--config", 'web_search="disabled"',
        "--disable", "shell_tool", "--disable", "view_image",
        "--disable", "multi_agent", "--disable", "multi_agent_v2",
        "--disable", "apps", "--disable", "hooks",
    ])
    try:
        prompt_bytes = prompt.encode("utf-8")
    except UnicodeError as exc:
        raise ProbeError("The Codex prompt must be valid UTF-8") from exc
    use_process_group = os.name == "posix"
    try:
        home = codex_home.resolve()
        env = {**os.environ, "CODEX_HOME": str(home), "CODEX_SQLITE_HOME": str(home)}
        if profile is not None:
            if not re.fullmatch(r"[A-Za-z0-9_-]+", profile):
                raise ProbeError("Codex profile names use letters, numbers, hyphens or underscores")
            profile_file = home / f"{profile}.config.toml"
            if not profile_file.is_file():
                raise ProbeError(f"Codex profile file {profile_file.name} was not found in CODEX_HOME")
            command.append(f"--profile={profile}")
        if cpr is not None:
            base_url = f"{cpr.config.base_url}/v1"
            provider_name = json.dumps(cpr.config.provider_name, ensure_ascii=False)
            provider = (
                f'{{ name = {provider_name}, '
                f'base_url = {json.dumps(base_url, ensure_ascii=False)}, '
                f'model_catalog_url = {json.dumps(base_url + "/models", ensure_ascii=False)}, '
                f'env_key = "{_CPR_PROBE_ENV}", wire_api = "responses", '
                'requires_openai_auth = false, supports_websockets = false }'
            )
            # Keep dots in the name literal by putting the key inside a TOML table.
            command.extend([
                "--config", f"model_provider={provider_name}",
                "--config", f"model_providers={{ {provider_name} = {provider} }}",
                "--enable", "api_key_model_discovery",
            ])
            env[_CPR_PROBE_ENV] = cpr.probe_api_key
        if backend == "app-server":
            return await run_app_server(
                command=command, env=env, prompt=prompt, model=model, effort=effort,
                provider_name=cpr.config.provider_name if cpr else None,
                max_output_chars=max_output_chars_per_sample, timeout_seconds=timeout_seconds,
                trace_dir=trace_dir, rules=rules, stop_on_output=stop_on_output, keep_full_reply=keep_full_reply,
            )
        process = await asyncio.create_subprocess_exec(
            *command,
            "-",
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=use_process_group,
        )
    except OSError as exc:
        raise ProbeError(f"Could not start Codex ({exc.strerror})") from exc
    except ValueError as exc:
        raise diagnostic("Could not start Codex", str(exc)) from exc

    communicate = asyncio.create_task(process.communicate(prompt_bytes))
    try:
        async with asyncio.timeout(timeout_seconds):
            stdout, stderr = await asyncio.shield(communicate)
    except (TimeoutError, asyncio.CancelledError) as exc:
        killed_status = None
        with suppress(ProcessLookupError):
            if use_process_group:
                running = process.returncode is None
                os.killpg(process.pid, signal.SIGKILL)
                if running:
                    killed_status = -signal.SIGKILL
            elif process.returncode is None:
                process.kill()
                killed_status = 1
        stdout, stderr = await asyncio.shield(communicate)
        if isinstance(exc, asyncio.CancelledError):
            raise
        returncode = 0 if process.returncode == killed_status else process.returncode
        return _probe_output(stdout, stderr, returncode, timed_out=True, effort=effort, rules=rules)

    return _probe_output(stdout, stderr, process.returncode, effort=effort, rules=rules)


def _event_message(event: object) -> str | None:
    message = event.get("message") if isinstance(event, dict) else None
    return message if isinstance(message, str) else None


def _probe_output(
    stdout: bytes, stderr: bytes, returncode: int | None, *, timed_out: bool = False, effort: str = "",
    rules: tuple[str, ...] = (),
) -> ProbeOutput:
    thread_started = turn_started = turn_completed = False
    unsupported_item = False
    final_message = None
    reported_error = None
    received_chars = 0
    lines = stdout.split(b"\n")
    for line_number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError) as exc:
            if timed_out and line_number == len(lines) and isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
                break
            raise ProbeError(f"Invalid Codex JSONL on line {line_number}") from exc
        if not isinstance(event, dict):
            raise ProbeError(f"Invalid Codex event on line {line_number}")

        event_type = event.get("type")
        match event_type:
            case "thread.started":
                thread_id = event.get("thread_id")
                if thread_started or not isinstance(thread_id, str) or not thread_id:
                    raise ProbeError("Invalid Codex thread start")
                thread_started = True
            case "turn.started":
                if not thread_started or turn_started:
                    raise ProbeError("Expected one Codex turn")
                turn_started = True
            case "turn.completed":
                if not turn_started or turn_completed:
                    raise ProbeError("Expected one completed Codex turn")
                turn_completed = True
            case "turn.failed":
                error = event.get("error")
                detail = _event_message(error)
                check_probe_rules(rules, error if detail else {"message": reported_error}, effort)
                raise diagnostic("Codex turn failed", detail or reported_error)
            case "error":
                reported_error = _event_message(event) or reported_error or ""
            case "item.started" | "item.updated" | "item.completed":
                item = event.get("item")
                item_type = item.get("type") if isinstance(item, dict) else None
                if not isinstance(item_type, str):
                    raise ProbeError(f"Invalid Codex item on line {line_number}")
                # Codex also emits configuration warnings as completed error items.
                if item_type == "error" and event_type == "item.completed":
                    continue
                if not turn_started or turn_completed:
                    raise ProbeError("Codex emitted an item outside the probe turn")
                if item_type not in ("agent_message", "reasoning"):
                    unsupported_item = True
                if item_type == "agent_message" and event_type == "item.completed":
                    message = item.get("text")
                    if not isinstance(message, str):
                        raise ProbeError(f"Invalid Codex message on line {line_number}")
                    received_chars += len(message)
                    if item.get("phase") != "commentary":
                        final_message = message
            case _:
                raise ProbeError(f"Unsupported Codex event on line {line_number}")

    if returncode != 0:
        if reported_error:
            check_probe_rules(rules, {"message": reported_error}, effort)
        detail = reported_error or stderr.decode("utf-8", errors="replace")
        raise diagnostic(f"Codex exited with status {returncode}", detail)
    if not turn_completed and not timed_out:
        raise diagnostic("Codex did not complete the probe turn", reported_error)
    if unsupported_item:
        raise InvalidSample("Codex emitted a tool or unsupported item during the probe")
    if timed_out:
        return ProbeOutput(final_message or "", truncated=True, received_chars=received_chars, timed_out=True)
    if final_message is None or not final_message.strip():
        raise diagnostic("Codex did not return a final message", reported_error)
    return ProbeOutput(final_message)
