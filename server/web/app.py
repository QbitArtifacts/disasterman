#!/usr/bin/env python3
"""HTTP server and REST API for the DisasterMan custom web panel."""

from __future__ import annotations

from dataclasses import dataclass
import datetime
import hmac
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
import re
import sys
import urllib.parse
from typing import Any, Dict, Optional, Tuple

from db import Database
from jobs import (
    JobRunner,
    load_retention_settings,
    load_smtp_settings,
    public_smtp_settings,
    send_smtp_email,
)
import pull_scheduler
import restore_engine as re_mod


SESSION_COOKIE_NAME = "disasterman_session"
MAX_JSON_BODY_BYTES = 1024 * 1024  # 1 MiB


@dataclass
class WebConfig:
    bind_host: str = "0.0.0.0"
    bind_port: int = 8080
    header_name: str = "DisasterMan"
    default_theme: str = "orange"
    external_url: str = ""
    cron_schedule: str = "0 4 * * *"
    resolved_mode: str = "pull"
    session_ttl_seconds: int = 86400
    login_rate_limit_max: int = 10
    login_rate_limit_window: int = 900
    trust_proxy_headers: bool = False
    static_dir: str = ""

    def __post_init__(self) -> None:
        if not self.static_dir:
            self.static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


class DisasterManWebContext:
    def __init__(
        self,
        db: Database,
        engine: re_mod.DisasterManEngine,
        jobs: JobRunner,
        config: WebConfig,
    ) -> None:
        self.db = db
        self.engine = engine
        self.jobs = jobs
        self.config = config

    def next_scheduled_backup_iso(self) -> Optional[str]:
        if self.config.resolved_mode == "push":
            return None
        try:
            sched = pull_scheduler.CronSchedule(self.config.cron_schedule)
            nxt = sched.next_run(datetime.datetime.now(datetime.timezone.utc))
            return nxt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            return None


def _log(level: str, msg: str) -> None:
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sys.stderr.write(f"[{ts}] [{level}] [web] {msg}\n")
    sys.stderr.flush()


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    return cleaned or "backup"


def make_request_handler(ctx: DisasterManWebContext):
    class WebHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args) -> None:
            _log("INFO", f"{self._client_ip()} {fmt % args}")

        def _client_ip(self) -> str:
            if ctx.config.trust_proxy_headers:
                forwarded = self.headers.get("X-Forwarded-For", "").strip()
                if forwarded:
                    return forwarded.split(",")[0].strip()
                real_ip = self.headers.get("X-Real-IP", "").strip()
                if real_ip:
                    return real_ip
            return self.client_address[0] if self.client_address else ""

        def _is_https(self) -> bool:
            proto = self.headers.get("X-Forwarded-Proto", "").strip().lower()
            if proto == "https":
                return True
            return ctx.config.external_url.lower().startswith("https://")

        def _send_security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "same-origin")

        def _send_json(
            self,
            status: int,
            payload: Any,
            *,
            extra_headers: Optional[Dict[str, str]] = None,
        ) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self._send_security_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _send_error_json(
            self,
            status: int,
            message: str,
            *,
            error_type: str = "Error",
            extra_headers: Optional[Dict[str, str]] = None,
        ) -> None:
            # Close connection on 4xx/5xx so any unread request body cannot desync HTTP/1.1 keep-alive
            self.close_connection = True
            hdrs = dict(extra_headers or {})
            hdrs["Connection"] = "close"
            self._send_json(
                status,
                {"ok": False, "error": message, "error_type": error_type},
                extra_headers=hdrs,
            )

        def _read_json_body(self) -> Dict[str, Any]:
            raw_len = self.headers.get("Content-Length", "0").strip()
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length header.") from exc
            if length < 0 or length > MAX_JSON_BODY_BYTES:
                raise ValueError("Request body is too large.")
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("Invalid JSON request body.") from exc
            if not isinstance(data, dict):
                raise ValueError("JSON request body must be an object.")
            return data

        def _get_session_cookie(self) -> str:
            raw_cookie = self.headers.get("Cookie", "")
            if not raw_cookie:
                return ""
            cookie = SimpleCookie()
            try:
                cookie.load(raw_cookie)
            except Exception:
                return ""
            morsel = cookie.get(SESSION_COOKIE_NAME)
            return morsel.value if morsel else ""

        def _build_session_cookie(self, token: str, max_age: int) -> str:
            parts = [
                f"{SESSION_COOKIE_NAME}={token}",
                "HttpOnly",
                "SameSite=Lax",
                "Path=/",
                f"Max-Age={max_age}",
            ]
            if self._is_https():
                parts.append("Secure")
            return "; ".join(parts)

        def _require_auth(
            self,
            *,
            roles: Optional[Tuple[str, ...]] = None,
            check_csrf: bool = False,
        ) -> Optional[Dict[str, Any]]:
            token = self._get_session_cookie()
            sess = ctx.db.get_session(token)
            if sess is None:
                self._send_error_json(401, "Autenticación requerida.", error_type="Unauthorized")
                return None
            if check_csrf:
                provided = self.headers.get("X-CSRF-Token", "").strip()
                expected = str(sess.get("csrf_token", ""))
                if not provided or not expected or not hmac.compare_digest(provided, expected):
                    self._send_error_json(403, "Token CSRF inválido o ausente.", error_type="Forbidden")
                    return None
            if roles is not None and sess["user"]["role"] not in roles:
                self._send_error_json(403, "Permisos insuficientes para esta operación.", error_type="Forbidden")
                return None
            return sess

        def _handle_engine_error(self, exc: re_mod.RestoreEngineError) -> None:
            if isinstance(exc, re_mod.ValidationError):
                status = 400
            elif isinstance(exc, re_mod.NotFoundError):
                status = 404
            elif isinstance(exc, re_mod.RestoreNotAllowedError):
                status = 403
            elif isinstance(exc, re_mod.NodeLockedError):
                status = 409
            elif isinstance(exc, re_mod.AgentOfflineError):
                status = 503
            else:
                status = 500
            self._send_error_json(status, str(exc), error_type=type(exc).__name__)

        # -- Static SPA serving ---------------------------------------------

        def _serve_static(self, rel_path: str) -> None:
            static_root = os.path.realpath(ctx.config.static_dir)
            clean = rel_path.lstrip("/")
            if not clean or clean in ("login", "login/"):
                clean = "index.html"
            candidate = os.path.realpath(os.path.join(static_root, clean))
            if not (candidate == static_root or candidate.startswith(static_root + os.sep)):
                self._send_error_json(404, "Not found")
                return
            if not os.path.isfile(candidate):
                # SPA fallback for non-API routes without file extension
                if "." not in os.path.basename(clean):
                    candidate = os.path.join(static_root, "index.html")
                else:
                    self._send_error_json(404, "Static asset not found")
                    return
            try:
                with open(candidate, "rb") as fh:
                    data = fh.read()
            except OSError:
                self._send_error_json(404, "Static asset not found")
                return

            ctype, _ = mimetypes.guess_type(candidate)
            if not ctype:
                ctype = "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "image/svg+xml"):
                ctype = f"{ctype}; charset=utf-8"

            self.send_response(200)
            self._send_security_headers()
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-cache" if candidate.endswith(".html") else "public, max-age=300")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        # -- HTTP Verb Dispatch ---------------------------------------------

        def do_HEAD(self) -> None:
            self._dispatch("GET")

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

        def do_PUT(self) -> None:
            self._dispatch("PUT")

        def do_DELETE(self) -> None:
            self._dispatch("DELETE")

        def _dispatch(self, method: str) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

            try:
                # Health check (unauthenticated)
                if method == "GET" and path in ("/health", "/api/health"):
                    self._send_json(200, {"ok": True, "service": "disasterman-web"})
                    return

                # Non-API -> SPA & static assets
                if not path.startswith("/api/"):
                    if method != "GET":
                        self._send_error_json(405, "Method not allowed")
                        return
                    if path.startswith("/static/"):
                        self._serve_static(path[len("/static/"):])
                    else:
                        self._serve_static(path)
                    return

                # ---- Auth endpoints ----
                if path == "/api/auth/me" and method == "GET":
                    self._api_auth_me()
                    return
                if path == "/api/auth/login" and method == "POST":
                    self._api_auth_login()
                    return
                if path == "/api/auth/logout" and method == "POST":
                    self._api_auth_logout()
                    return
                if path == "/api/auth/password" and method == "POST":
                    self._api_auth_change_password()
                    return

                # ---- Dashboard & Cluster ----
                if path == "/api/dashboard" and method == "GET":
                    self._api_dashboard()
                    return
                if path == "/api/nodes" and method == "GET":
                    self._api_nodes_list()
                    return

                # /api/nodes/<node>[/<subpath>]
                m_node = re.match(r"^/api/nodes/([^/]+)(?:/([^/]+))?$", path)
                if m_node and method == "GET":
                    node_name = urllib.parse.unquote(m_node.group(1))
                    sub = m_node.group(2)
                    if sub is None:
                        self._api_node_detail(node_name)
                        return
                    if sub == "restore-points":
                        self._api_node_restore_points(node_name, query)
                        return
                    if sub == "volumes-at":
                        self._api_node_volumes_at(node_name, query)
                        return
                    if sub == "browse":
                        self._api_node_browse(node_name, query)
                        return
                    if sub == "revisions":
                        self._api_node_revisions(node_name, query)
                        return
                    if sub == "download":
                        self._api_node_download(node_name, query)
                        return

                # ---- Operations / Jobs ----
                if path == "/api/backups/run" and method == "POST":
                    self._api_backups_run()
                    return
                if path == "/api/restore/volume" and method == "POST":
                    self._api_restore_volume()
                    return
                if path == "/api/restore/node" and method == "POST":
                    self._api_restore_node()
                    return
                if path == "/api/jobs" and method == "GET":
                    self._api_jobs_list(query)
                    return
                m_job = re.match(r"^/api/jobs/([A-Za-z0-9_-]+)$", path)
                if m_job and method == "GET":
                    self._api_job_detail(m_job.group(1))
                    return

                # ---- Retention ----
                if path == "/api/settings/retention" and method == "GET":
                    self._api_retention_get()
                    return
                if path == "/api/settings/retention" and method == "PUT":
                    self._api_retention_put()
                    return
                if path == "/api/retention/purge" and method == "POST":
                    self._api_retention_purge()
                    return

                # ---- SMTP ----
                if path == "/api/settings/smtp" and method == "GET":
                    self._api_smtp_get()
                    return
                if path == "/api/settings/smtp" and method == "PUT":
                    self._api_smtp_put()
                    return
                if path == "/api/settings/smtp/test" and method == "POST":
                    self._api_smtp_test()
                    return

                # ---- Users ----
                if path == "/api/users" and method == "GET":
                    self._api_users_list()
                    return
                if path == "/api/users" and method == "POST":
                    self._api_users_create()
                    return
                m_user = re.match(r"^/api/users/(\d+)$", path)
                if m_user and method == "PUT":
                    self._api_users_update(int(m_user.group(1)))
                    return
                if m_user and method == "DELETE":
                    self._api_users_delete(int(m_user.group(1)))
                    return

                # ---- Audit ----
                if path == "/api/audit" and method == "GET":
                    self._api_audit_list(query)
                    return

                self._send_error_json(404, f"Endpoint not found: {method} {path}", error_type="NotFound")
            except re_mod.RestoreEngineError as exc:
                self._handle_engine_error(exc)
            except ValueError as exc:
                self._send_error_json(400, str(exc), error_type="ValidationError")
            except KeyError as exc:
                self._send_error_json(404, str(exc).strip("'"), error_type="NotFound")
            except Exception as exc:
                _log("ERROR", f"Unhandled error on {method} {path}: {exc}")
                self._send_error_json(500, "Error interno del servidor.", error_type="InternalError")

        # -- Auth Handlers --------------------------------------------------

        def _app_meta(self) -> Dict[str, Any]:
            return {
                "header_name": ctx.config.header_name,
                "default_theme": ctx.config.default_theme,
                "cron_schedule": ctx.config.cron_schedule,
                "resolved_mode": ctx.config.resolved_mode,
            }

        def _api_auth_me(self) -> None:
            token = self._get_session_cookie()
            sess = ctx.db.get_session(token)
            if sess is None:
                self._send_json(200, {"authenticated": False, "app": self._app_meta()})
                return
            self._send_json(
                200,
                {
                    "authenticated": True,
                    "user": sess["user"],
                    "csrf_token": sess["csrf_token"],
                    "app": self._app_meta(),
                },
            )

        def _api_auth_login(self) -> None:
            body = self._read_json_body()
            username = str(body.get("username", "")).strip()
            password = str(body.get("password", ""))
            ip = self._client_ip()
            rate_key = f"{ip}:{username.lower()}"

            allowed, retry_after = ctx.db.check_login_rate_limit(
                rate_key,
                ctx.config.login_rate_limit_max,
                ctx.config.login_rate_limit_window,
            )
            if not allowed:
                ctx.db.add_audit(username or "unknown", "auth.login", status="rate_limited", ip_address=ip)
                self._send_error_json(
                    429,
                    f"Demasiados intentos fallidos. Inténtalo de nuevo en {retry_after}s.",
                    error_type="RateLimited",
                    extra_headers={"Retry-After": str(retry_after)},
                )
                return

            user = ctx.db.authenticate_user(username, password)
            if user is None:
                ctx.db.record_failed_login(rate_key)
                ctx.db.add_audit(username or "unknown", "auth.login", status="failed", ip_address=ip)
                self._send_error_json(401, "Usuario o contraseña incorrectos.", error_type="InvalidCredentials")
                return

            ctx.db.clear_failed_logins(rate_key)
            raw_token, csrf_token = ctx.db.create_session(
                user["id"],
                ip_address=ip,
                user_agent=self.headers.get("User-Agent", ""),
                ttl_seconds=ctx.config.session_ttl_seconds,
            )
            ctx.db.add_audit(user["username"], "auth.login", status="ok", ip_address=ip)
            cookie_hdr = self._build_session_cookie(raw_token, ctx.config.session_ttl_seconds)
            self._send_json(
                200,
                {
                    "ok": True,
                    "authenticated": True,
                    "user": user,
                    "csrf_token": csrf_token,
                    "app": self._app_meta(),
                },
                extra_headers={"Set-Cookie": cookie_hdr},
            )

        def _api_auth_logout(self) -> None:
            sess = self._require_auth(check_csrf=True)
            if sess is None:
                return
            token = self._get_session_cookie()
            ctx.db.delete_session(token)
            ctx.db.add_audit(sess["user"]["username"], "auth.logout", ip_address=self._client_ip())
            cookie_hdr = self._build_session_cookie("", 0)
            self._send_json(200, {"ok": True}, extra_headers={"Set-Cookie": cookie_hdr})

        def _api_auth_change_password(self) -> None:
            sess = self._require_auth(check_csrf=True)
            if sess is None:
                return
            body = self._read_json_body()
            current_pw = str(body.get("current_password", ""))
            new_pw = str(body.get("new_password", ""))
            ctx.db.change_own_password(
                sess["user"]["id"],
                current_pw,
                new_pw,
                keep_token=self._get_session_cookie(),
            )
            ctx.db.add_audit(sess["user"]["username"], "auth.password_change", ip_address=self._client_ip())
            self._send_json(200, {"ok": True})

        # -- Dashboard & Nodes Handlers -------------------------------------

        def _enriched_inventory(self) -> Tuple[Dict[str, Any], Dict[str, Any]]:
            inv = ctx.engine.get_inventory()
            stats = ctx.engine.get_backup_stats()
            per_node = stats.get("per_node", {})
            for node in inv["nodes"]:
                nstat = per_node.get(node["node_name"], {})
                node["backup_size_bytes"] = nstat.get("size_bytes", 0)
                node["last_backup_timestamp"] = nstat.get("last_backup_timestamp")
                node["last_backup_iso"] = nstat.get("last_backup_iso")
            return inv, stats

        def _api_dashboard(self) -> None:
            if self._require_auth() is None:
                return
            inv, stats = self._enriched_inventory()
            nodes = inv["nodes"]
            online_count = sum(1 for n in nodes if n["online"])
            offline_count = sum(1 for n in nodes if not n["online"])
            protected_volumes = sum(len(n.get("backup_volumes", [])) for n in nodes)
            live_volumes_total = sum(len(n.get("live_volumes", [])) for n in nodes)
            recent_jobs = ctx.db.list_jobs(limit=10)
            active_jobs = sum(1 for j in recent_jobs if j["status"] in ("queued", "running"))
            self._send_json(
                200,
                {
                    "generated_at": inv["generated_at"],
                    "summary": {
                        "total_nodes": len(nodes),
                        "online_nodes": online_count,
                        "offline_nodes": offline_count,
                        "protected_volumes": protected_volumes,
                        "live_volumes": live_volumes_total,
                        "total_backup_bytes": stats["total_backup_bytes"],
                        "fs_total_bytes": stats["fs_total_bytes"],
                        "fs_used_bytes": stats["fs_used_bytes"],
                        "fs_free_bytes": stats["fs_free_bytes"],
                        "last_backup_iso": stats["last_backup_iso"],
                        "next_scheduled_iso": ctx.next_scheduled_backup_iso(),
                        "cron_schedule": ctx.config.cron_schedule,
                        "active_jobs": active_jobs,
                    },
                    "nodes": nodes,
                    "unreachable_targets": inv["unreachable_targets"],
                    "recent_jobs": recent_jobs,
                },
            )

        def _api_nodes_list(self) -> None:
            if self._require_auth() is None:
                return
            inv, _stats = self._enriched_inventory()
            self._send_json(200, inv)

        def _api_node_detail(self, node_name: str) -> None:
            if self._require_auth() is None:
                return
            re_mod.validate_node_name(node_name)
            inv, _stats = self._enriched_inventory()
            node = next((n for n in inv["nodes"] if n["node_name"] == node_name), None)
            if node is None:
                raise re_mod.NotFoundError(f"Node '{node_name}' not found.")
            restore_points = []
            if node.get("has_backup"):
                try:
                    restore_points = ctx.engine.list_restore_points(node_name)
                except re_mod.RestoreEngineError:
                    restore_points = []
            self._send_json(200, {"node": node, "restore_points": restore_points})

        def _api_node_restore_points(self, node_name: str, query: Dict[str, Any]) -> None:
            if self._require_auth() is None:
                return
            volume = (query.get("volume", [""])[0] or "").strip() or None
            points = ctx.engine.list_restore_points(node_name, volume)
            self._send_json(200, {"node_name": node_name, "volume_name": volume, "restore_points": points})

        def _api_node_volumes_at(self, node_name: str, query: Dict[str, Any]) -> None:
            if self._require_auth() is None:
                return
            at_time = (query.get("at", ["now"])[0] or "now").strip()
            volumes = ctx.engine.list_volumes_at_time(node_name, at_time)
            self._send_json(200, {"node_name": node_name, "restore_as_of": at_time, "volumes": volumes})

        def _api_node_browse(self, node_name: str, query: Dict[str, Any]) -> None:
            if self._require_auth() is None:
                return
            at_time = (query.get("at", ["now"])[0] or "now").strip()
            rel_path = (query.get("path", [""])[0] or "").strip()
            entries = ctx.engine.browse_files(node_name, at_time, rel_path)
            self._send_json(
                200,
                {
                    "node_name": node_name,
                    "restore_as_of": at_time,
                    "path": re_mod.validate_rel_path(rel_path),
                    "entries": entries,
                },
            )

        def _api_node_revisions(self, node_name: str, query: Dict[str, Any]) -> None:
            if self._require_auth() is None:
                return
            rel_path = (query.get("path", [""])[0] or "").strip()
            revisions = ctx.engine.list_file_revisions(node_name, rel_path)
            self._send_json(
                200,
                {
                    "node_name": node_name,
                    "path": re_mod.validate_rel_path(rel_path),
                    "revisions": revisions,
                },
            )

        def _api_node_download(self, node_name: str, query: Dict[str, Any]) -> None:
            sess = self._require_auth()
            if sess is None:
                return
            at_time = (query.get("at", ["now"])[0] or "now").strip()
            rel_path = (query.get("path", [""])[0] or "").strip()
            fmt = (query.get("format", ["tar.gz"])[0] or "tar.gz").strip().lower()

            archive_path = ctx.engine.create_download_archive(
                node_name=node_name,
                restore_as_of=at_time,
                rel_path=rel_path,
                archive_format=fmt,
            )
            try:
                size = os.path.getsize(archive_path)
                base = _safe_filename(f"{node_name}-{os.path.basename(rel_path) if rel_path else 'all'}-{at_time}")
                ext = "tar.gz" if fmt == "tar.gz" else "zip"
                filename = f"{base}.{ext}"
                ctype = "application/gzip" if fmt == "tar.gz" else "application/zip"

                ctx.db.add_audit(
                    sess["user"]["username"],
                    "backup.download",
                    target=f"{node_name}/{rel_path}" if rel_path else node_name,
                    details={"restore_as_of": at_time, "format": fmt, "size_bytes": size},
                    ip_address=self._client_ip(),
                )

                self.send_response(200)
                self._send_security_headers()
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
                self.send_header("Content-Length", str(size))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if self.command != "HEAD":
                    with open(archive_path, "rb") as fh:
                        while True:
                            chunk = fh.read(65536)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
            finally:
                try:
                    os.unlink(archive_path)
                except OSError:
                    pass

        # -- Jobs / Backup / Hot Restore Handlers ---------------------------

        def _api_backups_run(self) -> None:
            sess = self._require_auth(roles=("admin", "operator"), check_csrf=True)
            if sess is None:
                return
            body = self._read_json_body()
            node_name = (str(body.get("node_name", "")).strip() or None)
            job = ctx.jobs.start_backup_job(
                username=sess["user"]["username"],
                ip_address=self._client_ip(),
                node_name=node_name,
            )
            self._send_json(202, {"ok": True, "job": job})

        def _api_restore_volume(self) -> None:
            sess = self._require_auth(roles=("admin", "operator"), check_csrf=True)
            if sess is None:
                return
            body = self._read_json_body()
            source_node = str(body.get("source_node", "")).strip()
            volume_name = str(body.get("volume_name", "")).strip()
            restore_as_of = str(body.get("restore_as_of", "now")).strip() or "now"
            target_node = str(body.get("target_node", "")).strip() or None
            target_volume_name = str(body.get("target_volume_name", "")).strip() or None
            pre_backup = bool(body.get("pre_backup", True))

            job = ctx.jobs.start_restore_volume_job(
                username=sess["user"]["username"],
                ip_address=self._client_ip(),
                source_node=source_node,
                volume_name=volume_name,
                restore_as_of=restore_as_of,
                target_node=target_node,
                target_volume_name=target_volume_name,
                pre_backup=pre_backup,
            )
            self._send_json(202, {"ok": True, "job": job})

        def _api_restore_node(self) -> None:
            sess = self._require_auth(roles=("admin", "operator"), check_csrf=True)
            if sess is None:
                return
            body = self._read_json_body()
            source_node = str(body.get("source_node", "")).strip()
            restore_as_of = str(body.get("restore_as_of", "now")).strip() or "now"
            target_node = str(body.get("target_node", "")).strip() or None
            pre_backup = bool(body.get("pre_backup", True))

            job = ctx.jobs.start_restore_node_job(
                username=sess["user"]["username"],
                ip_address=self._client_ip(),
                source_node=source_node,
                restore_as_of=restore_as_of,
                target_node=target_node,
                pre_backup=pre_backup,
            )
            self._send_json(202, {"ok": True, "job": job})

        def _api_jobs_list(self, query: Dict[str, Any]) -> None:
            if self._require_auth() is None:
                return
            try:
                limit = int(query.get("limit", ["50"])[0])
            except ValueError:
                limit = 50
            job_type = (query.get("type", [""])[0] or "").strip() or None
            jobs = ctx.db.list_jobs(limit=limit, job_type=job_type)
            self._send_json(200, {"jobs": jobs})

        def _api_job_detail(self, job_id: str) -> None:
            if self._require_auth() is None:
                return
            job = ctx.db.get_job(job_id)
            if job is None:
                raise KeyError(f"Job '{job_id}' not found.")
            self._send_json(200, {"job": job})

        # -- Retention Handlers ---------------------------------------------

        def _api_retention_get(self) -> None:
            if self._require_auth(roles=("admin", "operator")) is None:
                return
            self._send_json(200, {"retention": load_retention_settings(ctx.db)})

        def _api_retention_put(self) -> None:
            sess = self._require_auth(roles=("admin",), check_csrf=True)
            if sess is None:
                return
            body = self._read_json_body()
            current = load_retention_settings(ctx.db)
            keep_spec = str(body.get("keep_spec", current["keep_spec"])).strip()
            re_mod.validate_restore_point(keep_spec)
            if keep_spec == "now":
                raise re_mod.ValidationError("El periodo de retención no puede ser 'now'.")
            updated = {
                "enabled": bool(body.get("enabled", current["enabled"])),
                "keep_spec": keep_spec,
                "auto_prune": bool(body.get("auto_prune", current["auto_prune"])),
                "last_run_at": current.get("last_run_at"),
                "last_status": current.get("last_status"),
            }
            ctx.db.set_setting("retention", updated)
            ctx.db.add_audit(
                sess["user"]["username"],
                "settings.retention.update",
                details={"enabled": updated["enabled"], "keep_spec": updated["keep_spec"]},
                ip_address=self._client_ip(),
            )
            self._send_json(200, {"ok": True, "retention": updated})

        def _api_retention_purge(self) -> None:
            sess = self._require_auth(roles=("admin",), check_csrf=True)
            if sess is None:
                return
            body = self._read_json_body()
            current = load_retention_settings(ctx.db)
            older_than = str(body.get("older_than", current["keep_spec"])).strip()
            node_name = str(body.get("node_name", "")).strip() or None
            job = ctx.jobs.start_purge_job(
                username=sess["user"]["username"],
                ip_address=self._client_ip(),
                older_than=older_than,
                node_name=node_name,
            )
            self._send_json(202, {"ok": True, "job": job})

        # -- SMTP Handlers --------------------------------------------------

        def _api_smtp_get(self) -> None:
            if self._require_auth(roles=("admin",)) is None:
                return
            cfg = load_smtp_settings(ctx.db)
            self._send_json(200, {"smtp": public_smtp_settings(cfg)})

        def _api_smtp_put(self) -> None:
            sess = self._require_auth(roles=("admin",), check_csrf=True)
            if sess is None:
                return
            body = self._read_json_body()
            current = load_smtp_settings(ctx.db)
            encryption = str(body.get("encryption", current["encryption"])).strip().lower()
            if encryption not in ("none", "starttls", "ssl"):
                raise ValueError("Encryption must be one of: none, starttls, ssl.")

            new_pw = current.get("password", "")
            if body.get("clear_password"):
                new_pw = ""
            elif "password" in body and body["password"] is not None and str(body["password"]) != "":
                new_pw = str(body["password"])

            updated = {
                "host": str(body.get("host", current["host"])).strip(),
                "encryption": encryption,
                "sender": str(body.get("sender", current["sender"])).strip(),
                "username": str(body.get("username", current["username"])).strip(),
                "password": new_pw,
                "recipients": str(body.get("recipients", current["recipients"])).strip(),
                "notify_on_backup_failure": bool(
                    body.get("notify_on_backup_failure", current["notify_on_backup_failure"])
                ),
                "notify_on_restore": bool(body.get("notify_on_restore", current["notify_on_restore"])),
                "notify_daily_summary": bool(body.get("notify_daily_summary", current["notify_daily_summary"])),
                "notification_time": str(body.get("notification_time", current["notification_time"])).strip() or "23:00",
            }
            ctx.db.set_setting("smtp", updated)
            ctx.db.add_audit(
                sess["user"]["username"],
                "settings.smtp.update",
                details={"host": updated["host"], "encryption": updated["encryption"]},
                ip_address=self._client_ip(),
            )
            self._send_json(200, {"ok": True, "smtp": public_smtp_settings(updated)})

        def _api_smtp_test(self) -> None:
            sess = self._require_auth(roles=("admin",), check_csrf=True)
            if sess is None:
                return
            body = self._read_json_body()
            cfg = load_smtp_settings(ctx.db)
            override_rcpt = str(body.get("recipient", "")).strip()
            to_addrs = [override_rcpt] if override_rcpt else None
            send_smtp_email(
                cfg,
                subject=f"[{ctx.config.header_name}] Correo de prueba SMTP",
                body=(
                    f"Esta es una notificación de prueba enviada desde {ctx.config.header_name} "
                    f"por el usuario '{sess['user']['username']}'.\n"
                ),
                to_addresses=to_addrs,
            )
            ctx.db.add_audit(
                sess["user"]["username"],
                "settings.smtp.test",
                target=override_rcpt or cfg.get("recipients", ""),
                ip_address=self._client_ip(),
            )
            self._send_json(200, {"ok": True, "message": "Correo de prueba enviado correctamente."})

        # -- Users Handlers -------------------------------------------------

        def _api_users_list(self) -> None:
            if self._require_auth(roles=("admin",)) is None:
                return
            self._send_json(200, {"users": ctx.db.list_users()})

        def _api_users_create(self) -> None:
            sess = self._require_auth(roles=("admin",), check_csrf=True)
            if sess is None:
                return
            body = self._read_json_body()
            user = ctx.db.create_user(
                username=str(body.get("username", "")),
                password=str(body.get("password", "")),
                email=str(body.get("email", "")),
                role=str(body.get("role", "viewer")),
            )
            ctx.db.add_audit(
                sess["user"]["username"],
                "users.create",
                target=user["username"],
                details={"role": user["role"]},
                ip_address=self._client_ip(),
            )
            self._send_json(201, {"ok": True, "user": user})

        def _api_users_update(self, user_id: int) -> None:
            sess = self._require_auth(roles=("admin",), check_csrf=True)
            if sess is None:
                return
            body = self._read_json_body()
            user = ctx.db.update_user(
                user_id,
                email=body.get("email") if "email" in body else None,
                role=body.get("role") if "role" in body else None,
                is_active=body.get("is_active") if "is_active" in body else None,
                password=body.get("password") if "password" in body else None,
            )
            ctx.db.add_audit(
                sess["user"]["username"],
                "users.update",
                target=user["username"],
                details={"role": user["role"], "is_active": user["is_active"]},
                ip_address=self._client_ip(),
            )
            self._send_json(200, {"ok": True, "user": user})

        def _api_users_delete(self, user_id: int) -> None:
            sess = self._require_auth(roles=("admin",), check_csrf=True)
            if sess is None:
                return
            target = ctx.db.get_user_by_id(user_id)
            ctx.db.delete_user(user_id, acting_user_id=sess["user"]["id"])
            ctx.db.add_audit(
                sess["user"]["username"],
                "users.delete",
                target=target["username"] if target else str(user_id),
                ip_address=self._client_ip(),
            )
            self._send_json(200, {"ok": True})

        # -- Audit Handler --------------------------------------------------

        def _api_audit_list(self, query: Dict[str, Any]) -> None:
            if self._require_auth(roles=("admin", "operator")) is None:
                return
            try:
                limit = int(query.get("limit", ["100"])[0])
            except ValueError:
                limit = 100
            action = (query.get("action", [""])[0] or "").strip() or None
            logs = ctx.db.list_audit_logs(limit=limit, action=action)
            self._send_json(200, {"audit_logs": logs})

    return WebHandler


def create_http_server(ctx: DisasterManWebContext) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(
        (ctx.config.bind_host, ctx.config.bind_port),
        make_request_handler(ctx),
    )
    server.daemon_threads = True
    return server
