#!/usr/bin/env python3
"""SQLite persistence layer for the DisasterMan custom web panel.

Manages:
- Users and roles (admin, operator, viewer) with PBKDF2-HMAC-SHA256 password hashing.
- Server-side sessions (hashed tokens) with per-session CSRF tokens.
- Login rate limiting (sliding window per IP / username).
- Async jobs (backup, restore_volume, restore_node, purge) with live progress & logs.
- Audit log of administrative, backup, restore, and download actions.
- Settings (retention policy & SMTP notification configuration).
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Tuple


VALID_ROLES = frozenset({"admin", "operator", "viewer"})
USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,63}$")
PBKDF2_ITERATIONS = 260_000


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def hash_password(password: str) -> str:
    if not password or len(password) < 4:
        raise ValueError("Password must be at least 4 characters long.")
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not password or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
    except ValueError:
        return False
    salt = parts[2]
    expected_hex = parts[3]
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations)
    return hmac.compare_digest(dk.hex(), expected_hex)


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


class Database:
    """Thread-safe SQLite store for DisasterMan web state."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._init_schema()
        try:
            os.chmod(db_path, 0o600)
        except OSError:
            pass

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                email TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT 'viewer',
                password_hash TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_login_at TEXT
            );

            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                csrf_token TEXT NOT NULL,
                ip_address TEXT NOT NULL DEFAULT '',
                user_agent TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS login_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key TEXT NOT NULL,
                attempted_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_login_attempts_key_time
                ON login_attempts(key, attempted_at);

            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                job_type TEXT NOT NULL,
                status TEXT NOT NULL,
                progress INTEGER NOT NULL DEFAULT 0,
                stage TEXT NOT NULL DEFAULT '',
                source_node TEXT,
                target_node TEXT,
                volume_name TEXT,
                restore_as_of TEXT,
                params_json TEXT NOT NULL DEFAULT '{}',
                result_json TEXT,
                error TEXT,
                logs TEXT NOT NULL DEFAULT '',
                created_by TEXT NOT NULL DEFAULT 'system',
                created_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_jobs_created_at ON jobs(created_at DESC);

            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                username TEXT NOT NULL,
                action TEXT NOT NULL,
                target TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'ok',
                details_json TEXT NOT NULL DEFAULT '{}',
                ip_address TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_audit_logs_ts ON audit_logs(id DESC);

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        self._conn.commit()

    # -- Users --------------------------------------------------------------

    def ensure_admin_user(self, username: str, password: str) -> Dict[str, Any]:
        """Create or update the configured administrator account on startup."""
        clean_user = (username or "admin").strip()
        if not USERNAME_RE.match(clean_user):
            raise ValueError(f"Invalid ADMIN_USER '{clean_user}'.")
        now = utc_now_iso()
        pw_hash = hash_password(password)
        with self._lock:
            row = self._conn.execute(
                "SELECT id, username, email, role, is_active FROM users WHERE username = ?",
                (clean_user,),
            ).fetchone()
            if row is None:
                cur = self._conn.execute(
                    """
                    INSERT INTO users (username, email, role, password_hash, is_active, created_at, updated_at)
                    VALUES (?, '', 'admin', ?, 1, ?, ?)
                    """,
                    (clean_user, pw_hash, now, now),
                )
                self._conn.commit()
                user_id = cur.lastrowid
            else:
                self._conn.execute(
                    """
                    UPDATE users
                    SET password_hash = ?, role = 'admin', is_active = 1, updated_at = ?
                    WHERE id = ?
                    """,
                    (pw_hash, now, row["id"]),
                )
                self._conn.commit()
                user_id = row["id"]
            return self.get_user_by_id(int(user_id))  # type: ignore[return-value]

    @staticmethod
    def _row_to_user(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "id": row["id"],
            "username": row["username"],
            "email": row["email"],
            "role": row["role"],
            "is_active": bool(row["is_active"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "last_login_at": row["last_login_at"],
        }

    def get_user_by_id(self, user_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return self._row_to_user(row) if row else None

    def get_user_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
            return self._row_to_user(row) if row else None

    def authenticate_user(self, username: str, password: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE username = ?",
                (username.strip(),),
            ).fetchone()
            if row is None or not row["is_active"]:
                return None
            if not verify_password(password, row["password_hash"]):
                return None
            now = utc_now_iso()
            self._conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now, row["id"]))
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
            return self._row_to_user(updated)

    def list_users(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM users ORDER BY username ASC").fetchall()
            return [self._row_to_user(r) for r in rows]

    def create_user(self, username: str, password: str, email: str = "", role: str = "viewer") -> Dict[str, Any]:
        clean_user = (username or "").strip()
        if not USERNAME_RE.match(clean_user):
            raise ValueError("Invalid username (2-64 chars, letters/digits/._-).")
        clean_role = (role or "viewer").strip().lower()
        if clean_role not in VALID_ROLES:
            raise ValueError(f"Invalid role '{role}'. Must be one of: admin, operator, viewer.")
        if len(password or "") < 6:
            raise ValueError("Password must be at least 6 characters long.")
        now = utc_now_iso()
        pw_hash = hash_password(password)
        with self._lock:
            try:
                cur = self._conn.execute(
                    """
                    INSERT INTO users (username, email, role, password_hash, is_active, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 1, ?, ?)
                    """,
                    (clean_user, (email or "").strip(), clean_role, pw_hash, now, now),
                )
                self._conn.commit()
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"User '{clean_user}' already exists.") from exc
            return self.get_user_by_id(int(cur.lastrowid))  # type: ignore[return-value]

    def update_user(
        self,
        user_id: int,
        *,
        email: Optional[str] = None,
        role: Optional[str] = None,
        is_active: Optional[bool] = None,
        password: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if row is None:
                raise KeyError(f"User {user_id} not found.")

            new_role = row["role"] if role is None else role.strip().lower()
            if new_role not in VALID_ROLES:
                raise ValueError(f"Invalid role '{role}'.")
            new_active = bool(row["is_active"]) if is_active is None else bool(is_active)

            # Prevent demoting or disabling the last active admin
            if row["role"] == "admin" and row["is_active"] and (new_role != "admin" or not new_active):
                admin_count = self._conn.execute(
                    "SELECT COUNT(*) FROM users WHERE role = 'admin' AND is_active = 1"
                ).fetchone()[0]
                if admin_count <= 1:
                    raise ValueError("Cannot demote or disable the last active administrator.")

            new_email = row["email"] if email is None else email.strip()
            new_pw_hash = row["password_hash"]
            if password is not None and password != "":
                if len(password) < 6:
                    raise ValueError("Password must be at least 6 characters long.")
                new_pw_hash = hash_password(password)

            now = utc_now_iso()
            self._conn.execute(
                """
                UPDATE users
                SET email = ?, role = ?, is_active = ?, password_hash = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_email, new_role, 1 if new_active else 0, new_pw_hash, now, user_id),
            )
            if not new_active or (password is not None and password != ""):
                self._conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            self._conn.commit()
            return self.get_user_by_id(user_id)  # type: ignore[return-value]

    def change_own_password(
        self,
        user_id: int,
        current_password: str,
        new_password: str,
        *,
        keep_token: Optional[str] = None,
    ) -> None:
        if len(new_password or "") < 6:
            raise ValueError("New password must be at least 6 characters long.")
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if row is None:
                raise KeyError("User not found.")
            if not verify_password(current_password, row["password_hash"]):
                raise ValueError("Current password is incorrect.")
            now = utc_now_iso()
            self._conn.execute(
                "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                (hash_password(new_password), now, user_id),
            )
            if keep_token:
                self._conn.execute(
                    "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
                    (user_id, hash_token(keep_token)),
                )
            else:
                self._conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            self._conn.commit()

    def delete_user(self, user_id: int, acting_user_id: int) -> None:
        if user_id == acting_user_id:
            raise ValueError("You cannot delete your own account.")
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if row is None:
                raise KeyError("User not found.")
            if row["role"] == "admin" and row["is_active"]:
                admin_count = self._conn.execute(
                    "SELECT COUNT(*) FROM users WHERE role = 'admin' AND is_active = 1"
                ).fetchone()[0]
                if admin_count <= 1:
                    raise ValueError("Cannot delete the last active administrator.")
            self._conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            self._conn.commit()

    # -- Sessions & CSRF ----------------------------------------------------

    def create_session(
        self,
        user_id: int,
        ip_address: str = "",
        user_agent: str = "",
        ttl_seconds: int = 86400,
    ) -> Tuple[str, str]:
        raw_token = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(24)
        now = int(time.time())
        expires = now + ttl_seconds
        with self._lock:
            self._conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
            self._conn.execute(
                """
                INSERT INTO sessions (token_hash, user_id, csrf_token, ip_address, user_agent, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (hash_token(raw_token), user_id, csrf_token, ip_address[:128], user_agent[:256], now, expires),
            )
            self._conn.commit()
        return raw_token, csrf_token

    def get_session(self, raw_token: str) -> Optional[Dict[str, Any]]:
        if not raw_token:
            return None
        now = int(time.time())
        th = hash_token(raw_token)
        with self._lock:
            row = self._conn.execute(
                """
                SELECT s.token_hash, s.csrf_token, s.expires_at,
                       u.id AS user_id, u.username, u.email, u.role, u.is_active,
                       u.created_at, u.updated_at, u.last_login_at
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token_hash = ?
                """,
                (th,),
            ).fetchone()
            if row is None:
                return None
            if row["expires_at"] < now or not row["is_active"]:
                self._conn.execute("DELETE FROM sessions WHERE token_hash = ?", (th,))
                self._conn.commit()
                return None
            return {
                "csrf_token": row["csrf_token"],
                "expires_at": row["expires_at"],
                "user": {
                    "id": row["user_id"],
                    "username": row["username"],
                    "email": row["email"],
                    "role": row["role"],
                    "is_active": bool(row["is_active"]),
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "last_login_at": row["last_login_at"],
                },
            }

    def delete_session(self, raw_token: str) -> None:
        if not raw_token:
            return
        with self._lock:
            self._conn.execute("DELETE FROM sessions WHERE token_hash = ?", (hash_token(raw_token),))
            self._conn.commit()

    # -- Login Rate Limiting ------------------------------------------------

    def check_login_rate_limit(self, key: str, max_attempts: int, window_seconds: int) -> Tuple[bool, int]:
        """Returns (allowed, retry_after_seconds)."""
        now = int(time.time())
        cutoff = now - window_seconds
        with self._lock:
            self._conn.execute("DELETE FROM login_attempts WHERE attempted_at < ?", (cutoff,))
            rows = self._conn.execute(
                "SELECT attempted_at FROM login_attempts WHERE key = ? AND attempted_at >= ? ORDER BY attempted_at ASC",
                (key, cutoff),
            ).fetchall()
            self._conn.commit()
            if len(rows) >= max_attempts:
                oldest = int(rows[0]["attempted_at"])
                retry_after = max(1, (oldest + window_seconds) - now)
                return False, retry_after
            return True, 0

    def record_failed_login(self, key: str) -> None:
        now = int(time.time())
        with self._lock:
            self._conn.execute(
                "INSERT INTO login_attempts (key, attempted_at) VALUES (?, ?)",
                (key, now),
            )
            self._conn.commit()

    def clear_failed_logins(self, key: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM login_attempts WHERE key = ?", (key,))
            self._conn.commit()

    # -- Jobs ---------------------------------------------------------------

    def mark_stale_jobs_failed(self) -> None:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                UPDATE jobs
                SET status = 'failed',
                    stage = 'Interrumpido por reinicio del servidor',
                    error = 'Interrupted by server restart',
                    finished_at = ?
                WHERE status IN ('queued', 'running')
                """,
                (now,),
            )
            self._conn.commit()

    def create_job(
        self,
        job_type: str,
        *,
        created_by: str,
        source_node: Optional[str] = None,
        target_node: Optional[str] = None,
        volume_name: Optional[str] = None,
        restore_as_of: Optional[str] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        job_id = secrets.token_hex(8)
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO jobs (
                    id, job_type, status, progress, stage,
                    source_node, target_node, volume_name, restore_as_of,
                    params_json, created_by, created_at
                )
                VALUES (?, ?, 'queued', 0, 'En cola', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    job_type,
                    source_node,
                    target_node,
                    volume_name,
                    restore_as_of,
                    json.dumps(params or {}),
                    created_by,
                    now,
                ),
            )
            self._conn.commit()
            return self.get_job(job_id)  # type: ignore[return-value]

    def update_job(
        self,
        job_id: str,
        *,
        status: Optional[str] = None,
        progress: Optional[int] = None,
        stage: Optional[str] = None,
        result: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
        append_log: Optional[str] = None,
        started_at: Optional[str] = None,
        finished_at: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                return None
            logs = row["logs"] or ""
            if append_log:
                ts = utc_now_iso()
                line = f"[{ts}] {append_log.rstrip()}\n"
                logs = (logs + line)[-32000:]
            self._conn.execute(
                """
                UPDATE jobs
                SET status = ?,
                    progress = ?,
                    stage = ?,
                    result_json = ?,
                    error = ?,
                    logs = ?,
                    started_at = ?,
                    finished_at = ?
                WHERE id = ?
                """,
                (
                    status if status is not None else row["status"],
                    progress if progress is not None else row["progress"],
                    stage if stage is not None else row["stage"],
                    json.dumps(result) if result is not None else row["result_json"],
                    error if error is not None else row["error"],
                    logs,
                    started_at if started_at is not None else row["started_at"],
                    finished_at if finished_at is not None else row["finished_at"],
                    job_id,
                ),
            )
            self._conn.commit()
            return self.get_job(job_id)

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "id": row["id"],
            "job_type": row["job_type"],
            "status": row["status"],
            "progress": row["progress"],
            "stage": row["stage"],
            "source_node": row["source_node"],
            "target_node": row["target_node"],
            "volume_name": row["volume_name"],
            "restore_as_of": row["restore_as_of"],
            "params": json.loads(row["params_json"] or "{}"),
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "error": row["error"],
            "logs": row["logs"] or "",
            "created_by": row["created_by"],
            "created_at": row["created_at"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
        }

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return self._row_to_job(row) if row else None

    def list_jobs(self, limit: int = 50, job_type: Optional[str] = None) -> List[Dict[str, Any]]:
        safe_limit = max(1, min(200, int(limit)))
        with self._lock:
            if job_type:
                rows = self._conn.execute(
                    "SELECT * FROM jobs WHERE job_type = ? ORDER BY created_at DESC LIMIT ?",
                    (job_type, safe_limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
            return [self._row_to_job(r) for r in rows]

    # -- Audit Logs ---------------------------------------------------------

    def add_audit(
        self,
        username: str,
        action: str,
        *,
        target: str = "",
        status: str = "ok",
        details: Optional[Dict[str, Any]] = None,
        ip_address: str = "",
    ) -> None:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO audit_logs (timestamp, username, action, target, status, details_json, ip_address)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (now, username or "anonymous", action, target, status, json.dumps(details or {}), ip_address[:128]),
            )
            self._conn.commit()

    def list_audit_logs(self, limit: int = 100, action: Optional[str] = None) -> List[Dict[str, Any]]:
        safe_limit = max(1, min(500, int(limit)))
        with self._lock:
            if action:
                rows = self._conn.execute(
                    "SELECT * FROM audit_logs WHERE action = ? ORDER BY id DESC LIMIT ?",
                    (action, safe_limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
            return [
                {
                    "id": r["id"],
                    "timestamp": r["timestamp"],
                    "username": r["username"],
                    "action": r["action"],
                    "target": r["target"],
                    "status": r["status"],
                    "details": json.loads(r["details_json"] or "{}"),
                    "ip_address": r["ip_address"],
                }
                for r in rows
            ]

    # -- Settings -----------------------------------------------------------

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute("SELECT value_json FROM settings WHERE key = ?", (key,)).fetchone()
            if row is None:
                return default
            try:
                return json.loads(row["value_json"])
            except json.JSONDecodeError:
                return default

    def set_setting(self, key: str, value: Any) -> None:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO settings (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (key, json.dumps(value), now),
            )
            self._conn.commit()
