import asyncio
import json
import os
import signal
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import typer
from loguru import logger
from rich.console import Console
from rich.table import Table
from rich.text import Text

from .config import Config, ConfigError, load_config
from .cpr import MISSING_ACCOUNT_EMAIL
from .monitor import monitor
from .storage import read_history

app = typer.Typer(no_args_is_help=True, help="在独立的 Codex 会话中定时检查模型指纹。")
ConfigFile = Annotated[Path, typer.Option("--config", "-c", help="Canary TOML 配置文件。")]


@contextmanager
def command_config(config_file: Path) -> Iterator[Config]:
    sink_id = None
    try:
        config = load_config(config_file)
        if config.log_file is not None:
            # Loguru interprets braces in file sinks as time templates.
            sink_path = str(config.log_file).replace("{", "{{").replace("}", "}}")
            sink_id = logger.add(sink_path, colorize=False)
        yield config
    except (ConfigError, OSError, sqlite3.Error, ImportError) as exc:
        logger.error("{}", exc)
        raise typer.Exit(2) from exc
    finally:
        if sink_id is not None:
            logger.remove(sink_id)


def execute(config_file: Path, *, once: bool, account_email: str | None = None) -> None:
    async def run(config: Config) -> int:
        task = asyncio.current_task()
        loop = asyncio.get_running_loop()
        if sys.platform != "win32":
            loop.add_signal_handler(signal.SIGTERM, task.cancel)
        try:
            return await monitor(config, once=once, account_email=account_email)
        finally:
            if sys.platform != "win32":
                loop.remove_signal_handler(signal.SIGTERM)

    with command_config(config_file) as config:
        try:
            code = asyncio.run(run(config))
        except asyncio.CancelledError:
            logger.info("巡检已停止")
            code = 0
        except KeyboardInterrupt:
            logger.info("巡检已停止")
            code = 130
    raise typer.Exit(code)


@app.command()
def check(
    config: ConfigFile = Path("canary.toml"),
    account: Annotated[str | None, typer.Option("--account", "-a", metavar="EMAIL",
                                               help="按邮箱对一个 CPR 账号运行完整指纹检测。")] = None,
) -> None:
    """运行一轮累计采样检测。"""
    execute(config, once=True, account_email=account)


@app.command()
def run(config: ConfigFile = Path("canary.toml")) -> None:
    """按配置的 cron 表达式和时区定时巡检。"""
    execute(config, once=False)


@app.command()
def history(
    config: ConfigFile = Path("canary.toml"),
    limit: Annotated[int, typer.Option(min=1, max=1000, help="显示最近多少组检测。")] = 20,
) -> None:
    """查看 SQLite 中最近的检测记录。"""
    with command_config(config) as settings:
        print_history(read_history(settings.database, limit))


def print_history(rows: list[sqlite3.Row]) -> None:
    if not rows:
        typer.echo("暂无巡检记录。")
        return
    table = Table("ID", "开始 (UTC)", "模型 / 强度", "结果")
    table.add_column("候选 / 诊断", overflow="fold")
    show_accounts = any(row["has_account"] for row in rows)
    if show_accounts:
        table.add_column("CPR 账号", overflow="fold")
    for row_id, start, model, effort, outcome, score_json, error, has_account, account_email in rows:
        score = json.loads(score_json) if score_json else None
        details = []
        if score:
            detail = "无有效样本"
            if score["prediction"] is not None:
                detail = f"{score['prediction']} ({score['probability']:.1%})"
            if "sample_count" in score:
                detail += f" · {score['sample_count']} 份样本"
            if score.get("threshold_confirmed"):
                detail += " · 阈值确认"
            if score["reason"]:
                detail += f" · {score['reason']}"
            details.append(detail)
        if outcome == "responsive":
            outcome = "响应正常"
            details.append("快速检查 · 已收到可见回复")
        if error:
            details.append(error)
        cells = [str(row_id), start, Text(f"{model} / {effort}"), outcome, Text("\n".join(details))]
        if show_accounts:
            cells.append(Text((account_email or MISSING_ACCOUNT_EMAIL) if has_account else ""))
        table.add_row(*cells)
    Console().print(table)


def main() -> None:
    logger.remove()
    colorize = None if sys.stderr.isatty() or os.getenv("FORCE_COLOR") else False
    logger.add(sys.stderr, colorize=colorize)
    app()
