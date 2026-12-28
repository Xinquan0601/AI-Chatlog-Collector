from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .constants import (
    AGENT_DEFINITIONS,
    AGENT_MAP,
    DB_PATH,
    DEFAULT_AGENT_CONFIG,
    DEFAULT_SETTINGS,
)
from .paths import normalize_roots, username
from .utils import default_roots_for, json_dumps, json_loads, utc_now


SCHEMA = r"""
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agents (
    key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    vendor TEXT NOT NULL,
    description TEXT NOT NULL,
    color TEXT NOT NULL,
    icon TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    config_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'idle',
    status_message TEXT,
    last_scan_at TEXT,
    last_success_at TEXT,
    last_error_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_key TEXT NOT NULL REFERENCES agents(key) ON DELETE CASCADE,
    host_key TEXT NOT NULL DEFAULT 'local',
    external_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    project TEXT,
    model TEXT,
    cwd TEXT,
    started_at TEXT,
    ended_at TEXT,
    message_count INTEGER NOT NULL DEFAULT 0,
    user_message_count INTEGER NOT NULL DEFAULT 0,
    assistant_message_count INTEGER NOT NULL DEFAULT 0,
    tool_call_count INTEGER NOT NULL DEFAULT 0,
    tool_result_count INTEGER NOT NULL DEFAULT 0,
    event_count INTEGER NOT NULL DEFAULT 0,
    tokens_input INTEGER NOT NULL DEFAULT 0,
    tokens_output INTEGER NOT NULL DEFAULT 0,
    source_path TEXT,
    metadata_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(agent_key, external_id)
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_key TEXT NOT NULL REFERENCES agents(key) ON DELETE CASCADE,
    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    type TEXT NOT NULL CHECK(type IN ('user_message','assistant_message','tool_call','tool_result')),
    source_event_id TEXT,
    sequence INTEGER NOT NULL DEFAULT 0,
    timestamp TEXT,
    content TEXT,
    tool_name TEXT,
    tool_call_id TEXT,
    tool_status TEXT,
    tool_input_json TEXT,
    model TEXT,
    tokens_input INTEGER,
    tokens_output INTEGER,
    metadata_json TEXT,
    raw_json TEXT,
    fingerprint TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sessions_agent_time ON sessions(agent_key, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_time ON sessions(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project);
CREATE INDEX IF NOT EXISTS idx_events_session ON events(session_id, timestamp, sequence, id);
CREATE INDEX IF NOT EXISTS idx_events_agent_time ON events(agent_key, timestamp);
CREATE INDEX IF NOT EXISTS idx_events_type_time ON events(type, timestamp);
CREATE INDEX IF NOT EXISTS idx_events_tool ON events(tool_name);
CREATE INDEX IF NOT EXISTS idx_events_call ON events(tool_call_id);
-- Aggregates that used to walk the table for every agent now read a covering
-- index instead: (agent_key, type) plus the token/session columns keeps the
-- per-agent roll-ups inside the index, and the time-first index serves the
-- daily trend buckets without a temporary b-tree.
CREATE INDEX IF NOT EXISTS idx_events_agent_rollup ON events(agent_key, type, timestamp, tokens_input, tokens_output, session_id);
CREATE INDEX IF NOT EXISTS idx_events_time_agent_type ON events(timestamp, agent_key, type);
-- Whole-archive totals (analytics "all time", overview KPIs) scan every row;
-- this covering index keeps that scan off the table pages.
CREATE INDEX IF NOT EXISTS idx_events_scan ON events(type, tool_status, session_id, tokens_input, tokens_output);
-- Tool call/result statistics are computed from the tool rows only.
CREATE INDEX IF NOT EXISTS idx_events_tool_call ON events(tool_name, tool_status) WHERE type = 'tool_call';
CREATE INDEX IF NOT EXISTS idx_events_tool_result ON events(tool_status) WHERE type = 'tool_result';

CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_key TEXT NOT NULL REFERENCES agents(key) ON DELETE CASCADE,
    path TEXT NOT NULL,
    source_type TEXT NOT NULL DEFAULT 'jsonl',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    mtime_ns INTEGER NOT NULL DEFAULT 0,
    cursor_json TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    last_error TEXT,
    last_synced_at TEXT,
    events_imported INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(agent_key, path)
);
CREATE INDEX IF NOT EXISTS idx_sources_agent ON sources(agent_key, status);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_key TEXT NOT NULL REFERENCES agents(key) ON DELETE CASCADE,
    trigger TEXT NOT NULL DEFAULT 'manual',
    status TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    progress INTEGER NOT NULL DEFAULT 0,
    message TEXT,
    stats_json TEXT,
    error TEXT,
    queued_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_agent ON jobs(agent_key, id DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, id DESC);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    salt TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'viewer' CHECK(role IN ('admin','viewer')),
    active INTEGER NOT NULL DEFAULT 1,
    must_change_password INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_login_at TEXT
);

CREATE TABLE IF NOT EXISTS web_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    ip TEXT,
    user_agent TEXT
);
CREATE INDEX IF NOT EXISTS idx_web_sessions_user ON web_sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_web_sessions_expiry ON web_sessions(expires_at);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT,
    action TEXT NOT NULL,
    target TEXT,
    detail_json TEXT,
    ip TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(created_at DESC);

CREATE TABLE IF NOT EXISTS system_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    level TEXT NOT NULL DEFAULT 'info',
    module TEXT NOT NULL,
    message TEXT NOT NULL,
    detail_json TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_logs_created ON system_logs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_logs_level ON system_logs(level, created_at DESC);

CREATE TABLE IF NOT EXISTS backups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT NOT NULL,
    path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ready',
    note TEXT,
    created_by TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_backups_created ON backups(created_at DESC);

-- Legacy chatlog import runs.  Kept outside jobs because an import is not tied
-- to a single agent and may be resumed after a restart.
CREATE TABLE IF NOT EXISTS import_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_path TEXT NOT NULL,
    source_label TEXT,
    status TEXT NOT NULL DEFAULT 'queued',
    options_json TEXT NOT NULL DEFAULT '{}',
    total_sessions INTEGER NOT NULL DEFAULT 0,
    total_messages INTEGER NOT NULL DEFAULT 0,
    processed_sessions INTEGER NOT NULL DEFAULT 0,
    imported_sessions INTEGER NOT NULL DEFAULT 0,
    skipped_sessions INTEGER NOT NULL DEFAULT 0,
    imported_events INTEGER NOT NULL DEFAULT 0,
    duplicate_events INTEGER NOT NULL DEFAULT 0,
    skipped_messages INTEGER NOT NULL DEFAULT 0,
    cursor_session_pk INTEGER NOT NULL DEFAULT 0,
    errors_json TEXT,
    warnings_json TEXT,
    summary_json TEXT,
    created_by TEXT,
    started_at TEXT,
    finished_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_import_runs_status ON import_runs(status, id DESC);

-- Mode B hub-and-spoke SSH sync.  Credentials live encrypted in secret_enc;
-- public API helpers never expose it, only boolean "has_*" flags.
CREATE TABLE IF NOT EXISTS remote_hosts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    host_key TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    hostname TEXT NOT NULL,
    port INTEGER NOT NULL DEFAULT 22,
    username TEXT NOT NULL,
    auth_type TEXT NOT NULL DEFAULT 'key_file' CHECK(auth_type IN ('key_file','key_content','password','agent')),
    key_path TEXT,
    secret_enc TEXT,
    host_fingerprint TEXT,
    remote_db_path TEXT NOT NULL DEFAULT '~/AI-Chatlog-Collector/data/agenttrail.db',
    enabled INTEGER NOT NULL DEFAULT 1,
    auto_sync INTEGER NOT NULL DEFAULT 1,
    interval_minutes INTEGER NOT NULL DEFAULT 30,
    cursor_json TEXT,
    status TEXT NOT NULL DEFAULT 'idle',
    status_message TEXT,
    last_test_at TEXT,
    last_synced_at TEXT,
    last_success_at TEXT,
    last_error_at TEXT,
    last_error TEXT,
    sessions_synced INTEGER NOT NULL DEFAULT 0,
    events_synced INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_remote_hosts_enabled ON remote_hosts(enabled, auto_sync);

CREATE TABLE IF NOT EXISTS remote_sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    host_key TEXT NOT NULL REFERENCES remote_hosts(host_key) ON DELETE CASCADE,
    trigger TEXT NOT NULL DEFAULT 'manual',
    status TEXT NOT NULL DEFAULT 'queued',
    progress INTEGER NOT NULL DEFAULT 0,
    message TEXT,
    sessions_seen INTEGER NOT NULL DEFAULT 0,
    sessions_synced INTEGER NOT NULL DEFAULT 0,
    events_seen INTEGER NOT NULL DEFAULT 0,
    events_inserted INTEGER NOT NULL DEFAULT 0,
    events_updated INTEGER NOT NULL DEFAULT 0,
    duplicates INTEGER NOT NULL DEFAULT 0,
    skipped_agents INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    stats_json TEXT,
    created_by TEXT,
    started_at TEXT,
    finished_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_remote_sync_runs_host ON remote_sync_runs(host_key, id DESC);
CREATE INDEX IF NOT EXISTS idx_remote_sync_runs_status ON remote_sync_runs(status, id DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_remote_sync_runs_active ON remote_sync_runs(host_key) WHERE status IN ('queued','running');
"""


def connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    path = Path(db_path or DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15)
    conn.row_factory = sqlite3.Row
    # journal_mode is persistent, so it is only set when the file is created;
    # the rest tune the read path for a 100k+ event archive.
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    if str(mode).lower() != "wal":
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA cache_size=-32768")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA mmap_size=268435456")
    return conn


@contextmanager
def connection(db_path: str | Path | None = None) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


PATH_MIGRATION_KEY = "paths_user_wildcard_v1"


def migrate_agent_roots(conn: sqlite3.Connection) -> dict[str, Any]:
    """Convert stored collection roots to the current user's portable form.

    Existing databases created by an earlier build (or on another workstation)
    contain absolute paths such as "C:/Users/Administrator/.claude/projects".
    They are rewritten to "~/.claude/projects" so the same archive keeps
    working for the account that is running now.  The first run also appends
    newly introduced default roots (for example Codex archived sessions).
    """
    applied = get_setting(conn, PATH_MIGRATION_KEY, None)
    now = utc_now()
    changed = 0
    added: list[str] = []
    for row in conn.execute("SELECT key, config_json FROM agents").fetchall():
        config = json_loads(row["config_json"], {})
        if not isinstance(config, dict):
            continue
        raw_roots = config.get("roots")
        if not isinstance(raw_roots, list):
            continue
        original = [str(item) for item in raw_roots]
        roots = normalize_roots(original)
        if not applied:
            definition = AGENT_MAP.get(row["key"])
            if definition:
                known = {os.path.normcase(item) for item in roots}
                for default_root in default_roots_for(definition):
                    if os.path.normcase(default_root) not in known:
                        roots.append(default_root)
                        added.append(f"{row['key']}:{default_root}")
        if roots != original:
            config["roots"] = roots
            conn.execute(
                "UPDATE agents SET config_json = ?, updated_at = ? WHERE key = ?",
                (json_dumps(config), now, row["key"]),
            )
            changed += 1
    if not applied:
        set_setting(conn, PATH_MIGRATION_KEY, {"version": 1, "user": username(), "at": now})
    return {"agents": changed, "added_roots": added, "user": username()}


TIMESTAMP_FORMAT_KEY = "events_timestamp_ms_v1"


def normalize_event_timestamps(conn: sqlite3.Connection) -> int:
    """Rewrite legacy event timestamps to UTC with millisecond precision.

    Export filters compare ISO strings lexicographically, so rows stored as
    "...:00Z" (seconds) and bounds normalized to "...:00.000Z" would disagree at
    the closed boundary. Runs once per database, guarded by a settings key.
    """
    if get_setting(conn, TIMESTAMP_FORMAT_KEY, None):
        return 0
    normalized = "strftime('%Y-%m-%dT%H:%M:%fZ', timestamp)"
    cursor = conn.execute(
        f"""UPDATE events SET timestamp = {normalized}
            WHERE timestamp IS NOT NULL
              AND {normalized} IS NOT NULL
              AND timestamp <> {normalized}"""
    )
    changed = max(cursor.rowcount, 0)
    set_setting(conn, TIMESTAMP_FORMAT_KEY, {"version": 1, "rows": changed, "at": utc_now()})
    return changed


STATS_VERSION_KEY = "db_stats_version"
STATS_VERSION = 2


def _refresh_planner_stats(conn: sqlite3.Connection) -> None:
    """Analyse the archive once after a schema upgrade changed the indexes.

    Without statistics SQLite keeps choosing the small (type, timestamp) index
    for grouped scans and falls back to row lookups for the wide covering
    indexes, which costs an order of magnitude on overview/analytics queries.
    Index definitions also only take effect here: CREATE INDEX IF NOT EXISTS
    keeps whatever columns an older build created, so a bumped version drops
    and rebuilds the roll-up index before analysing.
    """
    version = int(get_setting(conn, STATS_VERSION_KEY, 0) or 0)
    if version == STATS_VERSION:
        return
    if version < 2:
        conn.executescript("DROP INDEX IF EXISTS idx_events_agent_rollup;")
        conn.executescript(SCHEMA)
    conn.executescript("ANALYZE;")
    set_setting(conn, STATS_VERSION_KEY, STATS_VERSION)


def _migrate_sessions_host_key(conn: sqlite3.Connection) -> None:
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(sessions)")}
    if "host_key" not in columns:
        conn.execute("ALTER TABLE sessions ADD COLUMN host_key TEXT NOT NULL DEFAULT 'local'")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sessions_host ON sessions(host_key, started_at DESC)"
    )


def init_db(db_path: str | Path | None = None) -> None:
    with connection(db_path) as conn:
        conn.executescript(SCHEMA)
        _migrate_sessions_host_key(conn)
        now = utc_now()
        for definition in AGENT_DEFINITIONS:
            existing = conn.execute("SELECT key FROM agents WHERE key = ?", (definition["key"],)).fetchone()
            if existing:
                continue
            config = dict(DEFAULT_AGENT_CONFIG)
            config["roots"] = default_roots_for(definition)
            config["patterns"] = list(definition.get("patterns") or ["*.jsonl"])
            conn.execute(
                """INSERT INTO agents
                (key, name, vendor, description, color, icon, enabled, config_json,
                 status, status_message, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, 'idle', '等待首次同步', ?, ?)""",
                (
                    definition["key"], definition["name"], definition["vendor"],
                    definition["description"], definition["color"], definition["icon"],
                    json_dumps(config), now, now,
                ),
            )
        for key, value in DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings(key, value_json, updated_at) VALUES (?, ?, ?)",
                (key, json_dumps(value), now),
            )
        # Existing archives still hold the old 200000 row cap.  Exports are now
        # unlimited by default, so rewrite only the untouched old default once.
        if get_setting(conn, "export_limit_unlimited_v1") is not True:
            if get_setting(conn, "export_max_rows") == 200000:
                set_setting(conn, "export_max_rows", 0)
            set_setting(conn, "export_limit_unlimited_v1", True)
        normalized = normalize_event_timestamps(conn)
        if normalized:
            log_system(conn, "info", "storage", f"已统一 {normalized} 条事件的时间精度", {"rows": normalized})
        _refresh_planner_stats(conn)
        migration = migrate_agent_roots(conn)
        if migration["agents"]:
            log_system(
                conn, "info", "paths",
                f"采集路径已按当前用户 {migration['user']} 通配，更新 {migration['agents']} 个 Agent",
                {"added_roots": migration["added_roots"]},
            )


def get_settings(conn: sqlite3.Connection) -> dict[str, Any]:
    result = dict(DEFAULT_SETTINGS)
    for row in conn.execute("SELECT key, value_json FROM settings"):
        result[row["key"]] = json_loads(row["value_json"], DEFAULT_SETTINGS.get(row["key"]))
    return result


def get_setting(conn: sqlite3.Connection, key: str, fallback: Any = None) -> Any:
    row = conn.execute("SELECT value_json FROM settings WHERE key = ?", (key,)).fetchone()
    if not row:
        return DEFAULT_SETTINGS.get(key, fallback)
    return json_loads(row["value_json"], fallback)


def set_setting(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute(
        """INSERT INTO settings(key, value_json, updated_at) VALUES (?, ?, ?)
           ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at""",
        (key, json_dumps(value), utc_now()),
    )


def update_settings(conn: sqlite3.Connection, values: dict[str, Any]) -> dict[str, Any]:
    for key, value in values.items():
        if key in DEFAULT_SETTINGS:
            set_setting(conn, key, value)
    return get_settings(conn)


def log_system(
    conn: sqlite3.Connection,
    level: str,
    module: str,
    message: str,
    detail: Any = None,
) -> None:
    conn.execute(
        "INSERT INTO system_logs(level, module, message, detail_json, created_at) VALUES (?, ?, ?, ?, ?)",
        (level, module, message, json_dumps(detail) if detail is not None else None, utc_now()),
    )
    conn.commit()


def log_audit(
    conn: sqlite3.Connection,
    username: str | None,
    action: str,
    target: str | None = None,
    detail: Any = None,
    ip: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO audit_logs(username, action, target, detail_json, ip, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (username, action, target, json_dumps(detail) if detail is not None else None, ip, utc_now()),
    )


def agent_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    config = json_loads(row["config_json"], {})
    return {
        "key": row["key"],
        "name": row["name"],
        "vendor": row["vendor"],
        "description": row["description"],
        "color": row["color"],
        "icon": row["icon"],
        "enabled": bool(row["enabled"]),
        "config": config,
        "roots": config.get("roots", []),
        "patterns": config.get("patterns", []),
        "auto_sync": bool(config.get("auto_sync", True)),
        "interval_minutes": int(config.get("interval_minutes", 30)),
        "max_attempts": int(config.get("max_attempts", 3)),
        "status": row["status"],
        "status_message": row["status_message"],
        "last_scan_at": row["last_scan_at"],
        "last_success_at": row["last_success_at"],
        "last_error_at": row["last_error_at"],
    }


def get_agent(conn: sqlite3.Connection, key: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM agents WHERE key = ?", (key,)).fetchone()
    return agent_row_to_dict(row) if row else None


def list_agents(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM agents ORDER BY rowid").fetchall()
    return [agent_row_to_dict(row) for row in rows]


def table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    result = {}
    for table in ("sessions", "events", "sources", "jobs", "users", "backups", "remote_hosts"):
        result[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    return result


def _connection_db_path(conn: sqlite3.Connection) -> str | None:
    try:
        for row in conn.execute("PRAGMA database_list"):
            if row["name"] == "main":
                return row["file"] or None
    except sqlite3.Error:
        pass
    return None


def get_remote_host_row(conn: sqlite3.Connection, host_key: str) -> dict[str, Any] | None:
    """Internal raw row including secret_enc; never return this to the HTTP layer."""
    row = conn.execute("SELECT * FROM remote_hosts WHERE host_key = ?", (host_key,)).fetchone()
    return dict(row) if row else None


def public_remote_host(row: sqlite3.Row | dict[str, Any] | None, db_path: str | Path | None = None) -> dict[str, Any] | None:
    """Strip encrypted credentials and expose only boolean "has_*" flags."""
    if row is None:
        return None
    item = dict(row)
    secret_enc = item.pop("secret_enc", None)
    flags = {"has_password": False, "has_passphrase": False, "has_key_content": False}
    if secret_enc:
        try:
            from .ssh_sync import secret_flags
            flags = secret_flags(secret_enc, db_path=db_path)
        except Exception:
            pass
    item.update(flags)
    item["enabled"] = bool(item.get("enabled"))
    item["auto_sync"] = bool(item.get("auto_sync"))
    item["port"] = int(item.get("port") or 22)
    item["interval_minutes"] = int(item.get("interval_minutes") or 30)
    item["sessions_synced"] = int(item.get("sessions_synced") or 0)
    item["events_synced"] = int(item.get("events_synced") or 0)
    item["cursor"] = json_loads(item.get("cursor_json"), {}) or {}
    return item


def list_remote_hosts(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    db_path = _connection_db_path(conn)
    rows = conn.execute("SELECT * FROM remote_hosts ORDER BY id").fetchall()
    return [public_remote_host(row, db_path=db_path) for row in rows]


def get_remote_host(conn: sqlite3.Connection, host_key: str) -> dict[str, Any] | None:
    row = get_remote_host_row(conn, host_key)
    return public_remote_host(row, db_path=_connection_db_path(conn)) if row else None
