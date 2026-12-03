import asyncio
import json
import os
import re
import signal
from contextlib import suppress
from pathlib import Path

from .cpr import CprRound


_CPR_PROBE_ENV = "CANARY_CPR_PROBE_API_KEY"
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_CREDENTIAL = re.compile(
    r"""(?ix)
    https?://[^\s<>"']+
    | \bsk-[\w-]{8,}
    | \beyJ[\w-]+\.[\w-]+\.[\w-]+
    | \bbearer\s+[^\s"',;]+
    | (?<![\w-])[\w-]*(?:api[_-]?key|token|password|secret|authorization)["']?
      \s*[:=]\s*(?:bearer\s+)?(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;]+)
    """
)


class ProbeError(RuntimeError):
    """Codex failed to produce a usable probe response."""


class InvalidSample(ProbeError):
    """The response was unsuitable for scoring. Try a fresh challenge."""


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
) -> str:
    command = [
        "codex", "exec", "--ephemeral", "--json", "--skip-git-repo-check",
        "--model", model, "--sandbox", "read-only",
        "--config", f"model_reasoning_effort={json.dumps(effort)}",
        "--config", 'web_search="disabled"',
        "--disable", "shell_tool", "--disable", "view_image",
        "--disable", "multi_agent", "--disable", "multi_agent_v2",
        "--disable", "apps", "--disable", "hooks",
    ]
    secrets = (cpr.probe_api_key, cpr.config.admin_api_key) if cpr is not None else ()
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
        raise _diagnostic("Could not start Codex", str(exc), secrets) from None

    communicate = asyncio.create_task(process.communicate(prompt_bytes))
    try:
        async with asyncio.timeout(timeout_seconds):
            stdout, stderr = await asyncio.shield(communicate)
    except (TimeoutError, asyncio.CancelledError) as exc:
        with suppress(ProcessLookupError):
            if use_process_group:
                os.killpg(process.pid, signal.SIGKILL)
            elif process.returncode is None:
                process.kill()
        await asyncio.shield(communicate)
        if isinstance(exc, TimeoutError):
            raise ProbeError(f"Codex timed out after {timeout_seconds}s") from exc
        raise

    return _final_message(stdout, stderr, process.returncode, secrets=secrets)


def _diagnostic(summary: str, detail: str | None, secrets: tuple[str, ...] = ()) -> ProbeError:
    if detail:
        detail = _ANSI_ESCAPE.sub("", detail)
        for secret in secrets:
            if secret:
                detail = detail.replace(secret, "[redacted]")
        detail = _CREDENTIAL.sub("[redacted]", detail)
        detail = "".join(char for char in detail if char.isprintable() or char.isspace())
        detail = " ".join(detail.split())
        if len(detail) > 240:
            detail = detail[:239] + "…"
    return ProbeError(f"{summary} ({detail})" if detail else summary)


def _event_message(event: object) -> str | None:
    message = event.get("message") if isinstance(event, dict) else None
    return message if isinstance(message, str) else None


def _final_message(
    stdout: bytes, stderr: bytes, returncode: int | None, *, secrets: tuple[str, ...] = (),
) -> str:
    thread_started = turn_started = turn_completed = False
    final_message = None
    reported_error = None
    for line_number, line in enumerate(stdout.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError) as exc:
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
                detail = _event_message(event.get("error")) or reported_error
                raise _diagnostic("Codex turn failed", detail, secrets)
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
                if item_type not in ("agent_message", "reasoning"):
                    raise InvalidSample("Codex emitted a tool or unsupported item during the probe")
                if not turn_started or turn_completed:
                    raise ProbeError("Codex emitted an item outside the probe turn")
                if item_type == "agent_message" and event_type == "item.completed":
                    final_message = item.get("text")
                    if not isinstance(final_message, str):
                        raise ProbeError(f"Invalid Codex message on line {line_number}")
            case _:
                raise ProbeError(f"Unsupported Codex event on line {line_number}")

    if returncode != 0:
        lines = stderr.decode("utf-8", errors="replace").splitlines()
        detail = reported_error or " ".join([line for line in lines if line.strip()][-2:])
        raise _diagnostic(f"Codex exited with status {returncode}", detail, secrets)
    if not turn_completed:
        raise _diagnostic("Codex did not complete the probe turn", reported_error, secrets)
    if final_message is None or not final_message.strip():
        raise _diagnostic("Codex did not return a final message", reported_error, secrets)
    return final_message
