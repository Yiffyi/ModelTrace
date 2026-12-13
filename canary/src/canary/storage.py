from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from .app_server import APP_SERVER_TMP_ROOT
from .config import Config
from .detection import DetectionResult, Detector
from .events import BatchResult, CheckAction

if TYPE_CHECKING:
    from .cpr import CprAccount


def prepare_database(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS checks (
                id INTEGER PRIMARY KEY,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL,
                account_id TEXT,
                account_email TEXT,
                model TEXT NOT NULL,
                effort TEXT NOT NULL,
                profile TEXT,
                codex_home TEXT NOT NULL,
                workdir TEXT NOT NULL,
                codex_version TEXT,
                bank_sha256 TEXT NOT NULL,
                detector_sha256 TEXT NOT NULL,
                outcome TEXT NOT NULL,
                attempts TEXT NOT NULL,
                score TEXT,
                error TEXT
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS check_actions (
                check_id INTEGER PRIMARY KEY REFERENCES checks(id),
                rule_id TEXT,
                attempt_id TEXT,
                action TEXT NOT NULL,
                reason TEXT NOT NULL,
                status TEXT NOT NULL,
                detail TEXT NOT NULL
            )
        """)


def finish_action(path: Path, check_id: int, action: CheckAction) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE check_actions SET status = ?, detail = ? WHERE check_id = ?",
                   (action.status, action.detail, check_id))


def record_check(
    config: Config,
    detector: Detector,
    version: str | None,
    started_at: str,
    finished_at: str,
    attempts: list[dict],
    score: DetectionResult | None,
    error: str | None,
    account: CprAccount | None = None,
    action: CheckAction | None = None,
    *,
    quick: bool = False,
) -> BatchResult:
    batch = BatchResult(id=0, score=score, error=error, account=account, action=action, quick=quick)
    with closing(sqlite3.connect(config.database)) as db, db:
        row = db.execute("""
            INSERT INTO checks (
                started_at, finished_at, account_id, account_email, model, effort, profile, codex_home, workdir,
                codex_version, bank_sha256, detector_sha256, outcome, attempts, score, error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            started_at, finished_at, account.id if account else None, account.email if account else None,
            config.model, config.effort, config.profile,
            str(config.codex_home), str(APP_SERVER_TMP_ROOT if config.backend == "app-server" else config.workdir),
            version, detector.bank_sha256,
            detector.detector_sha256, batch.outcome, json.dumps(attempts),
            json.dumps(score, allow_nan=False) if score is not None else None, error,
        ))
        batch_id = row.lastrowid
        if action:
            db.execute("""
                INSERT INTO check_actions (check_id, rule_id, attempt_id, action, reason, status, detail)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (batch_id, action.rule_id, action.attempt_id, action.action, action.reason, action.status, action.detail))
    return replace(batch, id=batch_id)


def read_history(path: Path, limit: int) -> list[sqlite3.Row]:
    if not path.is_file():
        return []
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return db.execute("""
            SELECT id, started_at, model, effort, outcome, score, error,
                account_id IS NOT NULL AS has_account, account_email
            FROM checks
            ORDER BY id DESC LIMIT ?
        """, (limit,)).fetchall()
