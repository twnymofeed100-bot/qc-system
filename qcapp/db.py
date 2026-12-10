#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Database layer: schema, connection, settings, audit log.

Phase one uses SQLite so the whole thing runs with no service to install.
Every table is written so it maps 1:1 onto PostgreSQL later (TEXT timestamps,
JSON stored as TEXT, no SQLite-only types).
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone

DB_PATH = os.environ.get("QC_DB", os.path.join(os.path.dirname(__file__), "qc.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS employees (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    display_name TEXT,
    username TEXT,
    phone TEXT,
    role TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS targets (
    id TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    name TEXT NOT NULL,
    aliases TEXT NOT NULL DEFAULT '[]',
    external_ref TEXT,
    employees TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    group_id TEXT,
    sender_json TEXT NOT NULL,
    body TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    edited INTEGER NOT NULL DEFAULT 0,
    edited_at TEXT,
    ingested_at TEXT NOT NULL,
    source TEXT NOT NULL,
    collected_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS posts (
    id TEXT PRIMARY KEY,
    target_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    post_type TEXT NOT NULL,
    caption TEXT,
    published_at TEXT,
    duration_s REAL,
    url TEXT,
    collected_at TEXT NOT NULL,
    complete INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL,
    raw_json TEXT
);

CREATE TABLE IF NOT EXISTS post_coverage (
    target_id TEXT NOT NULL,
    work_date TEXT NOT NULL,
    collected_at TEXT NOT NULL,
    complete INTEGER NOT NULL DEFAULT 0,
    source TEXT,
    note TEXT,
    PRIMARY KEY (target_id, work_date)
);

CREATE TABLE IF NOT EXISTS reports (
    id TEXT PRIMARY KEY,
    task_id TEXT,
    employee_id TEXT,
    work_date TEXT,
    message_id TEXT,
    submitted_at TEXT,
    payload_json TEXT NOT NULL,
    valid INTEGER NOT NULL DEFAULT 0,
    errors_json TEXT NOT NULL DEFAULT '[]',
    received_at TEXT NOT NULL,
    adopted INTEGER NOT NULL DEFAULT 0,
    late INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS days (
    work_date TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    frozen_at TEXT,
    sync_complete INTEGER NOT NULL DEFAULT 0,
    needs_review INTEGER NOT NULL DEFAULT 0,
    summary_json TEXT
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    ref_id TEXT,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL,
    claimed_at TEXT,
    lease_until TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    result_json TEXT,
    idempotency_key TEXT UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    error TEXT
);

CREATE TABLE IF NOT EXISTS caption_reviews (
    id TEXT PRIMARY KEY,
    post_id TEXT NOT NULL,
    idea_preserved INTEGER NOT NULL DEFAULT 1,
    check_json TEXT,
    verdict TEXT NOT NULL,
    risk_type TEXT,
    reason TEXT,
    alternatives_json TEXT NOT NULL DEFAULT '[]',
    by_agent TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    entity TEXT,
    detail TEXT
);

CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    trigger TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    steps_json TEXT NOT NULL DEFAULT '[]'
);
"""

DEFAULTS = {
    "collection_hour": "11",
    "collection_minute": "0",
    "timezone": "Africa/Cairo",
    "report_phrases": '["#تقرير", "تقرير", "التقرير اليومي", "تقرير الشغل", "Daily Report"]',
    "caption_interval_minutes": "120",
    "tags_time": "12:30",
    "post_fresh_hours": "6",
    "lease_minutes": "10",
    "long_video_seconds": "60",
    "tolerance": "0",
    "api_token": "",
    "group_id": "",
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init(path: str | None = None) -> sqlite3.Connection:
    global DB_PATH
    if path:
        DB_PATH = path
    conn = connect()
    conn.executescript(SCHEMA)
    for stmt in ("ALTER TABLE caption_reviews ADD COLUMN idea_preserved INTEGER NOT NULL DEFAULT 1",
                 "ALTER TABLE caption_reviews ADD COLUMN check_json TEXT",
                 "ALTER TABLE caption_reviews ADD COLUMN policy TEXT",
                 "ALTER TABLE caption_reviews ADD COLUMN problem_part TEXT"):
        try:
            conn.execute(stmt)
        except sqlite3.OperationalError:
            pass
    for k, v in DEFAULTS.items():
        conn.execute("INSERT OR IGNORE INTO settings(key, value, updated_at) VALUES (?,?,?)",
                     (k, v, now()))
    return conn


def get_setting(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str, actor: str = "system") -> None:
    conn.execute("INSERT INTO settings(key, value, updated_at) VALUES (?,?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                 (key, value, now()))
    audit(conn, actor, "setting.update", key, value)


def settings_map(conn: sqlite3.Connection) -> dict:
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings")}


def audit(conn: sqlite3.Connection, actor: str, action: str, entity: str | None = None,
          detail: str | None = None) -> None:
    conn.execute("INSERT INTO audit_log(at, actor, action, entity, detail) VALUES (?,?,?,?,?)",
                 (now(), actor, action, entity, detail))


def as_json(value) -> str:
    return json.dumps(value, ensure_ascii=False)
