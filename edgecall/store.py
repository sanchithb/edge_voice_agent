"""SQLite persistence, used only where it earns its keep: suppressions, outbound
attempts/jobs (frequency + idempotency), conversations, the kill switch, and
session dispositions. Everything in here is synthetic.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

from edgecall.config import PROJECT_ROOT

CONTACTS_FIXTURE = PROJECT_ROOT / "data" / "contacts.json"

SCHEMA = """
CREATE TABLE IF NOT EXISTS contacts (
    contact_id TEXT PRIMARY KEY, channel_ref TEXT NOT NULL, timezone TEXT, consent TEXT NOT NULL,
    debt_ref TEXT NOT NULL, synthetic INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS suppressions (
    id INTEGER PRIMARY KEY, contact_id TEXT NOT NULL, channel_ref TEXT NOT NULL, reason TEXT NOT NULL,
    created_at REAL NOT NULL, source_ref TEXT);
CREATE INDEX IF NOT EXISTS suppressions_by_contact ON suppressions(contact_id, channel_ref);
CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY, job_id TEXT, contact_id TEXT NOT NULL, debt_ref TEXT NOT NULL, at REAL NOT NULL,
    outcome TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS conversations (
    id INTEGER PRIMARY KEY, contact_id TEXT NOT NULL, debt_ref TEXT NOT NULL, at REAL NOT NULL, source_ref TEXT);
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY, idempotency_key TEXT UNIQUE NOT NULL, fixture_id TEXT NOT NULL,
    contact_id TEXT, debt_ref TEXT, created_at REAL NOT NULL, status TEXT NOT NULL, reason_code TEXT,
    result_json TEXT);
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY, channel TEXT NOT NULL, contact_id TEXT, created_at REAL NOT NULL,
    ended_at REAL, disposition TEXT, reason_code TEXT, turns INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def _ts(when: datetime) -> float:
    return when.timestamp()


class IdempotencyConflict(Exception):
    pass


class Store:
    def __init__(self, path: str | Path, contacts_fixture: Path = CONTACTS_FIXTURE):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL" if self.path != ":memory:" else "PRAGMA journal_mode=MEMORY")
            self._conn.executescript(SCHEMA)
        if contacts_fixture and self._count("contacts") == 0:
            self.seed_contacts(json.loads(Path(contacts_fixture).read_text(encoding="utf-8")))

    # ---------------------------------------------------------------- seed --
    def _count(self, table: str) -> int:
        with self._lock:
            return self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def seed_contacts(self, fixture: dict) -> None:
        with self._lock:
            self._conn.execute("BEGIN")
            for contact in fixture["contacts"]:
                self._conn.execute(
                    "INSERT INTO contacts(contact_id, channel_ref, timezone, consent, debt_ref) VALUES (?,?,?,?,?)",
                    (contact["contact_id"], contact["channel_ref"], contact.get("timezone"), contact["consent"],
                     contact["debt_ref"]))
                for item in contact.get("history", []):
                    at = datetime.fromisoformat(item["at"]).timestamp()
                    if item["kind"] == "attempt":
                        self._conn.execute("INSERT INTO attempts(job_id, contact_id, debt_ref, at, outcome) VALUES (?,?,?,?,?)",
                                           (None, contact["contact_id"], contact["debt_ref"], at, item.get("outcome", "no_answer")))
                    elif item["kind"] == "conversation":
                        self._conn.execute("INSERT INTO conversations(contact_id, debt_ref, at, source_ref) VALUES (?,?,?,?)",
                                           (contact["contact_id"], contact["debt_ref"], at, "seed"))
                    elif item["kind"] == "suppression":
                        self._conn.execute("INSERT INTO suppressions(contact_id, channel_ref, reason, created_at, source_ref) VALUES (?,?,?,?,?)",
                                           (contact["contact_id"], contact["channel_ref"], item["reason"], at, "seed"))
                    elif item["kind"] == "job":
                        self._conn.execute(
                            "INSERT INTO jobs(job_id, idempotency_key, fixture_id, contact_id, debt_ref, created_at, status, reason_code) VALUES (?,?,?,?,?,?,?,?)",
                            (item["job_id"], f"seed:{item['job_id']}", "seed", contact["contact_id"], contact["debt_ref"], at,
                             item.get("status", "queued"), "ALLOWED"))
            self._conn.execute("COMMIT")

    # ------------------------------------------------------------ contacts --
    def get_contact(self, contact_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM contacts WHERE contact_id=?", (contact_id,)).fetchone()
        return dict(row) if row else None

    # --------------------------------------------------------- suppression --
    def add_suppression(self, contact_id: str, channel_ref: str, reason: str, at: datetime, source_ref: str) -> None:
        with self._lock:
            self._conn.execute("INSERT INTO suppressions(contact_id, channel_ref, reason, created_at, source_ref) VALUES (?,?,?,?,?)",
                               (contact_id, channel_ref, reason, _ts(at), source_ref))

    def active_suppression(self, contact_id: str, channel_ref: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT reason FROM suppressions WHERE contact_id=? AND channel_ref=? ORDER BY reason='OPT_OUT' DESC, id LIMIT 1",
                (contact_id, channel_ref)).fetchone()
        return row["reason"] if row else None

    # ---------------------------------------------------- attempts/history --
    def record_attempt(self, job_id: str, contact_id: str, debt_ref: str, at: datetime, outcome: str) -> None:
        with self._lock:
            self._conn.execute("INSERT INTO attempts(job_id, contact_id, debt_ref, at, outcome) VALUES (?,?,?,?,?)",
                               (job_id, contact_id, debt_ref, _ts(at), outcome))

    def count_attempts(self, contact_id: str, debt_ref: str, since: datetime, until: datetime) -> int:
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) FROM attempts WHERE contact_id=? AND debt_ref=? AND at>=? AND at<?",
                                      (contact_id, debt_ref, _ts(since), _ts(until))).fetchone()[0]

    def record_conversation(self, contact_id: str, debt_ref: str, at: datetime, source_ref: str) -> None:
        with self._lock:
            self._conn.execute("INSERT INTO conversations(contact_id, debt_ref, at, source_ref) VALUES (?,?,?,?)",
                               (contact_id, debt_ref, _ts(at), source_ref))

    def has_conversation(self, contact_id: str, debt_ref: str, since: datetime, until: datetime) -> bool:
        with self._lock:
            return self._conn.execute("SELECT 1 FROM conversations WHERE contact_id=? AND debt_ref=? AND at>=? AND at<=? LIMIT 1",
                                      (contact_id, debt_ref, _ts(since), _ts(until))).fetchone() is not None

    # ---------------------------------------------------------------- jobs --
    def claim_idempotency_key(self, key: str, job_id: str, fixture_id: str, contact_id: str | None,
                              debt_ref: str | None, at: datetime) -> dict | None:
        """Insert the job row first. If the key exists, return the original job instead.

        The UNIQUE constraint is what makes a replay incapable of creating a
        second fake call, even if two replays race each other.
        """
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO jobs(job_id, idempotency_key, fixture_id, contact_id, debt_ref, created_at, status) VALUES (?,?,?,?,?,?,?)",
                    (job_id, key, fixture_id, contact_id, debt_ref, _ts(at), "claimed"))
                return None
            except sqlite3.IntegrityError:
                row = self._conn.execute("SELECT * FROM jobs WHERE idempotency_key=?", (key,)).fetchone()
        existing = dict(row)
        if existing["fixture_id"] != fixture_id:
            raise IdempotencyConflict(existing["job_id"])
        return existing

    def finish_job(self, job_id: str, status: str, reason_code: str, result: dict) -> None:
        with self._lock:
            self._conn.execute("UPDATE jobs SET status=?, reason_code=?, result_json=? WHERE job_id=?",
                               (status, reason_code, json.dumps(result, sort_keys=True), job_id))

    def recent_job(self, contact_id: str, debt_ref: str, since: datetime, until: datetime,
                   exclude_job: str | None = None) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM jobs WHERE contact_id=? AND debt_ref=? AND created_at>=? AND created_at<=? "
                "AND status IN ('queued','dialed','completed','claimed') AND job_id IS NOT ? LIMIT 1",
                (contact_id, debt_ref, _ts(since), _ts(until), exclude_job)).fetchone()
        return row is not None

    def job_count(self) -> int:
        return self._count("jobs")

    # ------------------------------------------------------------ sessions --
    def save_session(self, session_id: str, channel: str, contact_id: str | None, created: datetime) -> None:
        with self._lock:
            self._conn.execute("INSERT INTO sessions(session_id, channel, contact_id, created_at) VALUES (?,?,?,?)",
                               (session_id, channel, contact_id, _ts(created)))

    def close_session(self, session_id: str, ended: datetime, disposition: str, reason_code: str, turns: int) -> None:
        with self._lock:
            self._conn.execute("UPDATE sessions SET ended_at=?, disposition=?, reason_code=?, turns=? WHERE session_id=?",
                               (_ts(ended), disposition, reason_code, turns, session_id))

    # ---------------------------------------------------------- settings ----
    def kill_switch_engaged(self) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key='kill_switch'").fetchone()
        return bool(row and row["value"] == "engaged")

    def set_kill_switch(self, engaged: bool) -> None:
        with self._lock:
            self._conn.execute("INSERT INTO settings(key, value) VALUES ('kill_switch', ?) "
                               "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                               ("engaged" if engaged else "released",))

    def ping(self) -> bool:
        with self._lock:
            return self._conn.execute("SELECT 1").fetchone()[0] == 1

    def close(self) -> None:
        with self._lock:
            self._conn.close()
