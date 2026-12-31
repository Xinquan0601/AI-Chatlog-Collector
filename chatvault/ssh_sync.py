"""Mode B hub-and-spoke SSH sync.

The hub stores remote host definitions in ``remote_hosts`` and pulls sessions /
events incrementally from a spoke's SQLite archive over SSH.  Remote scripts
are standalone stdlib-only programs fed JSON on stdin (never interpolated into
a shell command) and return gzip+base64 encoded JSON on stdout.

Optional dependencies (paramiko / cryptography) are imported lazily so the
module and the rest of AgentTrail keep working with only the standard library.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import importlib.util
import inspect
import io
import json
import math
import os
import secrets
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

from .constants import DB_PATH, EVENT_TYPES
from .db import connection, get_remote_host_row, log_system
from .ingestion import import_batch
from .utils import json_dumps, json_loads, shorten, utc_now

DEFAULT_REMOTE_DB_PATH = "~/AI-Chatlog-Collector/data/agenttrail.db"
PAGE_SIZE = 50


def _page_progress(page_index: int, has_more: bool) -> int:
    """Fallback estimate when the remote pending-session probe is unavailable."""
    if not has_more:
        return 95
    value = 10 + 85 * (1 - math.exp(-max(1, page_index) / 20.0))
    return max(6, min(95, int(round(value))))


def _sync_progress(processed: int, pending_total: int, has_more: bool, page_index: int = 1) -> int:
    """Progress based on the pending session count measured during probing.

    12-96% is reserved for page pulls so 100% always means the local commit
    and cursor update succeeded.
    """
    processed = max(0, int(processed))
    pending_total = max(0, int(pending_total))
    if pending_total > 0:
        denominator = max(pending_total, processed)
        value = 12 + 84 * (processed / denominator)
        return max(12, min(96, int(round(value))))
    return _page_progress(page_index, has_more)


def completion_message(stats: dict[str, Any]) -> str:
    pages = int(stats.get("pages") or 0)
    sessions_synced = int(stats.get("sessions_synced") or 0)
    events_inserted = int(stats.get("events_inserted") or 0)
    events_updated = int(stats.get("events_updated") or 0)
    if pages <= 0 and not (sessions_synced or events_inserted or events_updated):
        return "已是最新 · 连接正常，无新增会话"
    message = (
        f"同步完成 · 新增 {sessions_synced} 会话 / "
        f"{events_inserted} 事件 · 更新 {events_updated} 事件"
    )
    skipped = int(stats.get("skipped_agents") or 0)
    if skipped:
        message += f" · 跳过 {skipped} 个未知 Agent"
    return message


class SshSyncError(RuntimeError):
    pass


class SecretError(SshSyncError):
    pass


# ---------------------------------------------------------------------------
# Secret encryption
# ---------------------------------------------------------------------------

def _db_dir(db_path: str | os.PathLike[str] | None = None) -> Path:
    path = Path(db_path) if db_path else DB_PATH
    try:
        if path.exists() and path.is_dir():
            return path
    except OSError:
        pass
    return path.parent


def _decode_key_text(text: str) -> bytes | None:
    raw = text.strip()
    if not raw:
        return None
    if len(raw) == 64:
        try:
            decoded = bytes.fromhex(raw)
            if len(decoded) == 32:
                return decoded
        except ValueError:
            pass
    try:
        padded = raw + "=" * (-len(raw) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        if len(decoded) == 32:
            return decoded
    except Exception:
        pass
    return hashlib.sha256(raw.encode("utf-8")).digest()


def master_key_path(db_path: str | os.PathLike[str] | None = None) -> Path:
    return _db_dir(db_path) / ".secret_key"


def master_key(db_path: str | os.PathLike[str] | None = None) -> bytes:
    env_value = os.environ.get("AGENTTRAIL_MASTER_KEY")
    if env_value and env_value.strip():
        decoded = _decode_key_text(env_value)
        if decoded:
            return decoded
    path = master_key_path(db_path)
    if path.is_file():
        try:
            decoded = _decode_key_text(path.read_text(encoding="utf-8"))
            if decoded:
                return decoded
        except OSError as exc:
            raise SecretError(f"无法读取凭据主密钥：{exc}") from exc
    key = secrets.token_bytes(32)
    encoded = base64.urlsafe_b64encode(key).decode("ascii")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, encoded.encode("utf-8"))
        finally:
            os.close(fd)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except FileExistsError:
        try:
            decoded = _decode_key_text(path.read_text(encoding="utf-8"))
            if decoded:
                return decoded
        except OSError as exc:
            raise SecretError(f"无法读取凭据主密钥：{exc}") from exc
    except OSError as exc:
        raise SecretError(f"无法创建凭据主密钥：{exc}") from exc
    return key


def _load_fernet():
    try:
        from cryptography.fernet import Fernet  # type: ignore
    except Exception:
        return None
    return Fernet


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii")


def _b64decode(text: str) -> bytes:
    padded = text + "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _keystream_xor(data: bytes, key: bytes, nonce: bytes) -> bytes:
    stream = bytearray()
    counter = 0
    while len(stream) < len(data):
        block = hashlib.sha256(key + nonce + counter.to_bytes(4, "big")).digest()
        stream.extend(block)
        counter += 1
    return bytes(byte ^ stream[index] for index, byte in enumerate(data))


def encrypt_secret(payload: dict[str, Any], db_path: str | os.PathLike[str] | None = None) -> str:
    if not isinstance(payload, dict):
        raise SecretError("凭据内容必须是对象")
    key = master_key(db_path)
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    fernet_cls = _load_fernet()
    if fernet_cls is not None:
        token = fernet_cls(base64.urlsafe_b64encode(key)).encrypt(raw)
        return "fernet:" + token.decode("ascii")
    nonce = secrets.token_bytes(16)
    ciphertext = _keystream_xor(raw, key, nonce)
    mac = hmac.new(key, b"v1:" + nonce + ciphertext, hashlib.sha256).digest()
    return "v1:" + _b64encode(nonce) + ":" + _b64encode(ciphertext) + ":" + _b64encode(mac)


def decrypt_secret(token: str | None, db_path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    text = str(token or "").strip()
    if not text:
        return {}
    key = master_key(db_path)
    if text.startswith("fernet:"):
        fernet_cls = _load_fernet()
        if fernet_cls is None:
            raise SecretError("该凭据由 cryptography Fernet 加密，请安装 cryptography 后重试")
        try:
            raw = fernet_cls(base64.urlsafe_b64encode(key)).decrypt(text[len("fernet:"):].encode("ascii"))
        except Exception as exc:
            raise SecretError("凭据解密失败：主密钥不匹配或数据已损坏") from exc
    elif text.startswith("v1:"):
        parts = text.split(":")
        if len(parts) != 4:
            raise SecretError("凭据格式无效")
        try:
            nonce = _b64decode(parts[1])
            ciphertext = _b64decode(parts[2])
            expected_mac = _b64decode(parts[3])
        except Exception as exc:
            raise SecretError("凭据格式无效") from exc
        actual_mac = hmac.new(key, b"v1:" + nonce + ciphertext, hashlib.sha256).digest()
        if not hmac.compare_digest(actual_mac, expected_mac):
            raise SecretError("凭据校验失败：数据可能已被篡改或主密钥不匹配")
        raw = _keystream_xor(ciphertext, key, nonce)
    else:
        raise SecretError("不支持的凭据格式")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise SecretError("凭据内容损坏") from exc
    if not isinstance(payload, dict):
        raise SecretError("凭据内容格式无效")
    return payload


def secret_flags(secret_enc: str | None, db_path: str | os.PathLike[str] | None = None) -> dict[str, bool]:
    flags = {"has_password": False, "has_passphrase": False, "has_key_content": False}
    if not secret_enc:
        return flags
    try:
        payload = decrypt_secret(secret_enc, db_path=db_path)
    except SecretError:
        return flags
    flags["has_password"] = bool(payload.get("password"))
    flags["has_passphrase"] = bool(payload.get("passphrase"))
    flags["has_key_content"] = bool(payload.get("private_key") or payload.get("key_content"))
    return flags


def _resolve_secret(host: dict[str, Any], db_path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    secret = host.get("secret")
    if isinstance(secret, dict):
        return secret
    token = host.get("secret_enc")
    if token:
        return decrypt_secret(token, db_path=db_path)
    return {}


# ---------------------------------------------------------------------------
# SSH host key helpers
# ---------------------------------------------------------------------------

def fingerprint_from_key_bytes(raw: bytes) -> str:
    digest = hashlib.sha256(raw).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def validate_fingerprint(saved: str | None, actual: str | None) -> None:
    if not saved or not actual:
        return
    if str(saved).strip() != str(actual).strip():
        raise SshSyncError(
            "SSH 主机指纹不匹配：目标主机密钥可能已变更。请确认目标主机身份；"
            "如确认密钥已轮换，请更新该主机的指纹后重试。"
        )


def known_hosts_path(db_path: str | os.PathLike[str] | None = None) -> Path:
    return _db_dir(db_path) / "known_hosts"


# ---------------------------------------------------------------------------
# Transports
# ---------------------------------------------------------------------------

def _paramiko_available() -> bool:
    try:
        return importlib.util.find_spec("paramiko") is not None
    except Exception:
        return False


def _import_paramiko():
    try:
        import paramiko  # type: ignore
    except Exception as exc:
        raise SshSyncError(
            "当前环境未安装 paramiko，无法使用密码或粘贴私钥认证。请执行 pip install paramiko>=3.4 后重试。"
        ) from exc
    return paramiko


def _friendly_error(prefix: str, exc: Exception) -> str:
    detail = shorten(str(exc) or type(exc).__name__, 300)
    return f"{prefix}：{detail}"


def _remote_python_argv(script: str) -> list[str]:
    """Build a shell-safe ``python3`` invocation carrying the script.

    The script is base64 encoded so it contains no shell metacharacters, while
    the per-request JSON payload travels separately on stdin.
    """
    encoded = base64.b64encode(script.encode("utf-8")).decode("ascii")
    code = f'"import base64;exec(base64.b64decode(\'{encoded}\'))"'
    return ["python3", "-c", code]


def _parse_private_key(paramiko: Any, content: str, passphrase: str | None):
    classes = []
    for name in ("Ed25519Key", "RSAKey", "ECDSAKey", "DSSKey"):
        cls = getattr(paramiko, name, None)
        if cls is not None:
            classes.append(cls)
    last_error: Exception | None = None
    for cls in classes:
        try:
            return cls.from_private_key(io.StringIO(content), password=passphrase or None)
        except Exception as exc:
            last_error = exc
    raise SshSyncError("无法解析粘贴的私钥：请确认私钥格式正确且口令匹配") from last_error


class SshTransport:
    """Common transport contract used by probe and sync."""

    def __init__(
        self,
        host: dict[str, Any],
        secret: dict[str, Any] | None = None,
        *,
        db_path: str | os.PathLike[str] | None = None,
        trust_fingerprint: bool = False,
        timeout: int = 10,
    ) -> None:
        self.host = dict(host)
        self.secret = dict(secret or {})
        self.db_path = db_path
        self.trust_fingerprint = trust_fingerprint
        self.timeout = max(1, int(timeout or 10))
        self.fingerprint: str | None = None

    def connect(self) -> None:
        return None

    def run_python(self, script: str, payload: dict[str, Any]) -> bytes:
        raise NotImplementedError

    def close(self) -> None:
        return None

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


class ParamikoTransport(SshTransport):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._client: Any = None

    def connect(self) -> None:
        paramiko = _import_paramiko()
        host = self.host
        auth_type = str(host.get("auth_type") or "key_file")
        hostname = str(host.get("hostname") or "").strip()
        username = str(host.get("username") or "").strip()
        port = int(host.get("port") or 22)
        if not hostname or not username:
            raise SshSyncError("SSH 主机名或用户名不能为空")
        client = paramiko.SSHClient()
        known = known_hosts_path(self.db_path)
        try:
            known.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        if known.exists():
            try:
                client.load_host_keys(str(known))
            except Exception:
                pass
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        passphrase = self.secret.get("passphrase") or None
        kwargs: dict[str, Any] = {
            "hostname": hostname,
            "port": port,
            "username": username,
            "timeout": self.timeout,
            "banner_timeout": self.timeout,
            "auth_timeout": self.timeout,
        }
        try:
            if auth_type == "key_file":
                raw_path = str(host.get("key_path") or "").strip()
                if not raw_path:
                    raise SshSyncError("使用密钥文件认证时必须填写私钥路径")
                key_path = Path(raw_path).expanduser()
                if not key_path.is_file():
                    raise SshSyncError(f"私钥文件不存在：{key_path}")
                kwargs.update(
                    key_filename=str(key_path),
                    passphrase=passphrase,
                    look_for_keys=False,
                    allow_agent=False,
                )
            elif auth_type == "key_content":
                content = str(self.secret.get("private_key") or self.secret.get("key_content") or "")
                if not content.strip():
                    raise SshSyncError("粘贴私钥认证缺少私钥内容")
                kwargs.update(
                    pkey=_parse_private_key(paramiko, content, passphrase),
                    look_for_keys=False,
                    allow_agent=False,
                )
            elif auth_type == "password":
                password = str(self.secret.get("password") or "")
                if not password:
                    raise SshSyncError("密码认证缺少 SSH 密码")
                kwargs.update(password=password, look_for_keys=False, allow_agent=False)
            elif auth_type == "agent":
                kwargs.update(allow_agent=True, look_for_keys=False)
            else:
                raise SshSyncError(f"不支持的认证方式：{auth_type}")
            client.connect(**kwargs)
        except SshSyncError:
            client.close()
            raise
        except Exception as exc:
            client.close()
            raise SshSyncError(_friendly_error("SSH 连接失败", exc)) from exc

        transport = client.get_transport()
        key = transport.get_remote_server_key() if transport is not None else None
        if key is None:
            client.close()
            raise SshSyncError("SSH 连接未返回主机密钥")
        actual = fingerprint_from_key_bytes(key.asbytes())
        try:
            validate_fingerprint(host.get("host_fingerprint"), actual)
        except SshSyncError:
            client.close()
            raise
        self.fingerprint = actual
        if self.trust_fingerprint or not host.get("host_fingerprint"):
            try:
                client.save_host_keys(str(known))
            except Exception:
                pass
        self._client = client

    def run_python(self, script: str, payload: dict[str, Any]) -> bytes:
        if self._client is None:
            self.connect()
        client = self._client
        if client is None:
            raise SshSyncError("SSH 尚未连接")
        try:
            command = " ".join(_remote_python_argv(script))
            stdin, stdout, stderr = client.exec_command(command, timeout=max(30, self.timeout))
            stdin.write(json.dumps(payload, ensure_ascii=False))
            stdin.flush()
            try:
                stdin.channel.shutdown_write()
            except Exception:
                pass
            output = stdout.read()
            error_output = stderr.read()
            status = stdout.channel.recv_exit_status()
        except SshSyncError:
            raise
        except Exception as exc:
            raise SshSyncError(_friendly_error("SSH 命令执行失败", exc)) from exc
        if status != 0:
            message = error_output.decode("utf-8", "replace").strip() or f"退出码 {status}"
            raise SshSyncError(f"远程脚本执行失败：{shorten(message, 400)}")
        return output

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None


def _scan_host_keys(hostname: str, port: int, timeout: int) -> tuple[list[str], list[str]]:
    keyscan = shutil.which("ssh-keyscan")
    if not keyscan:
        return [], []
    try:
        proc = subprocess.run(
            [keyscan, "-T", str(timeout), "-p", str(port), hostname],
            capture_output=True,
            timeout=timeout + 5,
            shell=False,
        )
    except Exception:
        return [], []
    if proc.returncode != 0:
        return [], []
    lines: list[str] = []
    fingerprints: list[str] = []
    for line in proc.stdout.decode("utf-8", "replace").splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        parts = text.split()
        if len(parts) < 3:
            continue
        try:
            blob = base64.b64decode(parts[2])
        except Exception:
            continue
        fingerprints.append(fingerprint_from_key_bytes(blob))
        lines.append(text)
    return lines, fingerprints


class OpenSshCliTransport(SshTransport):
    """Fallback using the system OpenSSH client for key_file / agent auth."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._command: list[str] | None = None

    def connect(self) -> None:
        host = self.host
        auth_type = str(host.get("auth_type") or "key_file")
        if auth_type not in ("key_file", "agent"):
            raise SshSyncError(
                "当前环境未安装 paramiko，系统 OpenSSH 回退仅支持密钥文件（key_file）与 SSH Agent（agent）认证。"
                "请执行 pip install paramiko>=3.4 以使用密码或粘贴私钥认证。"
            )
        if self.secret.get("passphrase"):
            raise SshSyncError("使用带口令的私钥需要安装 paramiko>=3.4，系统 OpenSSH 回退无法安全传入口令")
        ssh_bin = shutil.which("ssh")
        if not ssh_bin:
            raise SshSyncError("未找到 OpenSSH ssh 客户端。请安装 OpenSSH 或执行 pip install paramiko>=3.4")
        hostname = str(host.get("hostname") or "").strip()
        username = str(host.get("username") or "").strip()
        port = int(host.get("port") or 22)
        if not hostname or not username:
            raise SshSyncError("SSH 主机名或用户名不能为空")
        key_path: Path | None = None
        if auth_type == "key_file":
            raw_path = str(host.get("key_path") or "").strip()
            if not raw_path:
                raise SshSyncError("使用密钥文件认证时必须填写私钥路径")
            key_path = Path(raw_path).expanduser()
            if not key_path.is_file():
                raise SshSyncError(f"私钥文件不存在：{key_path}")

        saved = str(host.get("host_fingerprint") or "").strip()
        scanned_lines, scanned_fps = _scan_host_keys(hostname, port, self.timeout)
        if saved:
            if scanned_fps and saved not in scanned_fps:
                raise SshSyncError(
                    "SSH 主机指纹不匹配：目标主机密钥可能已变更。请确认目标主机身份；"
                    "如确认密钥已轮换，请更新该主机的指纹后重试。"
                )
            if not scanned_fps:
                raise SshSyncError("无法验证 SSH 主机指纹：系统缺少 ssh-keyscan 或扫描失败")
            self.fingerprint = saved
        elif scanned_fps:
            self.fingerprint = scanned_fps[0]
        else:
            self.fingerprint = None

        known = known_hosts_path(self.db_path)
        try:
            known.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        if scanned_lines and (self.trust_fingerprint or not saved):
            try:
                existing = known.read_text(encoding="utf-8") if known.exists() else ""
                existing_lines = {line.strip() for line in existing.splitlines() if line.strip()}
                merged = list(existing.splitlines()) if existing else []
                for line in scanned_lines:
                    if line not in existing_lines:
                        merged.append(line)
                        existing_lines.add(line)
                known.write_text("\n".join(merged) + "\n", encoding="utf-8")
                try:
                    os.chmod(known, 0o600)
                except OSError:
                    pass
            except OSError:
                pass

        strict = "yes" if (saved or scanned_lines) else "accept-new"
        command = [
            ssh_bin, "-T",
            "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={self.timeout}",
            "-o", f"UserKnownHostsFile={known}",
            "-o", f"StrictHostKeyChecking={strict}",
            "-p", str(port),
        ]
        if key_path is not None:
            command.extend(["-i", str(key_path), "-o", "IdentitiesOnly=yes"])
        command.extend([f"{username}@{hostname}"])
        self._command = command

    def run_python(self, script: str, payload: dict[str, Any]) -> bytes:
        if self._command is None:
            self.connect()
        base = self._command
        if not base:
            raise SshSyncError("SSH 尚未连接")
        command = [*base, *_remote_python_argv(script)]
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            proc = subprocess.run(
                command,
                input=data,
                capture_output=True,
                timeout=max(120, self.timeout * 12),
                shell=False,
            )
        except FileNotFoundError as exc:
            raise SshSyncError("未找到 OpenSSH ssh 客户端") from exc
        except subprocess.TimeoutExpired as exc:
            raise SshSyncError("SSH 命令执行超时") from exc
        if proc.returncode != 0:
            message = proc.stderr.decode("utf-8", "replace").strip() or f"退出码 {proc.returncode}"
            raise SshSyncError(f"SSH 连接失败：{shorten(message, 400)}")
        return proc.stdout


def create_transport(
    host: dict[str, Any],
    secret: dict[str, Any] | None = None,
    *,
    db_path: str | os.PathLike[str] | None = None,
    trust_fingerprint: bool = False,
    timeout: int = 10,
) -> SshTransport:
    auth_type = str(host.get("auth_type") or "key_file")
    if _paramiko_available():
        return ParamikoTransport(
            host, secret, db_path=db_path,
            trust_fingerprint=trust_fingerprint, timeout=timeout,
        )
    if auth_type in ("password", "key_content"):
        raise SshSyncError(
            "当前环境未安装 paramiko，无法使用密码或粘贴私钥认证。请执行 pip install paramiko>=3.4 后重试。"
        )
    return OpenSshCliTransport(
        host, secret, db_path=db_path,
        trust_fingerprint=trust_fingerprint, timeout=timeout,
    )


DEFAULT_TRANSPORT_FACTORY: Callable[..., SshTransport] = create_transport


# ---------------------------------------------------------------------------
# Remote stdlib-only scripts (JSON on stdin, gzip+base64 JSON on stdout)
# ---------------------------------------------------------------------------

REMOTE_PROBE_SCRIPT = r'''
import base64, gzip, json, platform, sqlite3, sys
from datetime import datetime, timezone
from pathlib import Path

def encode(obj):
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(gzip.compress(raw)).decode("ascii")

def sqlite_uri(path):
    text = path.resolve().as_posix()
    for char, enc in (("%", "%25"), ("#", "%23"), ("?", "%3f")):
        text = text.replace(char, enc)
    return "file:" + text + "?mode=ro"

def normalize_ts(value):
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError:
        return text

def candidate_paths(requested, search_defaults):
    paths = []
    if requested:
        paths.append(Path(requested).expanduser())
    if search_defaults or not requested:
        for item in (
            "~/AI-Chatlog-Collector/data/agenttrail.db",
            "~/agenttrail/data/agenttrail.db",
            "~/.agenttrail/agenttrail.db",
            "./data/agenttrail.db",
        ):
            paths.append(Path(item).expanduser())
    seen = set()
    result = []
    for path in paths:
        key = str(path)
        if key not in seen:
            seen.add(key)
            result.append(path)
    return result

def main():
    req = json.loads(sys.stdin.read() or "{}")
    requested = str(req.get("db_path") or "").strip()
    search_defaults = bool(req.get("search_defaults", True))
    after_updated_at = normalize_ts(req.get("after_updated_at"))
    try:
        after_session_id = int(req.get("after_session_id") or 0)
    except (TypeError, ValueError):
        after_session_id = 0
    checked = candidate_paths(requested, search_defaults)
    target = next((p for p in checked if p.is_file()), None)
    if target is None:
        names = ", ".join(str(p) for p in checked)
        raise RuntimeError("未找到远程 AgentTrail 数据库：" + names)
    resolved = target.resolve()
    conn = sqlite3.connect(sqlite_uri(resolved), uri=True, timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        conn.create_function("norm_ts", 1, normalize_ts)
        tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"sessions", "events"} <= tables:
            raise RuntimeError("远程数据库不是 AgentTrail 档案库（缺少 sessions / events 表）")
        sessions_count = int(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
        events_count = int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
        pending_sessions = int(conn.execute(
            """SELECT COUNT(*) FROM sessions
               WHERE (norm_ts(COALESCE(updated_at, created_at, '')), id) > (?, ?)""",
            (after_updated_at, after_session_id),
        ).fetchone()[0])
        agents = [row[0] for row in conn.execute("SELECT DISTINCT agent_key FROM sessions ORDER BY agent_key")]
    finally:
        conn.close()
    result = {
        "python_version": platform.python_version(),
        "resolved_db_path": str(resolved),
        "size_bytes": int(resolved.stat().st_size),
        "sessions_count": sessions_count,
        "events_count": events_count,
        "pending_sessions": pending_sessions,
        "agents": agents,
    }
    sys.stdout.write(encode(result))

try:
    main()
except Exception as exc:
    sys.stderr.write(str(exc))
    sys.exit(1)
'''

REMOTE_PULL_SCRIPT = r'''
import base64, gzip, json, sqlite3, sys
from datetime import datetime, timezone
from pathlib import Path

def encode(obj):
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(gzip.compress(raw)).decode("ascii")

def sqlite_uri(path):
    text = path.resolve().as_posix()
    for char, enc in (("%", "%25"), ("#", "%23"), ("?", "%3f")):
        text = text.replace(char, enc)
    return "file:" + text + "?mode=ro"

def normalize_ts(value):
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError:
        return text

def main():
    req = json.loads(sys.stdin.read() or "{}")
    db_path = str(req.get("db_path") or "").strip()
    if not db_path:
        raise RuntimeError("未提供远程数据库路径")
    target = Path(db_path).expanduser()
    if not target.is_file():
        raise RuntimeError("远程数据库不存在：" + str(target))
    resolved = target.resolve()
    after_updated_at = normalize_ts(req.get("after_updated_at"))
    after_session_id = int(req.get("after_session_id") or 0)
    limit = max(1, min(500, int(req.get("limit") or 50)))
    conn = sqlite3.connect(sqlite_uri(resolved), uri=True, timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        conn.create_function("norm_ts", 1, normalize_ts)
        session_rows = conn.execute(
            """SELECT * FROM sessions
               WHERE (norm_ts(COALESCE(updated_at, created_at, '')), id) > (?, ?)
               ORDER BY norm_ts(COALESCE(updated_at, created_at, '')), id
               LIMIT ?""",
            (after_updated_at, after_session_id, limit),
        ).fetchall()
        sessions = [dict(row) for row in session_rows]
        by_id = {int(item["id"]): item for item in sessions}
        events = []
        if by_id:
            ids = sorted(by_id)
            placeholders = ",".join("?" * len(ids))
            event_rows = conn.execute(
                f"""SELECT * FROM events WHERE session_id IN ({placeholders})
                    ORDER BY session_id, sequence, id""",
                ids,
            ).fetchall()
            for row in event_rows:
                item = dict(row)
                session = by_id.get(int(item.get("session_id") or 0))
                if not session:
                    continue
                item["session_external_id"] = session["external_id"]
                events.append(item)
    finally:
        conn.close()
    has_more = len(sessions) >= limit
    next_updated_at = ""
    next_session_id = 0
    if sessions:
        last = sessions[-1]
        next_updated_at = str(last.get("updated_at") or last.get("created_at") or "")
        next_session_id = int(last.get("id") or 0)
    result = {
        "sessions": sessions,
        "events": events,
        "has_more": has_more,
        "next_updated_at": next_updated_at,
        "next_session_id": next_session_id,
    }
    sys.stdout.write(encode(result))

try:
    main()
except Exception as exc:
    sys.stderr.write(str(exc))
    sys.exit(1)
'''


def _decode_remote_output(data: bytes | str) -> dict[str, Any]:
    if isinstance(data, bytes):
        text = data.decode("utf-8", "replace").strip()
    else:
        text = str(data or "").strip()
    if not text:
        raise SshSyncError("远程脚本没有返回数据")
    try:
        decoded = gzip.decompress(base64.b64decode(text.encode("ascii")))
        value = json.loads(decoded.decode("utf-8"))
        if isinstance(value, dict):
            return value
    except Exception:
        pass
    try:
        value = json.loads(text)
    except Exception as exc:
        raise SshSyncError("无法解析远程脚本输出") from exc
    if not isinstance(value, dict):
        raise SshSyncError("远程脚本输出格式无效")
    return value


def _make_transport(
    host: dict[str, Any],
    secret: dict[str, Any],
    *,
    db_path: str | os.PathLike[str] | None = None,
    trust_fingerprint: bool = False,
    timeout: int = 10,
    transport_factory: Callable[..., SshTransport] | None = None,
) -> SshTransport:
    factory = transport_factory or DEFAULT_TRANSPORT_FACTORY
    kwargs: dict[str, Any] = {
        "db_path": db_path,
        "trust_fingerprint": trust_fingerprint,
        "timeout": timeout,
    }
    try:
        signature = inspect.signature(factory)
        accepts_var_kw = any(
            item.kind == inspect.Parameter.VAR_KEYWORD
            for item in signature.parameters.values()
        )
        if not accepts_var_kw:
            kwargs = {
                key: value for key, value in kwargs.items()
                if key in signature.parameters
            }
    except (TypeError, ValueError):
        pass
    return factory(host, secret, **kwargs)


def probe_remote_host(
    host: dict[str, Any],
    *,
    db_path: str | os.PathLike[str] | None = None,
    transport_factory: Callable[..., SshTransport] | None = None,
    trust_fingerprint: bool = True,
    search_defaults: bool = True,
    timeout: int = 10,
) -> dict[str, Any]:
    payload = {
        "db_path": str(host.get("remote_db_path") or DEFAULT_REMOTE_DB_PATH),
        "search_defaults": bool(search_defaults),
    }
    try:
        secret = _resolve_secret(host, db_path)
        transport = _make_transport(
            host, secret, db_path=db_path, trust_fingerprint=trust_fingerprint,
            timeout=timeout, transport_factory=transport_factory,
        )
        with transport:
            output = transport.run_python(REMOTE_PROBE_SCRIPT, payload)
            result = _decode_remote_output(output)
            fingerprint = getattr(transport, "fingerprint", None)
            if fingerprint:
                validate_fingerprint(host.get("host_fingerprint"), fingerprint)
    except SshSyncError:
        raise
    except Exception as exc:
        raise SshSyncError(_friendly_error("SSH 探测失败", exc)) from exc
    result["fingerprint"] = fingerprint or result.get("fingerprint") or host.get("host_fingerprint") or ""
    return result


# ---------------------------------------------------------------------------
# Incremental pull
# ---------------------------------------------------------------------------

def _parse_cursor(cursor_json: str | None) -> tuple[str, int]:
    cursor = json_loads(cursor_json, {}) or {}
    if not isinstance(cursor, dict):
        return "", 0
    after_updated_at = str(cursor.get("after_updated_at") or "")
    try:
        after_session_id = int(cursor.get("after_session_id") or 0)
    except (TypeError, ValueError):
        after_session_id = 0
    return after_updated_at, after_session_id


def _session_for_import(raw: dict[str, Any], host_key: str) -> dict[str, Any]:
    metadata = json_loads(raw.get("metadata_json"), {})
    return {
        "external_id": raw.get("external_id"),
        "host_key": host_key,
        "title": raw.get("title") or "",
        "project": raw.get("project"),
        "model": raw.get("model"),
        "cwd": raw.get("cwd"),
        "started_at": raw.get("started_at"),
        "ended_at": raw.get("ended_at"),
        "tokens_input": raw.get("tokens_input") or 0,
        "tokens_output": raw.get("tokens_output") or 0,
        "source_path": raw.get("source_path"),
        "metadata": metadata if isinstance(metadata, dict) else {},
    }


def _event_for_import(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "session_external_id": raw.get("session_external_id"),
        "type": raw.get("type"),
        "source_event_id": raw.get("source_event_id"),
        "sequence": raw.get("sequence"),
        "timestamp": raw.get("timestamp"),
        "content": raw.get("content"),
        "tool_name": raw.get("tool_name"),
        "tool_call_id": raw.get("tool_call_id"),
        "tool_status": raw.get("tool_status"),
        "tool_input_json": raw.get("tool_input_json"),
        "model": raw.get("model"),
        "tokens_input": raw.get("tokens_input"),
        "tokens_output": raw.get("tokens_output"),
        "metadata_json": raw.get("metadata_json"),
        "raw_json": raw.get("raw_json"),
        "fingerprint": raw.get("fingerprint"),
    }


def _create_run(
    conn,
    host_key: str,
    trigger: str,
    created_by: str | None = None,
) -> int:
    now = utc_now()
    cursor = conn.execute(
        """INSERT INTO remote_sync_runs(host_key, trigger, status, progress, message, created_by, created_at, updated_at)
           VALUES (?, ?, 'queued', 0, '等待工作线程', ?, ?, ?)""",
        (host_key, trigger, created_by, now, now),
    )
    return int(cursor.lastrowid)


def sync_remote_host(
    host_key: str,
    *,
    trigger: str = "manual",
    run_id: int | None = None,
    db_path: str | os.PathLike[str] | None = None,
    transport_factory: Callable[..., SshTransport] | None = None,
    progress: Callable[[int, str], None] | None = None,
    created_by: str | None = None,
) -> dict[str, Any]:
    started = utc_now()
    with connection(db_path) as conn:
        host = get_remote_host_row(conn, host_key)
        if not host:
            raise SshSyncError(f"未知远程主机：{host_key}")
        if not host["enabled"] and trigger != "manual":
            return {
                "host_key": host_key, "run_id": run_id, "skipped": True, "reason": "disabled",
                "pages": 0, "sessions_seen": 0, "sessions_synced": 0, "events_seen": 0,
                "events_inserted": 0, "events_updated": 0, "duplicates": 0,
                "skipped_agents": 0, "started_at": started, "finished_at": utc_now(),
            }
        if run_id is None:
            run_id = _create_run(conn, host_key, trigger, created_by)
        run_row = conn.execute("SELECT id FROM remote_sync_runs WHERE id = ?", (run_id,)).fetchone()
        if not run_row:
            run_id = _create_run(conn, host_key, trigger, created_by)
        now = utc_now()
        conn.execute(
            """UPDATE remote_sync_runs SET status = 'running', started_at = COALESCE(started_at, ?),
               progress = 5, message = '正在连接远程主机…', error = NULL, updated_at = ? WHERE id = ?""",
            (now, now, run_id),
        )
        conn.execute(
            "UPDATE remote_hosts SET status = 'syncing', status_message = ?, last_error = NULL, updated_at = ? WHERE host_key = ?",
            ("正在连接远程主机…", now, host_key),
        )
        conn.commit()

        cursor_updated_at, cursor_session_id = _parse_cursor(host.get("cursor_json"))
        skipped_agent_keys: set[str] = set()
        stats: dict[str, Any] = {
            "host_key": host_key,
            "run_id": run_id,
            "trigger": trigger,
            "pages": 0,
            "sessions_seen": 0,
            "sessions_synced": 0,
            "events_seen": 0,
            "events_inserted": 0,
            "events_updated": 0,
            "duplicates": 0,
            "skipped_agents": 0,
            "skipped_sessions": 0,
            "skipped_events": 0,
            "skipped_agent_keys": [],
            "errors": [],
            "started_at": started,
            "finished_at": None,
        }
        last_progress = 5
        stage = "解析 SSH 凭据"
        pending_total = 0

        def report_stage(value: int, message: str) -> None:
            nonlocal last_progress
            value = max(0, min(100, int(value)))
            last_progress = value
            stamp = utc_now()
            text = shorten(message, 500)
            conn.execute(
                "UPDATE remote_sync_runs SET progress = ?, message = ?, updated_at = ? WHERE id = ?",
                (value, text, stamp, run_id),
            )
            conn.execute(
                "UPDATE remote_hosts SET status_message = ?, updated_at = ? WHERE host_key = ?",
                (text, stamp, host_key),
            )
            conn.commit()
            if progress:
                try:
                    progress(value, message)
                except Exception:
                    pass

        try:
            secret = _resolve_secret(host, db_path)
            stage = "连接远程主机"
            transport = _make_transport(
                host, secret, db_path=db_path,
                trust_fingerprint=False, transport_factory=transport_factory,
            )
            known_agents = {row["key"] for row in conn.execute("SELECT key FROM agents")}
            with transport:
                fingerprint = getattr(transport, "fingerprint", None)
                if fingerprint:
                    validate_fingerprint(host.get("host_fingerprint"), fingerprint)
                    conn.execute(
                        """UPDATE remote_hosts SET host_fingerprint = COALESCE(host_fingerprint, ?),
                           updated_at = ? WHERE host_key = ?""",
                        (fingerprint, utc_now(), host_key),
                    )
                    conn.commit()
                stage = "探测远端档案库"
                report_stage(10, "SSH 连接成功 · 正在探测远端档案库…")
                probe_payload = {
                    "db_path": str(host.get("remote_db_path") or DEFAULT_REMOTE_DB_PATH),
                    "search_defaults": True,
                    "after_updated_at": cursor_updated_at,
                    "after_session_id": cursor_session_id,
                }
                probe = _decode_remote_output(
                    transport.run_python(REMOTE_PROBE_SCRIPT, probe_payload)
                )
                try:
                    pending_total = max(0, int(probe.get("pending_sessions"))) if "pending_sessions" in probe else -1
                except (TypeError, ValueError):
                    pending_total = -1
                try:
                    remote_sessions_total = max(0, int(probe.get("sessions_count") or 0))
                except (TypeError, ValueError):
                    remote_sessions_total = 0
                remote_db_path = str(
                    probe.get("resolved_db_path")
                    or host.get("remote_db_path")
                    or DEFAULT_REMOTE_DB_PATH
                )
                if pending_total >= 0:
                    stats["pending_sessions"] = pending_total
                if pending_total > 0:
                    report_stage(
                        12,
                        f"已连接 · 远端共 {remote_sessions_total} 会话，"
                        f"本次待拉取 {pending_total} 个会话",
                    )
                elif pending_total == 0:
                    report_stage(
                        12,
                        f"已连接 · 远端共 {remote_sessions_total} 会话，无待拉取会话",
                    )
                else:
                    report_stage(
                        12,
                        f"已连接 · 远端共 {remote_sessions_total} 会话，开始增量拉取",
                    )
                stage = "拉取远端数据"
                page_index = 0
                while pending_total != 0:
                    page_index += 1
                    stage = "拉取远端数据"
                    payload = {
                        "db_path": remote_db_path,
                        "after_updated_at": cursor_updated_at,
                        "after_session_id": cursor_session_id,
                        "limit": PAGE_SIZE,
                    }
                    output = transport.run_python(REMOTE_PULL_SCRIPT, payload)
                    page = _decode_remote_output(output)
                    stage = "写入本地档案库"
                    sessions = page.get("sessions") or []
                    events = page.get("events") or []
                    if not sessions:
                        break
                    stats["pages"] += 1
                    stats["sessions_seen"] += len(sessions)
                    stats["events_seen"] += len(events)

                    sessions_by_agent: dict[str, list[dict[str, Any]]] = {}
                    session_agent: dict[int, str] = {}
                    for raw_session in sessions:
                        agent_key = str(raw_session.get("agent_key") or "")
                        try:
                            sid = int(raw_session.get("id") or 0)
                        except (TypeError, ValueError):
                            sid = 0
                        session_agent[sid] = agent_key
                        sessions_by_agent.setdefault(agent_key, []).append(raw_session)
                    events_by_agent: dict[str, list[dict[str, Any]]] = {}
                    for raw_event in events:
                        try:
                            sid = int(raw_event.get("session_id") or 0)
                        except (TypeError, ValueError):
                            sid = 0
                        agent_key = session_agent.get(sid, "")
                        events_by_agent.setdefault(agent_key, []).append(raw_event)

                    page_sessions_synced = 0
                    page_events_synced = 0
                    for agent_key, agent_sessions in sessions_by_agent.items():
                        if agent_key not in known_agents:
                            skipped_agent_keys.add(agent_key or "(unknown)")
                            stats["skipped_sessions"] += len(agent_sessions)
                            stats["skipped_events"] += len(events_by_agent.get(agent_key, []))
                            continue
                        batch = {
                            "source_path": f"ssh://{host.get('hostname')}{host.get('remote_db_path')}",
                            "host_key": host_key,
                            "sessions": [_session_for_import(item, host_key) for item in agent_sessions],
                            "events": [
                                _event_for_import(item)
                                for item in events_by_agent.get(agent_key, [])
                                if item.get("type") in EVENT_TYPES
                            ],
                        }
                        import_stats = import_batch(conn, agent_key, batch)
                        stats["sessions_synced"] += import_stats["sessions"]
                        stats["events_inserted"] += import_stats["events_inserted"]
                        stats["events_updated"] += import_stats["events_updated"]
                        stats["duplicates"] += import_stats["duplicates"]
                        page_sessions_synced += import_stats["sessions"]
                        page_events_synced += import_stats["events_inserted"] + import_stats["events_updated"]

                    last_session = sessions[-1]
                    next_updated = str(
                        page.get("next_updated_at")
                        or last_session.get("updated_at")
                        or last_session.get("created_at")
                        or ""
                    )
                    try:
                        next_id = int(page.get("next_session_id") or last_session.get("id") or 0)
                    except (TypeError, ValueError):
                        next_id = 0
                    cursor_updated_at, cursor_session_id = next_updated, next_id
                    cursor_json = json_dumps({
                        "after_updated_at": cursor_updated_at,
                        "after_session_id": cursor_session_id,
                    })
                    stats["skipped_agents"] = len(skipped_agent_keys)
                    stats["skipped_agent_keys"] = sorted(skipped_agent_keys)
                    has_more = bool(page.get("has_more"))
                    processed = stats["sessions_seen"]
                    denominator = max(pending_total, processed, 1)
                    progress_value = _sync_progress(
                        processed, max(0, pending_total), has_more, page_index,
                    )
                    last_progress = progress_value
                    message = (
                        f"已拉取 {stats['pages']} 页 · 已读 {processed} / {denominator} 会话 · "
                        f"新增 {stats['events_inserted']} 事件 · 更新 {stats['events_updated']} 事件"
                    )
                    now_page = utc_now()
                    # Commit the imported page together with the cursor and counters so
                    # an interrupted run resumes from the last fully imported page.
                    conn.execute(
                        """UPDATE remote_hosts SET cursor_json = ?,
                           sessions_synced = sessions_synced + ?,
                           events_synced = events_synced + ?,
                           status_message = ?, updated_at = ?
                           WHERE host_key = ?""",
                        (
                            cursor_json, page_sessions_synced, page_events_synced,
                            shorten(message, 500), now_page, host_key,
                        ),
                    )
                    conn.execute(
                        """UPDATE remote_sync_runs SET progress = ?, message = ?,
                           sessions_seen = ?, sessions_synced = ?, events_seen = ?,
                           events_inserted = ?, events_updated = ?, duplicates = ?,
                           skipped_agents = ?, stats_json = ?, updated_at = ?
                           WHERE id = ?""",
                        (
                            progress_value, shorten(message, 500),
                            stats["sessions_seen"], stats["sessions_synced"], stats["events_seen"],
                            stats["events_inserted"], stats["events_updated"], stats["duplicates"],
                            stats["skipped_agents"], json_dumps(stats), now_page, run_id,
                        ),
                    )
                    conn.commit()
                    if progress:
                        try:
                            progress(progress_value, message)
                        except Exception:
                            pass
                    if pending_total > 0 and stats["sessions_seen"] >= pending_total:
                        break
                    if not has_more or len(sessions) < PAGE_SIZE:
                        break

            stats["finished_at"] = utc_now()
            stats["skipped_agents"] = len(skipped_agent_keys)
            stats["skipped_agent_keys"] = sorted(skipped_agent_keys)
            message = completion_message(stats)
            now_done = utc_now()
            conn.execute(
                """UPDATE remote_sync_runs SET status = 'success', progress = 100, message = ?,
                   sessions_seen = ?, sessions_synced = ?, events_seen = ?, events_inserted = ?,
                   events_updated = ?, duplicates = ?, skipped_agents = ?, error = NULL,
                   stats_json = ?, finished_at = ?, updated_at = ? WHERE id = ?""",
                (
                    shorten(message, 500),
                    stats["sessions_seen"], stats["sessions_synced"], stats["events_seen"],
                    stats["events_inserted"], stats["events_updated"], stats["duplicates"],
                    stats["skipped_agents"], json_dumps(stats), now_done, now_done, run_id,
                ),
            )
            conn.execute(
                """UPDATE remote_hosts SET status = 'ok', status_message = ?,
                   last_synced_at = ?, last_success_at = ?, last_error = NULL, updated_at = ?
                   WHERE host_key = ?""",
                (shorten(message, 500), now_done, now_done, now_done, host_key),
            )
            log_system(
                conn, "info", "ssh_sync",
                f"{host.get('name') or host_key} 远程同步完成",
                {
                    "host_key": host_key, "run_id": run_id, "pages": stats["pages"],
                    "sessions_synced": stats["sessions_synced"],
                    "events_inserted": stats["events_inserted"],
                    "events_updated": stats["events_updated"],
                    "duplicates": stats["duplicates"],
                    "skipped_agents": stats["skipped_agents"],
                },
            )
            conn.commit()
            if progress:
                try:
                    progress(100, message)
                except Exception:
                    pass
            return stats
        except Exception as exc:
            raw_error = str(exc) if isinstance(exc, SshSyncError) else f"{type(exc).__name__}: {exc}"
            error_text = f"{stage}失败：{raw_error}"
            stage_message = f"{stage}失败"
            stats["finished_at"] = utc_now()
            stats["errors"] = [error_text]
            stats["skipped_agents"] = len(skipped_agent_keys)
            stats["skipped_agent_keys"] = sorted(skipped_agent_keys)
            try:
                conn.rollback()
            except Exception:
                pass
            now_fail = utc_now()
            try:
                conn.execute(
                    """UPDATE remote_sync_runs SET status = 'failed', progress = ?,
                       message = ?, sessions_seen = ?, sessions_synced = ?, events_seen = ?,
                       events_inserted = ?, events_updated = ?, duplicates = ?, skipped_agents = ?,
                       error = ?, stats_json = ?, finished_at = ?, updated_at = ? WHERE id = ?""",
                    (
                        last_progress, stage_message, stats["sessions_seen"], stats["sessions_synced"],
                        stats["events_seen"], stats["events_inserted"], stats["events_updated"],
                        stats["duplicates"], stats["skipped_agents"], shorten(error_text, 3000),
                        json_dumps(stats), now_fail, now_fail, run_id,
                    ),
                )
                conn.execute(
                    """UPDATE remote_hosts SET status = 'error', status_message = ?,
                       last_error = ?, last_error_at = ?, updated_at = ? WHERE host_key = ?""",
                    (stage_message, shorten(error_text, 3000), now_fail, now_fail, host_key),
                )
                log_system(
                    conn, "error", "ssh_sync",
                    f"{host.get('name') or host_key} 远程同步失败",
                    {"host_key": host_key, "run_id": run_id, "stage": stage, "error": error_text[:1000]},
                )
                conn.commit()
            except Exception:
                pass
            raise SshSyncError(error_text) from exc


def reset_host_cursor(conn, host_key: str) -> bool:
    row = get_remote_host_row(conn, host_key)
    if not row:
        return False
    now = utc_now()
    status = "idle" if row.get("enabled") else "disabled"
    conn.execute(
        """UPDATE remote_hosts SET cursor_json = NULL, status = ?, status_message = ?,
           last_error = NULL, updated_at = ? WHERE host_key = ?""",
        (status, "已重置游标，等待重新同步", now, host_key),
    )
    conn.commit()
    return True


def list_sync_runs(conn, host_key: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
    limit = max(1, min(100, int(limit or 20)))
    where = ["1=1"]
    params: list[Any] = []
    if host_key:
        where.append("r.host_key = ?")
        params.append(host_key)
    rows = conn.execute(
        f"""SELECT r.*, h.name AS host_name
            FROM remote_sync_runs r LEFT JOIN remote_hosts h ON h.host_key = r.host_key
            WHERE {' AND '.join(where)} ORDER BY r.id DESC LIMIT ?""",
        (*params, limit),
    ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        item["stats"] = json_loads(item.get("stats_json"), {}) or {}
        items.append(item)
    return items
