#!/usr/bin/env python3
"""Entry point for the DisasterMan custom web administration panel."""

from __future__ import annotations

import datetime
import os
import signal
import sys


# Ensure sibling modules (server/web and server/) are importable both inside the
# Docker image (/opt/disasterman/web + /usr/local/bin) and in local repo checkouts.
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_PARENT_DIR = os.path.dirname(_THIS_DIR)
for _p in (_THIS_DIR, _PARENT_DIR, "/usr/local/bin"):
    if _p and _p not in sys.path and os.path.isdir(_p):
        sys.path.insert(0, _p)

from app import DisasterManWebContext, WebConfig, create_http_server  # noqa: E402
from db import Database  # noqa: E402
from jobs import JobRunner  # noqa: E402
import restore_engine as re_mod  # noqa: E402


def _log(level: str, msg: str) -> None:
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sys.stderr.write(f"[{ts}] [{level}] [web] {msg}\n")
    sys.stderr.flush()


def main() -> int:
    conf_dir = os.environ.get("RDIFFWEB_CONF_DIR", "/etc/rdiffweb")
    db_path = os.environ.get("DISASTERMAN_DB_PATH") or os.path.join(conf_dir, "disasterman.db")

    admin_user = os.environ.get("ADMIN_USER", "admin").strip() or "admin"
    admin_password = (
        os.environ.get("DISASTERMAN_ADMIN_PASSWORD")
        or os.environ.get("RDIFFWEB_ADMIN_PASSWORD")
        or os.environ.get("ADMIN_PASSWORD")
        or ""
    )

    bind_host = os.environ.get("WEB_HOST", "0.0.0.0")
    try:
        bind_port = int(os.environ.get("WEB_PORT", "8080"))
    except ValueError:
        _log("ERROR", "Invalid WEB_PORT value.")
        return 1

    try:
        rate_max = max(1, int(os.environ.get("LOGIN_RATE_LIMIT_MAX", "10")))
    except ValueError:
        rate_max = 10
    try:
        rate_window = max(10, int(os.environ.get("LOGIN_RATE_LIMIT_WINDOW", "900")))
    except ValueError:
        rate_window = 900

    db = Database(db_path)
    if admin_password:
        db.ensure_admin_user(admin_user, admin_password)
    elif db.get_user_by_username(admin_user) is None:
        _log("ERROR", "No admin password provided and admin user does not exist in database.")
        db.close()
        return 1
    db.mark_stale_jobs_failed()

    engine_cfg = re_mod.EngineConfig.from_env()
    engine = re_mod.DisasterManEngine(engine_cfg)
    pull_script = os.environ.get("PULL_BACKUP_SCRIPT", "/usr/local/bin/pull_backups.sh")
    header_name = os.environ.get("HEADER_NAME", "DisasterMan").strip() or "DisasterMan"

    jobs = JobRunner(db, engine, pull_script=pull_script, header_name=header_name)
    external_url = os.environ.get("EXTERNAL_URL", "").strip()
    trust_proxy_env = os.environ.get("TRUST_PROXY_HEADERS", "").strip().lower()
    trust_proxy_headers = (
        trust_proxy_env == "true" if trust_proxy_env in ("true", "false") else bool(external_url)
    )
    web_cfg = WebConfig(
        bind_host=bind_host,
        bind_port=bind_port,
        header_name=header_name,
        default_theme=os.environ.get("DEFAULT_THEME", "orange").strip().lower() or "orange",
        external_url=external_url,
        cron_schedule=os.environ.get("CRON_SCHEDULE", "0 4 * * *").strip() or "0 4 * * *",
        resolved_mode=os.environ.get("RESOLVED_MODE", "pull").strip() or "pull",
        login_rate_limit_max=rate_max,
        login_rate_limit_window=rate_window,
        trust_proxy_headers=trust_proxy_headers,
    )

    ctx = DisasterManWebContext(db=db, engine=engine, jobs=jobs, config=web_cfg)
    server = create_http_server(ctx)

    def _stop(signum, _frame):
        _log("INFO", f"Received signal {signum}, shutting down DisasterMan web panel...")
        raise SystemExit(0)

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    _log("INFO", f"DisasterMan web panel listening on {bind_host}:{bind_port} (db='{db_path}', backups='{engine_cfg.backups_dir}').")
    try:
        server.serve_forever(poll_interval=0.5)
    except SystemExit:
        pass
    finally:
        server.server_close()
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
