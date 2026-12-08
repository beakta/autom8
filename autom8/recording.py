"""Opt-in SQLite recording. Tool payloads and conversation content are never stored."""

from contextlib import closing
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import sqlite3
from uuid import uuid4


AUTOM8_DATABASE_PATH = "~/.autom8/autom8.db"
RUN_STARTED = "run_started"
RUN_COMPLETED = "run_completed"
RUN_FAILED = "run_failed"
TOOL_CALL_STARTED = "tool_call_started"
TOOL_CALL_COMPLETED = "tool_call_completed"
TOOL_CALL_FAILED = "tool_call_failed"

logger = logging.getLogger("autom8.recording")

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, graph_id TEXT NOT NULL, graph_label TEXT NOT NULL, agent_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL, chat_id INTEGER NOT NULL, model TEXT NOT NULL,
    started_at TEXT NOT NULL, ended_at TEXT, event TEXT NOT NULL, error_type TEXT, cost_usd REAL,
    request_count INTEGER NOT NULL DEFAULT 0, last_request_at TEXT, execution_id TEXT
);
CREATE TABLE IF NOT EXISTS availability (
    run_id TEXT NOT NULL REFERENCES runs(id), request_index INTEGER NOT NULL,
    tool_key TEXT NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL, server TEXT,
    PRIMARY KEY (run_id, request_index, tool_key)
);
CREATE TABLE IF NOT EXISTS tool_calls (
    id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id), call_id TEXT NOT NULL,
    tool_key TEXT NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL, server TEXT,
    started_at TEXT NOT NULL, ended_at TEXT, event TEXT NOT NULL, error_type TEXT, duration_ms REAL
);
CREATE INDEX IF NOT EXISTS runs_graph_time ON runs(graph_id, started_at);
CREATE INDEX IF NOT EXISTS runs_execution ON runs(graph_id, execution_id);
CREATE INDEX IF NOT EXISTS calls_run ON tool_calls(run_id);
CREATE INDEX IF NOT EXISTS calls_tool ON tool_calls(tool_key, run_id);
"""


def database_path(path: str | None = None) -> Path:
    return Path(path or os.environ.get("AUTOM8_DATABASE_PATH", AUTOM8_DATABASE_PATH)).expanduser().resolve()


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class SQLiteRecorder:
    def __init__(self, enabled: bool = True):
        self.path = database_path()
        self._initialized = False
        self._disabled = not enabled

    def _initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise sqlite3.DatabaseError(f"Unsupported autom8 database version: {version}")
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(SCHEMA + "PRAGMA user_version = 1;")
        self._initialized = True

    def _write(self, operation):
        if self._disabled:
            return
        try:
            if not self._initialized:
                self._initialize()
        except (OSError, sqlite3.Error):
            self._disabled = True
            logger.warning("Autom8 recording is unavailable; this agent will continue without recording.", exc_info=True)
            return
        try:
            with closing(sqlite3.connect(self.path)) as connection, connection:
                connection.execute("PRAGMA foreign_keys = ON")
                operation(connection)
        except sqlite3.Error:
            logger.warning("Autom8 could not record an event; it was skipped.", exc_info=True)

    def start_run(self, graph_id, graph_label, agent_id, conversation_id, chat_id, model, execution_id: str | None = None) -> str:
        run_id = uuid4().hex
        self._write(lambda connection: connection.execute(
            "INSERT INTO runs (id, graph_id, graph_label, agent_id, conversation_id, chat_id, model, started_at, event, execution_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, graph_id, graph_label, agent_id, conversation_id, chat_id, model, timestamp(), RUN_STARTED, execution_id)))
        return run_id

    def finish_run(self, run_id, event, cost_usd=None, error_type=None):
        self._write(lambda connection: connection.execute(
            "UPDATE runs SET ended_at = ?, event = ?, cost_usd = ?, error_type = ? WHERE id = ?",
            (timestamp(), event, cost_usd, error_type, run_id)))

    def record_availability(self, run_id, tools):
        def write(connection):
            connection.execute("UPDATE runs SET request_count = request_count + 1, last_request_at = ? WHERE id = ?", (timestamp(), run_id))
            row = connection.execute("SELECT request_count FROM runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                return
            connection.executemany("INSERT INTO availability VALUES (?, ?, ?, ?, ?, ?)",
                                   [(run_id, row[0], tool["key"], tool["name"], tool["kind"], tool.get("server")) for tool in tools])
        self._write(write)

    def start_tool_call(self, run_id, call_id, tool) -> str:
        record_id = uuid4().hex
        self._write(lambda connection: connection.execute(
            "INSERT INTO tool_calls (id, run_id, call_id, tool_key, name, kind, server, started_at, event) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (record_id, run_id, call_id, tool["key"], tool["name"], tool["kind"], tool.get("server"), timestamp(), TOOL_CALL_STARTED)))
        return record_id

    def finish_tool_call(self, record_id, event, duration_ms=None, error_type=None):
        self._write(lambda connection: connection.execute(
            "UPDATE tool_calls SET ended_at = ?, event = ?, duration_ms = ?, error_type = ? WHERE id = ?",
            (timestamp(), event, duration_ms, error_type, record_id)))
