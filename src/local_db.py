"""Local SQLite storage for Snackify agent runs and sanitized WhatsApp logs."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

OTP_REDACT_RE = re.compile(r"\b\d{6}\b")
SECRET_REDACT_RE = re.compile(
    r"\b(password|passwd|otp|secret|token|cookie|authorization)\s*[:=]\s*\S+",
    re.IGNORECASE,
)


def sanitize_for_db(text: str | None) -> str:
    """Redact 6-digit OTPs and secret-like key/value pairs before DB storage."""
    if not text:
        return ""
    cleaned = SECRET_REDACT_RE.sub(r"\1=[REDACTED]", text)
    cleaned = OTP_REDACT_RE.sub("[REDACTED_OTP]", cleaned)
    return " ".join(cleaned.split())[:1000]


class LocalDB:
    """SQLite persistence for Snackify status history (never stores OTPs or secrets)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    mode TEXT NOT NULL,
                    url TEXT,
                    auth_state TEXT,
                    booking_state TEXT,
                    status_message TEXT,
                    details_json TEXT,
                    booking_date TEXT
                )
                """
            )
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(runs)").fetchall()
            }
            if "booking_date" not in cols:
                conn.execute("ALTER TABLE runs ADD COLUMN booking_date TEXT")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS whatsapp_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER,
                    created_at TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    body_sanitized TEXT NOT NULL,
                    twilio_sid TEXT,
                    FOREIGN KEY(run_id) REFERENCES runs(id)
                )
                """
            )

    def start_run(self, mode: str) -> int:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO runs (started_at, mode) VALUES (?, ?)",
                (now, mode),
            )
            return int(cur.lastrowid)

    def finish_run(
        self,
        run_id: int,
        url: str,
        auth_state: str,
        booking_state: str,
        status_message: str,
        details: dict[str, Any] | None = None,
        booking_date: str | None = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE runs
                SET finished_at = ?, url = ?, auth_state = ?, booking_state = ?,
                    status_message = ?, details_json = ?, booking_date = ?
                WHERE id = ?
                """,
                (
                    now,
                    sanitize_for_db(url),
                    auth_state,
                    booking_state,
                    sanitize_for_db(status_message),
                    json.dumps(details or {}),
                    booking_date,
                    run_id,
                ),
            )

    def is_booked_for_date(self, booking_date: str) -> bool:
        """Return True if a live booking or already-booked confirmation exists for booking_date."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM runs
                WHERE booking_date = ?
                  AND mode NOT LIKE 'offline:%'
                  AND booking_state IN ('booked_action_executed', 'booked_via_auto_playbook', 'already_booked')
                LIMIT 1
                """,
                (booking_date,),
            ).fetchone()
            return row is not None

    def log_whatsapp(
        self,
        run_id: int,
        direction: str,
        body: str,
        twilio_sid: str = "",
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO whatsapp_messages (run_id, created_at, direction, body_sanitized, twilio_sid)
                VALUES (?, ?, ?, ?, ?)
                """,
                (run_id, now, direction, sanitize_for_db(body), twilio_sid),
            )
