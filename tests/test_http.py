from __future__ import annotations

import csv
import io
import http.client
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import http.cookiejar
import zipfile
from pathlib import Path
from urllib.parse import quote

from chatvault import ssh_sync
from chatvault.constants import AGENT_DEFINITIONS, API_REVISION, MAX_BODY_BYTES
from chatvault.db import connection, init_db
from chatvault.ingestion import import_batch
from chatvault.jobs import get_job_manager
from chatvault.server import create_server


def local_ssh_factory(spoke_path: Path, fingerprint: str = "SHA256:http-test"):
    """Fake SSH transport that runs the real remote scripts against a local DB."""

    class LocalTransport(ssh_sync.SshTransport):
        def __init__(self, host, secret=None, **kwargs):
            super().__init__(host, secret, **kwargs)
            self.fingerprint = fingerprint

        def run_python(self, script: str, payload: dict) -> bytes:
            import subprocess
            import sys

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
                raise ssh_sync.SshSyncError(proc.stderr.decode("utf-8", "replace").strip() or "remote script failed")
            return proc.stdout

    def factory(host, secret=None, **kwargs):
        return LocalTransport(host, secret, **kwargs)

    return factory


class HTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls.temp.name) / "http.db"
        os.environ["AGENTTRAIL_ADMIN_PASSWORD"] = "test-admin-123"
        init_db(cls.db_path)
        with connection(cls.db_path) as conn:
            import_batch(conn, "codex", {
                "source_path": "test.jsonl",
                "sessions": [{"external_id": "http-session", "title": "HTTP 测试会话", "project": "tests"}],
                "events": [
                    {"session_external_id": "http-session", "type": "user_message", "source_event_id": "u1", "sequence": 1, "timestamp": "2026-11-03T01:00:00Z", "content": "hello"},
                    {"session_external_id": "http-session", "type": "assistant_message", "source_event_id": "a1", "sequence": 2, "timestamp": "2026-11-03T01:01:00Z", "content": "world"},
                ],
                "errors": [],
            })
            conn.commit()
        cls.export_path = Path(cls.temp.name) / "chatlog-export.db"
        export = sqlite3.connect(cls.export_path)
        try:
            export.executescript(
                """
                CREATE TABLE export_meta (key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE sessions (
                    session_pk INTEGER PRIMARY KEY, source TEXT, tool TEXT, session_id TEXT,
                    parent_session_id TEXT, root_session_id TEXT, is_subagent INTEGER DEFAULT 0,
                    project_path TEXT, project_path_raw TEXT, title TEXT, display_title TEXT,
                    model TEXT, start_ms INTEGER, end_ms INTEGER, archived_ms INTEGER,
                    input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0,
                    reasoning_tokens INTEGER DEFAULT 0, cache_read_tokens INTEGER DEFAULT 0,
                    cache_write_tokens INTEGER DEFAULT 0, msg_count INTEGER DEFAULT 0,
                    src_msg_count INTEGER DEFAULT 0, user_msg_count INTEGER DEFAULT 0, meta_json TEXT
                );
                CREATE TABLE messages (
                    row_id INTEGER PRIMARY KEY, session_pk INTEGER, seq INTEGER, role TEXT,
                    is_reasoning INTEGER DEFAULT 0, timestamp_ms INTEGER, model TEXT, text TEXT,
                    tool TEXT, tool_status TEXT, tool_input TEXT, tool_output TEXT, msg_uid TEXT
                );
                """
            )
            export.execute("INSERT INTO export_meta(key, value) VALUES ('tool_version', '2.4.0')")
            export.execute(
                "INSERT INTO sessions(session_pk, source, tool, session_id, title, start_ms, end_ms, msg_count)"
                " VALUES (1, 'codex', 'codex', 'http-import', '导入的会话', 1786000000000, 1786000060000, 2)"
            )
            export.executemany(
                "INSERT INTO messages(row_id, session_pk, seq, role, text, timestamp_ms)"
                " VALUES (?, 1, ?, ?, ?, ?)",
                [(1, 1, "user", "旧库里的话", 1786000000000), (2, 2, "assistant", "旧库里的回复", 1786000010000)],
            )
            export.commit()
        finally:
            export.close()
        cls.server, cls.info = create_server("127.0.0.1", 0, db_path=cls.db_path, disable_scheduler=True)
        cls.port = cls.info["port"]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        manager = get_job_manager()
        manager.stop()
        cls.temp.cleanup()
        os.environ.pop("AGENTTRAIL_ADMIN_PASSWORD", None)

    def opener(self):
        jar = http.cookiejar.CookieJar()
        return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def call(self, opener, path, method="GET", body=None, csrf=True):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Accept": "application/json"}
        if method != "GET":
            if csrf:
                headers["X-AgentTrail-Request"] = "1"
            if data is not None:
                headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with opener.open(request, timeout=15) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            payload = json.loads(exc.read())
            return exc.code, payload

    def login(self, opener, username, password):
        return self.call(opener, "/api/auth/login", "POST", {"username": username, "password": password})

    def test_00_health_and_static_cache(self):
        opener = self.opener()
        status, payload = self.call(opener, "/api/health")
        self.assertEqual(status, 200)
        data = payload["data"]
        self.assertEqual(data["api_revision"], API_REVISION)
        self.assertIsInstance(data["stale"], bool)
        with opener.open(urllib.request.Request(self.base + "/assets/app.js"), timeout=15) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers.get("Cache-Control"), "no-cache")

    def test_01_auth_and_csrf(self):
        anonymous = self.opener()
        status, payload = self.call(anonymous, "/api/auth/status")
        self.assertEqual(status, 200)
        self.assertFalse(payload["data"]["authenticated"])
        status, payload = self.call(anonymous, "/api/bootstrap")
        self.assertEqual(status, 401)
        status, payload = self.call(anonymous, "/api/auth/login", "POST", {"username": "admin", "password": "test-admin-123"}, csrf=False)
        self.assertEqual(status, 403)
        status, payload = self.login(anonymous, "admin", "test-admin-123")
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["user"]["role"], "admin")
        status, payload = self.call(anonymous, "/api/bootstrap")
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["data"]["agents"]), len(AGENT_DEFINITIONS))

    def test_02_data_and_viewer_permissions(self):
        admin = self.opener()
        status, _ = self.login(admin, "admin", "test-admin-123")
        self.assertEqual(status, 200)
        status, payload = self.call(admin, "/api/sessions")
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["total"], 1)
        status, payload = self.call(admin, "/api/users", "POST", {"username": "viewer", "password": "viewer-123", "role": "viewer"})
        self.assertEqual(status, 201)
        viewer = self.opener()
        status, _ = self.login(viewer, "viewer", "viewer-123")
        self.assertEqual(status, 200)
        status, payload = self.call(viewer, "/api/sessions")
        self.assertEqual(status, 200)
        status, payload = self.call(viewer, "/api/settings")
        self.assertEqual(status, 403)
        status, payload = self.call(viewer, "/api/agents/codex/sync", "POST", {})
        self.assertEqual(status, 403)
        status, payload = self.call(admin, "/api/overview")
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["totals"]["events"], 2)

    def test_03_export_estimate(self):
        admin = self.opener()
        status, _ = self.login(admin, "admin", "test-admin-123")
        self.assertEqual(status, 200)
        status, payload = self.call(admin, "/api/export/estimate")
        self.assertEqual(status, 200)
        data = payload["data"]
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["sessions"], 1)
        self.assertEqual(data["by_type"]["user_message"], 1)
        self.assertEqual(data["by_type"]["assistant_message"], 1)
        self.assertEqual(data["by_type"]["tool_call"], 0)
        self.assertFalse(data["exceeded"])
        self.assertEqual(data["limit"], 0)
        self.assertTrue(data["unlimited"])
        self.assertGreater(data["bytes"], 0)

        status, payload = self.call(admin, "/api/export/estimate?types=assistant_message")
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["total"], 1)
        self.assertEqual(payload["data"]["by_type"]["user_message"], 0)

        status, payload = self.call(admin, "/api/export/estimate?from=2026-12-01T00:00:00Z")
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["total"], 0)

        status, payload = self.call(admin, "/api/export/estimate?agents=codex")
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["total"], 2)
        self.assertEqual(payload["data"]["agents"], ["codex"])

        status, payload = self.call(admin, "/api/export/estimate?agents=codex,zcode")
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["total"], 2)
        self.assertEqual(payload["data"]["agents"], ["codex", "zcode"])
        self.assertEqual(payload["data"]["by_agent"][0]["agent_key"], "codex")

        # The old single-agent parameter keeps working for the export dialog.
        status, payload = self.call(admin, "/api/export/estimate?agent=codex")
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["total"], 2)
        self.assertEqual(payload["data"]["agents"], ["codex"])

        status, payload = self.call(admin, "/api/export/estimate?agents=zcode")
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["total"], 0)

        # Closed interval: both the first and the last instants are included.
        status, payload = self.call(
            admin,
            "/api/export/estimate?from=2026-11-03T01:00:00Z&to=2026-11-03T01:01:00Z",
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["total"], 2)

        anonymous = self.opener()
        status, payload = self.call(anonymous, "/api/export/estimate")
        self.assertEqual(status, 401)

    def test_04_legacy_import_api(self):
        viewer = self.opener()
        self.login(viewer, "viewer", "viewer-123")
        status, _ = self.call(viewer, "/api/import/candidates")
        self.assertEqual(status, 403)

        admin = self.opener()
        status, _ = self.login(admin, "admin", "test-admin-123")
        self.assertEqual(status, 200)
        status, payload = self.call(admin, "/api/import/candidates")
        self.assertEqual(status, 200)
        self.assertTrue(any(item["path"] == str(self.export_path) for item in payload["data"]["items"]))

        status, payload = self.call(admin, "/api/import/preview?path=" + str(self.export_path).replace("+", "%2B"))
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["totals"]["sessions"], 1)
        self.assertEqual(payload["data"]["sources"][0]["agent_key"], "codex")

        status, payload = self.call(admin, "/api/import/preview")
        self.assertEqual(status, 400)
        status, payload = self.call(admin, "/api/import/preview?path=" + str(Path(self.temp.name) / "missing.db"))
        self.assertEqual(status, 400)

        status, payload = self.call(admin, "/api/import/runs", "POST", {"path": str(Path(self.temp.name) / "missing.db")}, csrf=False)
        self.assertEqual(status, 403)
        status, payload = self.call(admin, "/api/import/runs", "POST", {"path": str(Path(self.temp.name) / "missing.db")})
        self.assertEqual(status, 400)

        status, payload = self.call(admin, "/api/import/runs", "POST", {"path": str(self.export_path)})
        self.assertEqual(status, 202)
        run_id = payload["data"]["run_id"]
        deadline = time.time() + 15
        detail = None
        while time.time() < deadline:
            status, payload = self.call(admin, "/api/import/runs/" + str(run_id))
            self.assertEqual(status, 200)
            detail = payload["data"]["item"]
            if detail["status"] not in ("queued", "running"):
                break
            time.sleep(0.2)
        self.assertIsNotNone(detail)
        self.assertEqual(detail["status"], "success")
        self.assertEqual(detail["imported_sessions"], 1)
        self.assertEqual(detail["imported_events"], 2)

        status, payload = self.call(admin, "/api/import/runs?limit=5")
        self.assertEqual(status, 200)
        self.assertTrue(any(item["id"] == run_id for item in payload["data"]["items"]))

        status, payload = self.call(admin, "/api/import/runs/999999/cancel", "POST", {})
        self.assertEqual(status, 409)


    def test_05_archive_import_api(self):
        admin = self.opener()
        status, _ = self.login(admin, "admin", "test-admin-123")
        self.assertEqual(status, 200)
        with connection(self.db_path) as conn:
            before_events = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            shared = conn.execute(
                "SELECT fingerprint FROM events WHERE source_event_id = 'u1'"
            ).fetchone()
        self.assertIsNotNone(shared)

        bundle_path = Path(self.temp.name) / "machine-a.zip"
        columns = ["agent", "session_id", "event_type", "timestamp", "content", "fingerprint"]
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=columns)
        writer.writeheader()
        writer.writerow({
            "agent": "codex", "session_id": "http-session", "event_type": "user_message",
            "timestamp": "2026-11-03T01:00:00.000Z", "content": "hello",
            "fingerprint": shared["fingerprint"],
        })
        writer.writerow({
            "agent": "codex", "session_id": "remote-session", "event_type": "user_message",
            "timestamp": "2026-11-03T04:00:00.000Z", "content": "来自 A 的新记录",
            "fingerprint": "remote-fp-1",
        })
        with zipfile.ZipFile(bundle_path, "w") as archive:
            archive.writestr("events.csv", buffer.getvalue())
            archive.writestr(
                "sessions.csv",
                "agent_key,external_id,title,project,started_at\n"
                "codex,http-session,HTTP 测试会话,tests,2026-11-03T01:00:00.000Z\n"
                "codex,remote-session,远端会话,remote,2026-11-03T04:00:00.000Z\n",
            )
            archive.writestr(
                "manifest.json",
                json.dumps({
                    "export_version": "1.0",
                    "generated_at": "2026-11-03T05:00:00Z",
                    "counts": {"events": 2, "sessions": 2},
                }, ensure_ascii=False),
            )

        status, payload = self.call(admin, "/api/import/candidates")
        self.assertEqual(status, 200)
        self.assertTrue(any(item.get("kind") == "archive" for item in payload["data"]["items"]))

        status, payload = self.call(admin, "/api/import/preview?path=" + quote(str(bundle_path)))
        self.assertEqual(status, 200)
        data = payload["data"]
        self.assertEqual(data["kind"], "archive")
        self.assertEqual(data["format"], "bundle")
        self.assertEqual(data["totals"]["events"], 2)
        self.assertEqual(data["totals"]["new_events"], 1)
        self.assertEqual(data["totals"]["duplicate_events"], 1)
        self.assertEqual(data["totals"]["merged_sessions"], 1)

        status, payload = self.call(admin, "/api/import/runs", "POST", {"path": str(bundle_path)})
        self.assertEqual(status, 202)
        run_id = payload["data"]["run_id"]
        deadline = time.time() + 15
        detail = None
        while time.time() < deadline:
            status, payload = self.call(admin, "/api/import/runs/" + str(run_id))
            self.assertEqual(status, 200)
            detail = payload["data"]["item"]
            if detail["status"] not in ("queued", "running"):
                break
            time.sleep(0.2)
        self.assertIsNotNone(detail)
        self.assertEqual(detail["status"], "success")
        self.assertEqual(detail["kind"], "archive")
        self.assertEqual(detail["imported_events"], 1)
        self.assertEqual(detail["duplicate_events"], 1)
        # 涉及两个会话：本地已有的 s-2 与被合并新建的 remote-session。
        self.assertEqual(detail["imported_sessions"], 2)
        with connection(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], before_events + 1)
            session = conn.execute(
                "SELECT title, project FROM sessions WHERE external_id = 'remote-session'"
            ).fetchone()
            self.assertIsNotNone(session)
            self.assertEqual(session["title"], "远端会话")
            self.assertEqual(session["project"], "remote")


    def test_06_remote_hosts_api_and_sync(self):
        admin = self.opener()
        status, _ = self.login(admin, "admin", "test-admin-123")
        self.assertEqual(status, 200)
        status, _ = self.call(
            admin, "/api/users", "POST",
            {"username": "viewer", "password": "viewer-123", "role": "viewer"},
        )
        self.assertIn(status, (201, 400, 409))
        viewer = self.opener()
        status, _ = self.login(viewer, "viewer", "viewer-123")
        self.assertEqual(status, 200)

        spoke_db = Path(self.temp.name) / "http-spoke.db"
        init_db(spoke_db)
        with connection(spoke_db) as conn:
            import_batch(conn, "codex", {
                "source_path": "spoke.jsonl",
                "sessions": [{
                    "external_id": "remote-http-1", "title": "远程 SSH 会话",
                    "project": "remote-demo", "started_at": "2026-11-04T01:00:00Z",
                }],
                "events": [
                    {
                        "session_external_id": "remote-http-1", "type": "user_message",
                        "source_event_id": "ru1", "sequence": 1,
                        "timestamp": "2026-11-04T01:00:00Z", "content": "remote hello",
                    },
                    {
                        "session_external_id": "remote-http-1", "type": "assistant_message",
                        "source_event_id": "ra1", "sequence": 2,
                        "timestamp": "2026-11-04T01:01:00Z", "content": "remote world",
                    },
                ],
                "errors": [],
            })
            conn.commit()

        with connection(self.db_path) as conn:
            events_before = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]

        original_factory = ssh_sync.DEFAULT_TRANSPORT_FACTORY
        ssh_sync.DEFAULT_TRANSPORT_FACTORY = local_ssh_factory(spoke_db)
        try:
            # Viewer is denied admin-only host APIs.
            for method, path, body in (
                ("GET", "/api/hosts", None),
                ("GET", "/api/hosts/runs", None),
                ("POST", "/api/hosts", {"host_key": "nope"}),
                ("POST", "/api/hosts/spoke-1/sync", {}),
            ):
                status, payload = self.call(viewer, path, method, body)
                self.assertEqual(status, 403, (method, path, payload))

            base = {
                "host_key": "spoke-1",
                "name": "Spoke One",
                "hostname": "spoke.example.com",
                "port": 22,
                "username": "spoke",
                "auth_type": "password",
                "password": "spoke-secret-pw",
                "remote_db_path": str(spoke_db),
                "enabled": True,
                "auto_sync": True,
                "interval_minutes": 30,
            }

            # CSRF check on mutating host APIs.
            status, payload = self.call(admin, "/api/hosts", "POST", base, csrf=False)
            self.assertEqual(status, 403)
            self.assertEqual(payload["error"]["code"], "csrf")

            # Strict validation.
            invalid_cases = [
                {**base, "host_key": "bad key"},
                {**base, "host_key": "-leading"},
                {**base, "hostname": "host; rm -rf /"},
                {**base, "hostname": "host name"},
                {**base, "port": 0},
                {**base, "port": 70000},
                {**base, "port": "22x"},
                {**base, "username": "bad user"},
                {**base, "auth_type": "bogus"},
                {**base, "interval_minutes": 0},
                {**base, "interval_minutes": 1441},
                {**base, "password": ""},
                {**base, "enabled": "yes"},
            ]
            for body in invalid_cases:
                status, payload = self.call(admin, "/api/hosts", "POST", body)
                self.assertEqual(status, 400, (body, payload))

            # Unsaved connection test + DB probe (empty host_key is ignored).
            status, payload = self.call(admin, "/api/hosts/test", "POST", {**base, "host_key": ""})
            self.assertEqual(status, 200, payload)
            result = payload["data"]["result"]
            self.assertEqual(result["fingerprint"], "SHA256:http-test")
            self.assertEqual(result["sessions_count"], 1)
            self.assertEqual(result["events_count"], 2)
            self.assertEqual(result["pending_sessions"], 1)
            self.assertEqual(result["agents"], ["codex"])
            self.assertEqual(Path(result["resolved_db_path"]), spoke_db.resolve())

            bad_db = Path(self.temp.name) / "not-agenttrail.db"
            bad_db.write_bytes(b"not a sqlite database")
            status, payload = self.call(
                admin, "/api/hosts/test", "POST",
                {**base, "host_key": "", "remote_db_path": str(bad_db)},
            )
            self.assertEqual(status, 400, payload)
            self.assertEqual(payload["error"]["code"], "test_failed")

            # Create host, ensure secrets never leave the server.
            status, payload = self.call(admin, "/api/hosts", "POST", base)
            self.assertEqual(status, 201, payload)
            item = payload["data"]["item"]
            self.assertEqual(item["host_key"], "spoke-1")
            self.assertTrue(item["has_password"])
            self.assertFalse(item["has_passphrase"])
            self.assertFalse(item["has_key_content"])
            self.assertNotIn("secret_enc", item)
            self.assertNotIn("password", item)
            self.assertNotIn("passphrase", item)
            self.assertNotIn("private_key", item)

            status, payload = self.call(admin, "/api/hosts", "POST", base)
            self.assertEqual(status, 409)

            with connection(self.db_path) as conn:
                raw = conn.execute("SELECT secret_enc FROM remote_hosts WHERE host_key = 'spoke-1'").fetchone()
                self.assertTrue(raw["secret_enc"])
                self.assertNotIn("spoke-secret-pw", raw["secret_enc"])

            status, payload = self.call(admin, "/api/hosts")
            self.assertEqual(status, 200)
            items = payload["data"]["items"]
            self.assertEqual(len(items), 1)
            self.assertNotIn("secret_enc", items[0])
            self.assertTrue(items[0]["has_password"])
            self.assertIn("default_db_path", payload["data"])

            # Edit keeps the stored password when the field is left blank.
            status, payload = self.call(
                admin, "/api/hosts/spoke-1", "PATCH",
                {"name": "Spoke Renamed", "password": "", "interval_minutes": 45},
            )
            self.assertEqual(status, 200, payload)
            edited = payload["data"]["item"]
            self.assertEqual(edited["name"], "Spoke Renamed")
            self.assertEqual(edited["interval_minutes"], 45)
            self.assertTrue(edited["has_password"])
            self.assertNotIn("secret_enc", edited)

            # Bootstrap and meta expose only the sanitized host summary.
            for path in ("/api/bootstrap", "/api/meta"):
                status, payload = self.call(admin, path)
                self.assertEqual(status, 200)
                hosts = payload["data"]["hosts"]
                self.assertEqual(len(hosts), 1)
                self.assertEqual(set(hosts[0].keys()), {"host_key", "name", "enabled", "status"})
                self.assertEqual(hosts[0]["host_key"], "spoke-1")
                self.assertEqual(hosts[0]["name"], "Spoke Renamed")

            # Saved host connection test records the TOFU fingerprint.
            status, payload = self.call(admin, "/api/hosts/spoke-1/test", "POST", {})
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["data"]["item"]["host_fingerprint"], "SHA256:http-test")
            self.assertEqual(payload["data"]["item"]["status"], "ok")
            self.assertNotIn("secret_enc", payload["data"]["item"])

            # Sync through the job queue, then verify the merged session.
            status, payload = self.call(admin, "/api/hosts/spoke-1/sync", "POST", {})
            self.assertEqual(status, 202, payload)
            run_id = payload["data"]["run_id"]
            deadline = time.time() + 15
            detail = None
            while time.time() < deadline:
                status, payload = self.call(admin, "/api/hosts/runs?host=spoke-1")
                self.assertEqual(status, 200)
                runs = payload["data"]["items"]
                detail = next((run for run in runs if run["id"] == run_id), None)
                if detail and detail["status"] not in ("queued", "running"):
                    break
                time.sleep(0.15)
            self.assertIsNotNone(detail)
            self.assertEqual(detail["status"], "success", detail)
            self.assertEqual(detail["sessions_synced"], 1)
            self.assertEqual(detail["events_inserted"], 2)
            self.assertEqual(detail["progress"], 100)

            status, payload = self.call(admin, "/api/hosts")
            host_item = payload["data"]["items"][0]
            self.assertEqual(host_item["status"], "ok")
            self.assertEqual(host_item["sessions_synced"], 1)
            self.assertEqual(host_item["events_synced"], 2)
            self.assertTrue(host_item["cursor"].get("after_updated_at"))

            status, payload = self.call(admin, "/api/sessions?host=spoke-1")
            self.assertEqual(status, 200)
            remote_sessions = payload["data"]["items"]
            self.assertEqual(payload["data"]["total"], 1)
            self.assertEqual(remote_sessions[0]["external_id"], "remote-http-1")
            self.assertEqual(remote_sessions[0]["host_key"], "spoke-1")
            self.assertEqual(remote_sessions[0]["title"], "远程 SSH 会话")

            status, payload = self.call(admin, "/api/sessions?host=local")
            self.assertEqual(status, 200)
            self.assertGreaterEqual(payload["data"]["total"], 1)
            self.assertTrue(all(item["host_key"] == "local" for item in payload["data"]["items"]))
            self.assertNotIn("remote-http-1", [item["external_id"] for item in payload["data"]["items"]])

            # Reset cursor and verify sync-all re-runs idempotently.
            status, payload = self.call(admin, "/api/hosts/spoke-1/reset", "POST", {})
            self.assertEqual(status, 200)
            status, payload = self.call(admin, "/api/hosts")
            self.assertEqual(payload["data"]["items"][0]["cursor"], {})

            status, payload = self.call(admin, "/api/hosts/sync-all", "POST", {})
            self.assertEqual(status, 202, payload)
            sync_all_items = payload["data"]["items"]
            self.assertEqual(len(sync_all_items), 1)
            rerun_id = sync_all_items[0]["run_id"]
            self.assertIsNotNone(rerun_id)
            deadline = time.time() + 15
            rerun = None
            while time.time() < deadline:
                status, payload = self.call(admin, "/api/hosts/runs?host=spoke-1&limit=5")
                self.assertEqual(status, 200)
                rerun = next((run for run in payload["data"]["items"] if run["id"] == rerun_id), None)
                if rerun and rerun["status"] not in ("queued", "running"):
                    break
                time.sleep(0.15)
            self.assertIsNotNone(rerun)
            self.assertEqual(rerun["status"], "success", rerun)
            self.assertEqual(rerun["events_inserted"], 0)
            self.assertEqual(rerun["duplicates"], 2)
            with connection(self.db_path) as conn:
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM sessions WHERE host_key = 'spoke-1'").fetchone()[0], 1
                )
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], events_before + 2
                )

            # Delete host and confirm 404 afterwards.
            status, payload = self.call(admin, "/api/hosts/spoke-1", "DELETE")
            self.assertEqual(status, 200)
            status, payload = self.call(admin, "/api/hosts/spoke-1", "DELETE")
            self.assertEqual(status, 404)
            status, payload = self.call(admin, "/api/hosts/spoke-1/sync", "POST", {})
            self.assertEqual(status, 404)
            status, payload = self.call(admin, "/api/hosts")
            self.assertEqual(payload["data"]["items"], [])
            status, payload = self.call(admin, "/api/sessions?host=spoke-1")
            self.assertEqual(payload["data"]["total"], 1)
        finally:
            ssh_sync.DEFAULT_TRANSPORT_FACTORY = original_factory


class ParentSessionHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls.temp.name) / "parent-session.db"
        os.environ["AGENTTRAIL_ADMIN_PASSWORD"] = "test-admin-123"
        init_db(cls.db_path)
        with connection(cls.db_path) as conn:
            import_batch(conn, "opencode", {
                "source_path": "/tmp/opencode.db",
                "sessions": [
                    {"external_id": "ses_parent", "title": "父会话", "project": "demo",
                     "metadata": {"parent_id": None}},
                    {"external_id": "ses_child", "title": "子代理会话", "project": "demo",
                     "metadata": {"parent_id": "ses_parent"}},
                ],
                "events": [
                    {"session_external_id": "ses_parent", "type": "user_message",
                     "source_event_id": "u1", "sequence": 1, "timestamp": "2026-11-03T01:00:00Z", "content": "父问题"},
                    {"session_external_id": "ses_child", "type": "user_message",
                     "source_event_id": "u2", "sequence": 1, "timestamp": "2026-11-03T01:01:00Z", "content": "子任务"},
                ],
                "errors": [],
            })
            conn.commit()
        cls.server, cls.info = create_server("127.0.0.1", 0, db_path=cls.db_path, disable_scheduler=True)
        cls.base = f"http://127.0.0.1:{cls.info['port']}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.temp.cleanup()
        os.environ.pop("AGENTTRAIL_ADMIN_PASSWORD", None)

    def _call(self, opener, path):
        with opener.open(self.base + path, timeout=15) as response:
            return response.status, json.loads(response.read())

    def test_child_session_exposes_parent_link(self):
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )
        payload = json.dumps({"username": "admin", "password": "test-admin-123"}).encode()
        request = urllib.request.Request(
            self.base + "/api/auth/login", data=payload, method="POST",
            headers={"Content-Type": "application/json", "X-AgentTrail-Request": "1"},
        )
        with opener.open(request, timeout=15) as response:
            self.assertEqual(response.status, 200)
        status, sessions = self._call(opener, "/api/sessions?agent=opencode")
        self.assertEqual(status, 200)
        by_ext = {item["external_id"]: item for item in sessions["data"]["items"]}
        status, detail = self._call(opener, f"/api/sessions/{by_ext['ses_child']['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(detail["data"]["parent_session"]["external_id"], "ses_parent")
        self.assertEqual(detail["data"]["parent_session"]["title"], "父会话")
        status, parent_detail = self._call(opener, f"/api/sessions/{by_ext['ses_parent']['id']}")
        self.assertEqual(status, 200)
        self.assertIsNone(parent_detail["data"]["parent_session"])


class HttpKeepAliveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls.temp.name) / "keepalive.db"
        os.environ["AGENTTRAIL_ADMIN_PASSWORD"] = "test-admin-123"
        init_db(cls.db_path)
        cls.server, cls.info = create_server("127.0.0.1", 0, db_path=cls.db_path, disable_scheduler=True)
        cls.port = cls.info["port"]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.temp.cleanup()
        os.environ.pop("AGENTTRAIL_ADMIN_PASSWORD", None)

    def _json(self, response):
        self.assertIn("application/json", response.getheader("Content-Type") or "")
        return json.loads(response.read())

    def _login(self, conn):
        body = json.dumps({"username": "admin", "password": "test-admin-123"}).encode()
        conn.request("POST", "/api/auth/login", body=body, headers={
            "Content-Type": "application/json", "X-AgentTrail-Request": "1",
        })
        response = conn.getresponse()
        payload = self._json(response)
        self.assertEqual(response.status, 200)
        cookie = (response.getheader("Set-Cookie") or "").split(";", 1)[0]
        self.assertTrue(cookie)
        return cookie, payload

    def test_keepalive_survives_unread_post_bodies(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            cookie, _ = self._login(conn)
            # Login response body was consumed; next request on the same socket works.
            conn.request("GET", "/api/health")
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self._json(response)

            base_headers = {
                "Content-Type": "application/json",
                "Cookie": cookie,
                "X-AgentTrail-Request": "1",
            }
            # Auth/route failures happen before any handler reads the JSON body.
            for path, expected in (("/api/agents/not-an-agent/sync", 404), ("/api/hosts/missing/sync", 404)):
                conn.request("POST", path, body=b"{}", headers=base_headers)
                response = conn.getresponse()
                payload = self._json(response)
                self.assertEqual(response.status, expected)
                self.assertFalse(payload["ok"])
                conn.request("GET", "/api/health")
                follow = conn.getresponse()
                self.assertEqual(follow.status, 200)
                self.assertEqual(self._json(follow)["data"]["status"], "ok")

            # 415 for non-JSON body must also leave the connection aligned.
            bad_type_headers = dict(base_headers)
            bad_type_headers["Content-Type"] = "text/plain"
            conn.request("POST", "/api/hosts", body=b"{}", headers=bad_type_headers)
            response = conn.getresponse()
            payload = self._json(response)
            self.assertEqual(response.status, 415)
            self.assertEqual(payload["error"]["code"], "unsupported_media_type")
            conn.request("GET", "/api/health")
            follow = conn.getresponse()
            self.assertEqual(follow.status, 200)
            self.assertEqual(self._json(follow)["data"]["status"], "ok")
        finally:
            conn.close()

    def test_oversized_body_and_unsupported_methods_return_json(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.putrequest("POST", "/api/agents/opencode/sync")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(MAX_BODY_BYTES + 1))
            conn.endheaders()
            response = conn.getresponse()
            payload = self._json(response)
            self.assertEqual(response.status, 413)
            self.assertEqual(payload["error"]["code"], "too_large")
        finally:
            conn.close()

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request("PUT", "/api/health", body=b"{}", headers={"Content-Type": "application/json"})
            response = conn.getresponse()
            payload = self._json(response)
            self.assertEqual(response.status, 405)
            self.assertEqual(payload["error"]["code"], "method_not_allowed")
        finally:
            conn.close()

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request("TRACE", "/api/health")
            response = conn.getresponse()
            payload = self._json(response)
            self.assertEqual(response.status, 501)
            self.assertEqual(payload["error"]["code"], "http_501")
        finally:
            conn.close()

    def test_agents_active_job_returns_latest_job(self):
        with connection(self.db_path) as conn:
            now = "2026-12-31T10:00:00Z"
            conn.execute("DELETE FROM jobs")
            conn.execute(
                "INSERT INTO jobs(agent_key, trigger, status, progress, message, queued_at, created_at)"
                " VALUES ('opencode', 'manual', 'queued', 11, 'old', ?, ?)", (now, now),
            )
            conn.execute(
                "INSERT INTO jobs(agent_key, trigger, status, progress, message, queued_at, created_at)"
                " VALUES ('opencode', 'manual', 'queued', 77, 'newest', ?, ?)", (now, now),
            )
            conn.commit()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            try:
                cookie, _ = self._login(conn)
                conn.request("GET", "/api/agents", headers={"Cookie": cookie})
                response = conn.getresponse()
                payload = self._json(response)
                self.assertEqual(response.status, 200)
                agent = next(item for item in payload["data"]["items"] if item["key"] == "opencode")
                self.assertEqual(agent["active_job"]["progress"], 77)
                self.assertEqual(agent["active_job"]["message"], "newest")
            finally:
                conn.close()
        finally:
            with connection(self.db_path) as conn:
                conn.execute("DELETE FROM jobs")
                conn.commit()


if __name__ == "__main__":
    unittest.main()
