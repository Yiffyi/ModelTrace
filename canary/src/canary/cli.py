import asyncio
import json
import signal
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Annotated

import typer
from loguru import logger
from rich.console import Console
from rich.table import Table
from rich.text import Text

from .config import ConfigError, load_config
from .monitor import monitor

app = typer.Typer(no_args_is_help=True, help="在独立的 Codex 会话中定时检查模型指纹。")
ConfigFile = Annotated[Path, typer.Option("--config", "-c", help="Canary TOML 配置文件。")]


def execute(config_file: Path, *, once: bool) -> None:
    async def run() -> int:
        config = load_config(config_file)
        task = asyncio.current_task()
        loop = asyncio.get_running_loop()
        if sys.platform != "win32":
            loop.add_signal_handler(signal.SIGTERM, task.cancel)
        try:
            return await monitor(config, once=once)
        finally:
            if sys.platform != "win32":
                loop.remove_signal_handler(signal.SIGTERM)

    try:
        code = asyncio.run(run())
    except asyncio.CancelledError:
        logger.info("巡检已停止")
        code = 0
    except KeyboardInterrupt:
        logger.info("巡检已停止")
        code = 130
    except (ConfigError, OSError, sqlite3.Error, ImportError) as exc:
        logger.error("{}", exc)
        code = 2
    raise typer.Exit(code)


@app.command()
def check(config: ConfigFile = Path("canary.toml")) -> None:
    """运行一轮累计采样检测。"""
    execute(config, once=True)


@app.command()
def run(config: ConfigFile = Path("canary.toml")) -> None:
    """前台持续运行，启动后立即检测。"""
    execute(config, once=False)


@app.command()
def history(
    config: ConfigFile = Path("canary.toml"),
    limit: Annotated[int, typer.Option(min=1, max=1000, help="显示最近多少组检测。")] = 20,
) -> None:
    """查看 SQLite 中最近的检测记录。"""
    try:
        database = load_config(config).database
        rows = []
        if database.is_file():
            with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
                rows = db.execute("""
                    SELECT id, started_at, model, effort, outcome, score, error
                    FROM checks ORDER BY id DESC LIMIT ?
                """, (limit,)).fetchall()
    except (ConfigError, OSError, sqlite3.Error) as exc:
        logger.error("{}", exc)
        raise typer.Exit(2) from exc

    if not rows:
        typer.echo("暂无巡检记录。")
        return
    table = Table("ID", "开始 (UTC)", "模型 / 强度", "结果", "候选 / 诊断")
    for row_id, start, model, effort, outcome, score_json, error in rows:
        score = json.loads(score_json) if score_json else None
        detail = error or ""
        if score:
            detail = f"{score['prediction']} ({score['probability']:.1%})"
            if "sample_count" in score:
                detail += f" · {score['sample_count']} 份样本"
            if score.get("threshold_confirmed"):
                detail += " · 阈值确认"
            if score["reason"]:
                detail += f" · {score['reason']}"
        table.add_row(str(row_id), start, Text(f"{model} / {effort}"), outcome, Text(detail))
    Console().print(table)


def main() -> None:
    logger.remove()
    logger.add(sys.stderr, format="{time:YYYY-MM-DD HH:mm:ss Z} | {level} | {message}")
    app()
