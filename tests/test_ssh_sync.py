from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from chatvault import ssh_sync
from chatvault.db import connection, get_remote_host_row, init_db
from chatvault.ingestion import import_batch
from chatvault.jobs import JobManager
from chatvault.ssh_sync import (
    SecretError,
    SshSyncError,
    SshTransport,
    decrypt_secret,
    encrypt_secret,
    list_sync_runs,
    probe_remote_host,
    reset_host_cursor,
    secret_flags,
    sync_remote_host,
    validate_fingerprint,
)
from chatvault.utils import json_loads, utc_now, utc_now_precise


def insert_host(
    db_path: Path,
    host_key: str = "spoke",
    remote_db_path: str = "",
    *,
    fingerprint: str | None = None,
    password: str | None = "spoke-password",
    enabled: int = 1,
    auto_sync: int = 1,
    interval_minutes: int = 30,
    last_success_at: str | None = None,
) -> None:
    secret_enc = encrypt_secret({"password": password}, db_path=db_path) if password else None
    now = utc_now()
    with connection(db_path) as conn:
        conn.execute(
            """INSERT INTO remote_hosts(
                   host_key, name, hostname, port, username, auth_type, key_path, secret_enc,
                   host_fingerprint, remote_db_path, enabled, auto_sync, interval_minutes,
                   status, status_message, last_success_at, created_at, updated_at
               ) VALUES (?, ?, 'spoke.local', 22, 'spoke', ?, ?, ?, ?, ?, ?, ?, ?,
                         'idle', '等待测试连接', ?, ?, ?)""",
            (
                host_key, f"Spoke {host_key}", "password" if password else "key_file",
                None if password else "~/.ssh/id_ed25519", secret_enc, fingerprint,
                remote_db_path, enabled, auto_sync, interval_minutes,
                last_success_at, now, now,
            ),
        )
        conn.commit()


def local_factory(spoke_path: Path, fingerprint: str = "SHA256:local-test"):
    """Build a transport factory that executes the real remote scripts locally."""

    class LocalTransport(SshTransport):
        def __init__(self, host, secret=None, **kwargs):
            super().__init__(host, secret, **kwargs)
            self.fingerprint = fingerprint
            self.calls: list[tuple[str, dict]] = []

        def run_python(self, script: str, payload: dict) -> bytes:
            self.calls.append((script, dict(payload)))
            request = dict(payload)
            if not str(request.get("db_path") or "").strip():
                request["db_path"] = str(spoke_path)
            proc = subprocess.run(
                [sys.executable, "-c", script],
                input=json.dumps(request, ensure_ascii=False).encode("utf-8"),
                capture_output=True,
                timeout=60,
                shell=False,
            )
            if proc.returncode != 0:
                raise SshSyncError(proc.stderr.decode("utf-8", "replace").strip() or "remote script failed")
            return proc.stdout

    def factory(host, secret=None, **kwargs):
        return LocalTransport(host, secret, **kwargs)

    return factory


class SshSyncTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.hub_db = self.root / "hub.db"
        self.spoke_db = self.root / "spoke.db"
        init_db(self.hub_db)
        init_db(self.spoke_db)
        self._saved_master = os.environ.pop("AGENTTRAIL_MASTER_KEY", None)

    def tearDown(self):
        if self._saved_master is not None:
            os.environ["AGENTTRAIL_MASTER_KEY"] = self._saved_master
        else:
            os.environ.pop("AGENTTRAIL_MASTER_KEY", None)
        self.temp.cleanup()

    def import_spoke(self, agent_key: str, sessions: list[dict], events: list[dict]) -> None:
        with connection(self.spoke_db) as conn:
            import_batch(conn, agent_key, {
                "source_path": f"spoke-{agent_key}.jsonl",
                "sessions": sessions,
                "events": events,
                "errors": [],
            })
            conn.commit()


class SecretTests(SshSyncTestCase):
    def test_secret_roundtrip_flags_and_tamper_detection(self):
        payload = {"password": "p@ssw0rd!", "passphrase": "key-pass", "private_key": "PRIVATE"}
        token = encrypt_secret(payload, db_path=self.hub_db)
        self.assertTrue(token.startswith(("v1:", "fernet:")))
        self.assertNotIn("p@ssw0rd!", token)
        self.assertNotIn("PRIVATE", token)
        self.assertEqual(decrypt_secret(token, db_path=self.hub_db), payload)
        flags = secret_flags(token, db_path=self.hub_db)
        self.assertEqual(flags, {"has_password": True, "has_passphrase": True, "has_key_content": True})

        if token.startswith("v1:"):
            prefix, nonce, ciphertext, mac = token.split(":")
            replacement = "A" if ciphertext[-1] != "A" else "B"
            tampered = ":".join([prefix, nonce, ciphertext[:-1] + replacement, mac])
            tampered_mac = ":".join([prefix, nonce, ciphertext, mac[:-2] + ("AA" if mac[-2:] != "AA" else "BB")])
            for broken in (tampered, tampered_mac, "v1:bad:format", "unknown:value"):
                with self.assertRaises(SecretError):
                    decrypt_secret(broken, db_path=self.hub_db)
        else:
            broken = token[:-2] + ("AA" if not token.endswith("AA") else "BB")
            with self.assertRaises(SecretError):
                decrypt_secret(broken, db_path=self.hub_db)

        # A different master key must reject the ciphertext.
        other_db = self.root / "other" / "hub.db"
        init_db(other_db)
        with self.assertRaises(SecretError):
            decrypt_secret(token, db_path=other_db)

    def test_master_key_environment_variable(self):
        env_key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
        os.environ["AGENTTRAIL_MASTER_KEY"] = env_key
        token = encrypt_secret({"password": "from-env"}, db_path=self.root / "a" / "a.db")
        self.assertEqual(
            decrypt_secret(token, db_path=self.root / "b" / "b.db"),
            {"password": "from-env"},
        )
        self.assertFalse((self.root / "a" / ".secret_key").exists())


class ProbeAndFingerprintTests(SshSyncTestCase):
    def test_probe_returns_metadata_and_fingerprint(self):
        self.import_spoke(
            "codex",
            [{"external_id": "probe-1", "title": "Probe", "started_at": "2026-11-03T01:00:00Z"}],
            [{"session_external_id": "probe-1", "type": "user_message", "source_event_id": "u1", "sequence": 1, "timestamp": "2026-11-03T01:00:00Z", "content": "hello"}],
        )
        insert_host(self.hub_db, remote_db_path=str(self.spoke_db))
        with connection(self.hub_db) as conn:
            host = get_remote_host_row(conn, "spoke")
        result = probe_remote_host(
            host,
            db_path=self.hub_db,
            transport_factory=local_factory(self.spoke_db),
        )
        self.assertEqual(result["fingerprint"], "SHA256:local-test")
        self.assertEqual(result["sessions_count"], 1)
        self.assertEqual(result["events_count"], 1)
        self.assertEqual(result["pending_sessions"], 1)
        self.assertEqual(result["agents"], ["codex"])
        self.assertEqual(Path(result["resolved_db_path"]), self.spoke_db.resolve())
        self.assertGreater(result["size_bytes"], 0)
        self.assertTrue(result["python_version"])

        transport = local_factory(self.spoke_db)(host)
        with transport:
            output = transport.run_python(ssh_sync.REMOTE_PROBE_SCRIPT, {
                "db_path": str(self.spoke_db),
                "after_updated_at": "2999-01-01T00:00:00Z",
                "after_session_id": 0,
            })
        future = ssh_sync._decode_remote_output(output)
        self.assertEqual(future["pending_sessions"], 0)

    def test_tofu_and_fingerprint_mismatch(self):
        self.import_spoke(
            "codex",
            [{"external_id": "tofu-1", "title": "TOFU", "started_at": "2026-11-03T01:00:00Z"}],
            [{"session_external_id": "tofu-1", "type": "user_message", "source_event_id": "u1", "sequence": 1, "timestamp": "2026-11-03T01:00:00Z", "content": "hello"}],
        )
        insert_host(self.hub_db, remote_db_path=str(self.spoke_db), fingerprint=None)
        stats = sync_remote_host(
            "spoke", db_path=self.hub_db, transport_factory=local_factory(self.spoke_db),
        )
        self.assertEqual(stats["events_inserted"], 1)
        with connection(self.hub_db) as conn:
            host = get_remote_host_row(conn, "spoke")
            self.assertEqual(host["host_fingerprint"], "SHA256:local-test")
            self.assertEqual(host["status"], "ok")
            self.assertIsNotNone(host["last_success_at"])
            sessions = conn.execute("SELECT host_key, external_id FROM sessions").fetchall()
            self.assertEqual([(row["host_key"], row["external_id"]) for row in sessions], [("spoke", "tofu-1")])

        # Saved fingerprint mismatch is rejected by both probe and sync.
        with connection(self.hub_db) as conn:
            conn.execute(
                "UPDATE remote_hosts SET host_fingerprint = 'SHA256:changed' WHERE host_key = 'spoke'"
            )
            conn.commit()
            host = get_remote_host_row(conn, "spoke")
        with self.assertRaises(SshSyncError) as ctx:
            probe_remote_host(host, db_path=self.hub_db, transport_factory=local_factory(self.spoke_db))
        self.assertIn("指纹", str(ctx.exception))
        with self.assertRaises(SshSyncError):
            sync_remote_host("spoke", db_path=self.hub_db, transport_factory=local_factory(self.spoke_db))
        with connection(self.hub_db) as conn:
            host = get_remote_host_row(conn, "spoke")
            self.assertEqual(host["status"], "error")
            self.assertEqual(host["status_message"], "连接远程主机失败")
            runs = list_sync_runs(conn, "spoke")
            self.assertEqual(runs[0]["status"], "failed")
            self.assertEqual(runs[0]["message"], "连接远程主机失败")
            self.assertIn("连接远程主机失败", runs[0]["error"])
            self.assertIn("指纹", runs[0]["error"])
        with self.assertRaises(SshSyncError):
            validate_fingerprint("SHA256:a", "SHA256:b")
        validate_fingerprint("SHA256:a", "SHA256:a")
        validate_fingerprint(None, "SHA256:a")

    def test_openssh_cli_transport_strict_args(self):
        key_file = self.root / "id_ed25519"
        key_file.write_text("dummy-key", encoding="utf-8")
        host = {
            "hostname": "spoke.local",
            "port": 2222,
            "username": "spoke",
            "auth_type": "key_file",
            "key_path": str(key_file),
            "host_fingerprint": None,
        }
        transport = ssh_sync.OpenSshCliTransport(host, {}, db_path=self.hub_db, timeout=10)
        captured: dict = {}
        original_which = ssh_sync.shutil.which
        original_scan = ssh_sync._scan_host_keys
        original_run = ssh_sync.subprocess.run

        def fake_which(name):
            return "ssh" if name == "ssh" else None

        def fake_run(command, **kwargs):
            captured["command"] = list(command)
            captured["kwargs"] = dict(kwargs)

            class Result:
                returncode = 0
                stdout = b"ok"
                stderr = b""

            return Result()

        ssh_sync.shutil.which = fake_which
        ssh_sync._scan_host_keys = lambda hostname, port, timeout: ([], [])
        ssh_sync.subprocess.run = fake_run
        try:
            with transport:
                output = transport.run_python("print('remote')", {"db_path": "/tmp/spoke.db"})
            self.assertEqual(output, b"ok")
        finally:
            ssh_sync.shutil.which = original_which
            ssh_sync._scan_host_keys = original_scan
            ssh_sync.subprocess.run = original_run
        command = captured["command"]
        self.assertEqual(command[0], "ssh")
        self.assertIn("-T", command)
        self.assertIn("BatchMode=yes", command)
        self.assertIn("ConnectTimeout=10", command)
        self.assertIn("IdentitiesOnly=yes", command)
        self.assertIn("-p", command)
        self.assertIn("2222", command)
        self.assertIn(f"{key_file}", command)
        self.assertIn("spoke@spoke.local", command)
        self.assertEqual(command[-3:-1], ["python3", "-c"])
        self.assertNotIn("/tmp/spoke.db", " ".join(command))
        self.assertIs(captured["kwargs"]["shell"], False)
        self.assertEqual(json.loads(captured["kwargs"]["input"].decode("utf-8")), {"db_path": "/tmp/spoke.db"})

    def test_missing_paramiko_has_clear_error(self):
        original = ssh_sync._paramiko_available
        ssh_sync._paramiko_available = lambda: False
        try:
            with self.assertRaises(SshSyncError) as ctx:
                ssh_sync.create_transport(
                    {"auth_type": "password", "hostname": "example", "username": "u", "port": 22},
                    {"password": "secret"},
                )
            self.assertIn("paramiko", str(ctx.exception))
            with self.assertRaises(SshSyncError) as ctx:
                ssh_sync.create_transport(
                    {"auth_type": "key_content", "hostname": "example", "username": "u", "port": 22},
                    {"private_key": "KEY"},
                )
            self.assertIn("paramiko", str(ctx.exception))
        finally:
            ssh_sync._paramiko_available = original


class RemoteSyncTests(SshSyncTestCase):
    def test_paginated_multi_batch_pull(self):
        codex_sessions = []
        codex_events = []
        for index in range(55):
            sid = f"codex-{index:03d}"
            ts = f"2026-11-03T01:{index // 60:02d}:{index % 60:02d}Z"
            codex_sessions.append({"external_id": sid, "title": f"Codex {index}", "project": "demo", "started_at": ts})
            codex_events.append({
                "session_external_id": sid, "type": "user_message", "source_event_id": f"u-{index}",
                "sequence": 1, "timestamp": ts, "content": f"codex message {index}",
            })
        claude_sessions = []
        claude_events = []
        for index in range(3):
            sid = f"claude-{index}"
            ts = f"2026-11-03T02:00:0{index}Z"
            claude_sessions.append({"external_id": sid, "title": f"Claude {index}", "started_at": ts})
            claude_events.append({
                "session_external_id": sid, "type": "assistant_message", "source_event_id": f"a-{index}",
                "sequence": 1, "timestamp": ts, "content": f"claude reply {index}",
            })
        self.import_spoke("codex", codex_sessions, codex_events)
        self.import_spoke("claudecode", claude_sessions, claude_events)
        insert_host(self.hub_db, remote_db_path=str(self.spoke_db))

        progress_calls: list[tuple[int, str]] = []
        stats = sync_remote_host(
            "spoke",
            db_path=self.hub_db,
            transport_factory=local_factory(self.spoke_db),
            progress=lambda value, message: progress_calls.append((value, message)),
        )
        self.assertEqual(stats["pages"], 2)
        self.assertEqual(stats["sessions_seen"], 58)
        self.assertEqual(stats["sessions_synced"], 58)
        self.assertEqual(stats["events_seen"], 58)
        self.assertEqual(stats["events_inserted"], 58)
        self.assertEqual(stats["events_updated"], 0)
        self.assertEqual(stats["skipped_agents"], 0)
        self.assertEqual(stats["errors"], [])
        self.assertTrue(progress_calls)
        self.assertEqual(progress_calls[-1][0], 100)
        self.assertIn("正在探测远端档案库", progress_calls[0][1])
        self.assertIn("本次待拉取 58 个会话", progress_calls[1][1])
        self.assertEqual(progress_calls[-1][1], "同步完成 · 新增 58 会话 / 58 事件 · 更新 0 事件")
        page_values = [value for value, _ in progress_calls if 12 < value < 100]
        self.assertTrue(page_values)
        self.assertEqual(page_values, sorted(page_values))

        with connection(self.hub_db) as conn:
            total = conn.execute("SELECT COUNT(*) FROM sessions WHERE host_key = 'spoke'").fetchone()[0]
            events = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            self.assertEqual(total, 58)
            self.assertEqual(events, 58)
            agents = {row[0] for row in conn.execute("SELECT DISTINCT agent_key FROM sessions")}
            self.assertEqual(agents, {"codex", "claudecode"})
            host = get_remote_host_row(conn, "spoke")
            self.assertEqual(host["sessions_synced"], 58)
            self.assertEqual(host["events_synced"], 58)
            cursor = json_loads(host["cursor_json"], {})
            self.assertTrue(cursor.get("after_updated_at"))
            self.assertGreater(cursor.get("after_session_id") or 0, 0)
            runs = list_sync_runs(conn, "spoke")
            self.assertEqual(runs[0]["status"], "success")
            self.assertEqual(runs[0]["progress"], 100)
            self.assertEqual(runs[0]["sessions_seen"], 58)
            self.assertEqual(runs[0]["events_inserted"], 58)
            self.assertEqual(runs[0]["stats"]["pages"], 2)
            logs = conn.execute(
                "SELECT COUNT(*) FROM system_logs WHERE module = 'ssh_sync' AND level = 'info'"
            ).fetchone()[0]
            self.assertEqual(logs, 1)

        # Idempotent re-sync: nothing new, cursor unchanged.
        with connection(self.hub_db) as conn:
            cursor_before = get_remote_host_row(conn, "spoke")["cursor_json"]
        second_calls: list[tuple[int, str]] = []
        second = sync_remote_host(
            "spoke", db_path=self.hub_db, transport_factory=local_factory(self.spoke_db),
            progress=lambda value, message: second_calls.append((value, message)),
        )
        self.assertEqual(second["pages"], 0)
        self.assertEqual(second["sessions_seen"], 0)
        self.assertEqual(second["events_inserted"], 0)
        self.assertEqual(second["events_updated"], 0)
        self.assertEqual(second["duplicates"], 0)
        self.assertEqual(second_calls[-1], (100, "已是最新 · 连接正常，无新增会话"))
        self.assertTrue(any("无待拉取会话" in message for _, message in second_calls))
        with connection(self.hub_db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 58)
            host_after = get_remote_host_row(conn, "spoke")
            self.assertEqual(host_after["cursor_json"], cursor_before)
            self.assertEqual(host_after["status"], "ok")
            self.assertEqual(host_after["status_message"], "已是最新 · 连接正常，无新增会话")
            self.assertEqual(host_after["last_error"], None)
            latest_run = list_sync_runs(conn, "spoke", limit=1)[0]
            self.assertEqual(latest_run["status"], "success")
            self.assertEqual(latest_run["progress"], 100)
            self.assertEqual(latest_run["message"], "已是最新 · 连接正常，无新增会话")

    def test_multi_page_progress_moves_beyond_nine_pages(self):
        sessions = []
        events = []
        for index in range(12):
            sid = f"codex-p{index:02d}"
            ts = f"2026-11-03T03:00:{index:02d}Z"
            sessions.append({"external_id": sid, "title": f"Page {index}", "started_at": ts})
            events.append({
                "session_external_id": sid, "type": "user_message", "source_event_id": f"p-{index}",
                "sequence": 1, "timestamp": ts, "content": f"page message {index}",
            })
        self.import_spoke("codex", sessions, events)
        insert_host(self.hub_db, remote_db_path=str(self.spoke_db))
        old_page_size = ssh_sync.PAGE_SIZE
        ssh_sync.PAGE_SIZE = 1
        try:
            progress_calls: list[tuple[int, str]] = []
            stats = sync_remote_host(
                "spoke",
                db_path=self.hub_db,
                transport_factory=local_factory(self.spoke_db),
                progress=lambda value, message: progress_calls.append((value, message)),
            )
        finally:
            ssh_sync.PAGE_SIZE = old_page_size
        self.assertEqual(stats["pages"], 12)
        values = [value for value, _ in progress_calls]
        self.assertEqual(values[-1], 100)
        self.assertIn(19, values)
        self.assertIn(96, values)
        page_values = [value for value in values if 12 < value < 100]
        self.assertGreaterEqual(len(set(page_values)), 8)
        self.assertGreater(page_values[-1], page_values[0])

    def test_incremental_new_and_updated_events_and_title(self):
        ts = "2026-11-03T01:00:00Z"
        self.import_spoke(
            "codex",
            [{"external_id": "inc-1", "title": "初始标题", "project": "demo", "started_at": ts}],
            [{
                "session_external_id": "inc-1", "type": "user_message", "source_event_id": "u1",
                "sequence": 1, "timestamp": ts, "content": "hello",
            }],
        )
        insert_host(self.hub_db, remote_db_path=str(self.spoke_db))
        factory = local_factory(self.spoke_db)
        first = sync_remote_host("spoke", db_path=self.hub_db, transport_factory=factory)
        self.assertEqual(first["events_inserted"], 1)
        with connection(self.hub_db) as conn:
            hub_session = conn.execute(
                "SELECT id, title, host_key FROM sessions WHERE external_id = 'inc-1'"
            ).fetchone()
            self.assertEqual(hub_session["title"], "初始标题")
            self.assertEqual(hub_session["host_key"], "spoke")
            cursor_before = json_loads(get_remote_host_row(conn, "spoke")["cursor_json"], {})

        # Update the same event, add a new event and rename the session on the spoke.
        with connection(self.spoke_db) as conn:
            conn.execute(
                "UPDATE sessions SET title = ?, updated_at = ? WHERE external_id = 'inc-1'",
                ("更新后的标题", utc_now_precise()),
            )
            conn.commit()
        self.import_spoke(
            "codex",
            [{"external_id": "inc-1", "title": "更新后的标题", "project": "demo", "started_at": ts}],
            [
                {
                    "session_external_id": "inc-1", "type": "user_message", "source_event_id": "u1",
                    "sequence": 1, "timestamp": ts, "content": "hello edited",
                },
                {
                    "session_external_id": "inc-1", "type": "assistant_message", "source_event_id": "a1",
                    "sequence": 2, "timestamp": "2026-11-03T01:01:00Z", "content": "new reply",
                },
            ],
        )
        # No sleep: microsecond timestamps and normalized cursors must still see it.
        second = sync_remote_host("spoke", db_path=self.hub_db, transport_factory=factory)
        self.assertEqual(second["pages"], 1)
        self.assertEqual(second["sessions_seen"], 1)
        self.assertEqual(second["events_inserted"], 1)
        self.assertEqual(second["events_updated"], 1)
        self.assertEqual(second["duplicates"], 1)
        with connection(self.hub_db) as conn:
            session = conn.execute(
                "SELECT id, title, host_key, event_count FROM sessions WHERE external_id = 'inc-1'"
            ).fetchone()
            self.assertEqual(session["title"], "更新后的标题")
            self.assertEqual(session["host_key"], "spoke")
            self.assertEqual(session["event_count"], 2)
            events = conn.execute(
                "SELECT type, content FROM events WHERE session_id = ? ORDER BY sequence", (session["id"],)
            ).fetchall()
            self.assertEqual([(row["type"], row["content"]) for row in events], [
                ("user_message", "hello edited"),
                ("assistant_message", "new reply"),
            ])
            cursor_after = json_loads(get_remote_host_row(conn, "spoke")["cursor_json"], {})
            self.assertGreater(cursor_after["after_updated_at"], cursor_before["after_updated_at"])

        # Title-only change on the spoke still advances the cursor.
        with connection(self.spoke_db) as conn:
            conn.execute(
                "UPDATE sessions SET title = ?, updated_at = ? WHERE external_id = 'inc-1'",
                ("最终标题", utc_now_precise()),
            )
            conn.commit()
        third = sync_remote_host("spoke", db_path=self.hub_db, transport_factory=factory)
        self.assertEqual(third["pages"], 1)
        self.assertEqual(third["events_inserted"], 0)
        self.assertEqual(third["events_updated"], 0)
        self.assertEqual(third["duplicates"], 2)
        with connection(self.hub_db) as conn:
            title = conn.execute("SELECT title FROM sessions WHERE external_id = 'inc-1'").fetchone()[0]
            self.assertEqual(title, "最终标题")
            count = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            self.assertEqual(count, 2)

    def test_unknown_agent_skip_and_cursor_reset(self):
        now = utc_now()
        with connection(self.spoke_db) as conn:
            conn.execute(
                """INSERT INTO agents(key, name, vendor, description, color, icon, created_at, updated_at)
                   VALUES ('mystery', 'Mystery', 'test', 'unknown agent', '#888888', 'x', ?, ?)""",
                (now, now),
            )
            cursor = conn.execute(
                """INSERT INTO sessions(agent_key, external_id, title, created_at, updated_at)
                   VALUES ('mystery', 'unknown-1', 'Unknown', '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')"""
            )
            conn.execute(
                """INSERT INTO events(agent_key, session_id, type, source_event_id, sequence, timestamp, content, fingerprint, created_at)
                   VALUES ('mystery', ?, 'user_message', 'u-m', 1, '2026-01-01T00:00:00.000000Z', 'unknown', 'mystery-fp', ?)""",
                (cursor.lastrowid, now),
            )
            conn.commit()
        self.import_spoke(
            "codex",
            [{"external_id": "known-1", "title": "Known", "started_at": "2026-01-02T00:00:00Z"}],
            [{
                "session_external_id": "known-1", "type": "user_message", "source_event_id": "u-k",
                "sequence": 1, "timestamp": "2026-01-02T00:00:00Z", "content": "known",
            }],
        )
        with connection(self.spoke_db) as conn:
            conn.execute(
                "UPDATE sessions SET updated_at = '2026-01-02T00:00:00.000000Z' WHERE external_id = 'known-1'"
            )
            conn.commit()
        insert_host(self.hub_db, remote_db_path=str(self.spoke_db))
        factory = local_factory(self.spoke_db)

        stats = sync_remote_host("spoke", db_path=self.hub_db, transport_factory=factory)
        self.assertEqual(stats["skipped_agents"], 1)
        self.assertEqual(stats["skipped_agent_keys"], ["mystery"])
        self.assertEqual(stats["skipped_sessions"], 1)
        self.assertEqual(stats["skipped_events"], 1)
        self.assertEqual(stats["events_inserted"], 1)
        with connection(self.hub_db) as conn:
            sessions = conn.execute("SELECT external_id, host_key FROM sessions").fetchall()
            self.assertEqual([(row["external_id"], row["host_key"]) for row in sessions], [("known-1", "spoke")])
            cursor = json_loads(get_remote_host_row(conn, "spoke")["cursor_json"], {})
            self.assertEqual(cursor["after_session_id"], 2)

        with connection(self.hub_db) as conn:
            self.assertTrue(reset_host_cursor(conn, "spoke"))
            host = get_remote_host_row(conn, "spoke")
            self.assertIsNone(host["cursor_json"])
            self.assertEqual(host["status"], "idle")

        again = sync_remote_host("spoke", db_path=self.hub_db, transport_factory=factory)
        self.assertEqual(again["skipped_agents"], 1)
        self.assertEqual(again["events_inserted"], 0)
        self.assertEqual(again["duplicates"], 1)
        with connection(self.hub_db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1)


class JobManagerHostTests(SshSyncTestCase):
    def test_enqueue_active_recover_and_worker(self):
        insert_host(self.hub_db, remote_db_path=str(self.spoke_db))
        calls: list[dict] = []

        def fake_sync(host_key, *, trigger, run_id, progress, **kwargs):
            calls.append({"host_key": host_key, "trigger": trigger, "run_id": run_id, "kwargs": kwargs})
            progress(50, "halfway")
            return {
                "pages": 1, "sessions_seen": 1, "sessions_synced": 1,
                "events_seen": 2, "events_inserted": 2, "events_updated": 0,
                "duplicates": 0, "skipped_agents": 0, "errors": [],
            }

        manager = JobManager(
            worker_count=1, disable_scheduler=True,
            sync_host_fn=fake_sync, db_path=str(self.hub_db),
        )
        try:
            run_id, notice = manager.enqueue_host("spoke", "manual", "tester")
            self.assertIsNotNone(run_id)
            self.assertIsNone(notice)
            active = manager.active_host_run("spoke")
            self.assertIsNotNone(active)
            self.assertEqual(active["id"], run_id)
            self.assertEqual(active["status"], "queued")
            with connection(self.hub_db) as conn:
                queued_host = get_remote_host_row(conn, "spoke")
                self.assertEqual(queued_host["status"], "syncing")
                self.assertIn("等待", queued_host["status_message"])
            duplicate_id, duplicate_notice = manager.enqueue_host("spoke", "manual", "tester")
            self.assertEqual(duplicate_id, run_id)
            self.assertIn("正在执行", duplicate_notice)

            manager.start()
            deadline = time.time() + 10
            status = None
            while time.time() < deadline:
                with connection(self.hub_db) as conn:
                    row = conn.execute("SELECT * FROM remote_sync_runs WHERE id = ?", (run_id,)).fetchone()
                    status = row["status"] if row else None
                    if status in ("success", "failed"):
                        break
                time.sleep(0.05)
            self.assertEqual(status, "success")
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["host_key"], "spoke")
            self.assertEqual(calls[0]["trigger"], "manual")
            self.assertEqual(calls[0]["kwargs"].get("db_path"), str(self.hub_db))
            with connection(self.hub_db) as conn:
                row = conn.execute("SELECT * FROM remote_sync_runs WHERE id = ?", (run_id,)).fetchone()
                self.assertEqual(row["progress"], 100)
                self.assertEqual(row["events_inserted"], 2)
                self.assertIsNotNone(row["finished_at"])
                host = get_remote_host_row(conn, "spoke")
                self.assertEqual(host["status"], "ok")
                self.assertEqual(host["status_message"], "同步完成 · 新增 1 会话 / 2 事件 · 更新 0 事件")
                self.assertIsNotNone(host["last_success_at"])
            self.assertIsNone(manager.active_host_run("spoke"))
            retry_id, retry_notice = manager.retry_host_run(run_id)
            self.assertIsNotNone(retry_id)
            self.assertIsNone(retry_notice)
        finally:
            manager.stop()

    def test_recover_stale_running_and_queued_runs(self):
        insert_host(self.hub_db, host_key="spoke", remote_db_path=str(self.spoke_db))
        insert_host(self.hub_db, host_key="spoke-2", remote_db_path=str(self.spoke_db))
        now = utc_now()
        with connection(self.hub_db) as conn:
            conn.execute("UPDATE remote_hosts SET status = 'syncing' WHERE host_key = 'spoke'")
            stale = conn.execute(
                """INSERT INTO remote_sync_runs(host_key, trigger, status, progress, created_at, updated_at)
                   VALUES ('spoke', 'scheduled', 'running', 40, ?, ?)""",
                (now, now),
            ).lastrowid
            queued = conn.execute(
                """INSERT INTO remote_sync_runs(host_key, trigger, status, progress, created_at, updated_at)
                   VALUES ('spoke-2', 'scheduled', 'queued', 0, ?, ?)""",
                (now, now),
            ).lastrowid
            conn.commit()
        manager = JobManager(disable_scheduler=True, db_path=str(self.hub_db))
        manager._recover()
        with connection(self.hub_db) as conn:
            stale_row = conn.execute("SELECT * FROM remote_sync_runs WHERE id = ?", (stale,)).fetchone()
            queued_row = conn.execute("SELECT * FROM remote_sync_runs WHERE id = ?", (queued,)).fetchone()
            host = get_remote_host_row(conn, "spoke")
            self.assertEqual(stale_row["status"], "failed")
            self.assertIn("中断", stale_row["error"])
            self.assertEqual(queued_row["status"], "queued")
            self.assertEqual(host["status"], "idle")
        # The queued run was re-enqueued for the host worker.
        self.assertEqual(manager._host_queue.get_nowait(), queued)
        manager._host_queue.task_done()

    def test_disabled_host_scheduled_run_is_marked_cancelled(self):
        insert_host(self.hub_db, host_key="spoke", remote_db_path=str(self.spoke_db), enabled=0)
        manager = JobManager(worker_count=1, disable_scheduler=True, db_path=str(self.hub_db))
        run_id, notice = manager.enqueue_host("spoke", "scheduled", None)
        self.assertIsNotNone(run_id)
        self.assertIsNone(notice)
        manager._run_host_sync(run_id)
        with connection(self.hub_db) as conn:
            row = conn.execute("SELECT status, message FROM remote_sync_runs WHERE id = ?", (run_id,)).fetchone()
            host = get_remote_host_row(conn, "spoke")
            self.assertEqual(row["status"], "cancelled")
            self.assertEqual(host["status"], "disabled")

    def test_scheduler_enqueues_enabled_auto_hosts(self):
        insert_host(self.hub_db, host_key="auto", remote_db_path=str(self.spoke_db), last_success_at="2020-01-01T00:00:00Z")
        insert_host(self.hub_db, host_key="disabled", remote_db_path=str(self.spoke_db), enabled=0)
        insert_host(self.hub_db, host_key="manual", remote_db_path=str(self.spoke_db), auto_sync=0)
        manager = JobManager(disable_scheduler=True, db_path=str(self.hub_db))
        manager._run_scheduled_syncs()
        with connection(self.hub_db) as conn:
            runs = conn.execute("SELECT host_key, trigger FROM remote_sync_runs ORDER BY id").fetchall()
            self.assertEqual([(row["host_key"], row["trigger"]) for row in runs], [("auto", "scheduled")])


class PageProgressTests(unittest.TestCase):
    def test_progress_keeps_moving_past_nine_pages(self):
        values = [ssh_sync._page_progress(page, True) for page in range(1, 51)]
        self.assertEqual(values, sorted(values))
        self.assertLess(values[8], values[18])
        self.assertLess(values[18], values[29])
        self.assertTrue(all(6 <= value <= 95 for value in values))
        self.assertEqual(ssh_sync._page_progress(1, False), 95)
        self.assertEqual(ssh_sync._page_progress(100, False), 95)

    def test_pending_based_progress_uses_measured_total(self):
        values = [ssh_sync._sync_progress(processed, 100, True) for processed in (1, 25, 50, 100)]
        self.assertEqual(values, [13, 33, 54, 96])
        self.assertEqual(ssh_sync._sync_progress(120, 100, True), 96)


if __name__ == "__main__":
    unittest.main()
