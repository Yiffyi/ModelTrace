from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

from .config import Config
from .detection import DetectionResult, Detector
from .events import BatchResult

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
            CREATE TABLE IF NOT EXISTS check_accounts (
                check_id INTEGER PRIMARY KEY REFERENCES checks(id) ON DELETE CASCADE,
                account_id TEXT NOT NULL,
                account_name TEXT NOT NULL
            )
        """)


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
) -> BatchResult:
    outcome = score["outcome"] if score is not None else "error"
    with closing(sqlite3.connect(config.database)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        row = db.execute("""
            INSERT INTO checks (
                started_at, finished_at, model, effort, profile, codex_home, workdir,
                codex_version, bank_sha256, detector_sha256, outcome, attempts, score, error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            started_at, finished_at, config.model, config.effort, config.profile,
            str(config.codex_home), str(config.workdir), version, detector.bank_sha256,
            detector.detector_sha256, outcome, json.dumps(attempts),
            json.dumps(score, allow_nan=False) if score is not None else None, error,
        ))
        batch_id = row.lastrowid
        if account is not None:
            db.execute("""
                INSERT INTO check_accounts (check_id, account_id, account_name) VALUES (?, ?, ?)
            """, (batch_id, account.id, account.name))
    return BatchResult(id=batch_id, score=score, error=error, account=account)


def read_history(path: Path, limit: int) -> list[sqlite3.Row]:
    if not path.is_file():
        return []
    prepare_database(path)
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return db.execute("""
            SELECT id, started_at, model, effort, outcome, score, error, account_id, account_name
            FROM checks LEFT JOIN check_accounts ON checks.id = check_accounts.check_id
            ORDER BY id DESC LIMIT ?
        """, (limit,)).fetchall()
