#!/usr/bin/env python3
"""Automated tests for the DisasterMan custom web panel (server/web/)."""

from __future__ import annotations

import http.client
import io
import json
import os
import shutil
import stat
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest import mock
import zipfile

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(REPO_ROOT, "server"))
sys.path.insert(0, os.path.join(REPO_ROOT, "server", "web"))

import restore_engine as re_mod  # noqa: E402
from db import Database  # noqa: E402
from jobs import JobRunner  # noqa: E402
from app import DisasterManWebContext, WebConfig, create_http_server  # noqa: E402


ANON_VOL = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"


class TestClient:
    """Minimal stdlib HTTP client with cookie jar and CSRF support."""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self.cookie = ""
        self.csrf_token = ""

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body=None,
        headers=None,
        include_csrf: bool = True,
    ):
        hdrs = dict(headers or {})
        if self.cookie:
            hdrs["Cookie"] = self.cookie
        if include_csrf and method not in ("GET", "HEAD") and self.csrf_token:
            hdrs.setdefault("X-CSRF-Token", self.csrf_token)
        body_bytes = None
        if json_body is not None:
            body_bytes = json.dumps(json_body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"

        conn = http.client.HTTPConnection(self.host, self.port, timeout=10)
        try:
            conn.request(method, path, body=body_bytes, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            set_cookie = resp_headers.get("set-cookie", "")
            if set_cookie:
                cookie_kv = set_cookie.split(";", 1)[0].strip()
                if cookie_kv.endswith("="):
                    self.cookie = ""
                else:
                    self.cookie = cookie_kv
            data = None
            if "application/json" in resp_headers.get("content-type", ""):
                data = json.loads(raw.decode("utf-8"))
            return resp.status, resp_headers, raw, data
        finally:
            conn.close()

    def login(self, username: str, password: str):
        status, hdrs, raw, data = self.request(
            "POST",
            "/api/auth/login",
            json_body={"username": username, "password": password},
            include_csrf=False,
        )
        if status == 200 and data:
            self.csrf_token = data.get("csrf_token", "")
        return status, hdrs, data


class TestDisasterManWebPanel(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dm-web-test-")
        self.backups_dir = os.path.join(self.tmp, "backups")
        self.lock_dir = os.path.join(self.tmp, "locks")
        self.db_path = os.path.join(self.tmp, "disasterman.db")
        os.makedirs(self.backups_dir)
        os.makedirs(self.lock_dir)

        # Create realistic backup repo for worker-01
        self.repo_w1 = os.path.join(self.backups_dir, "worker-01")
        os.makedirs(os.path.join(self.repo_w1, "rdiff-backup-data"))
        os.makedirs(os.path.join(self.repo_w1, "postgres_data", "_data"))
        os.makedirs(os.path.join(self.repo_w1, "redis_data", "_data"))
        with open(os.path.join(self.repo_w1, "postgres_data", "_data", "dump.sql"), "w", encoding="utf-8") as fh:
            fh.write("SELECT 42;\n")
        with open(os.path.join(self.repo_w1, "redis_data", "_data", "dump.rdb"), "w", encoding="utf-8") as fh:
            fh.write("REDIS_DATA\n")

        # Create mock rdiff-backup binary
        self.purge_log = os.path.join(self.tmp, "purge.log")
        self.mock_rdiff = os.path.join(self.tmp, "mock-rdiff-backup.sh")
        with open(self.mock_rdiff, "w", encoding="utf-8") as fh:
            fh.write(
                f"""#!/usr/bin/env bash
set -euo pipefail
if [[ "${{1:-}}" == "--list-increments" ]]; then
    echo "1700000000 directory"
    echo "1700086400 directory"
    exit 0
fi
if [[ "${{1:-}}" == "--list-at-time" ]]; then
    target="$3"
    if [[ "$target" == */worker-01 ]]; then
        echo "."
        echo "metadata.db"
        echo "postgres_data"
        echo "postgres_data/_data"
        echo "postgres_data/_data/dump.sql"
        echo "redis_data"
        echo "redis_data/_data"
        echo "redis_data/_data/dump.rdb"
    elif [[ "$target" == */postgres_data ]]; then
        echo "."
        echo "_data"
        echo "_data/dump.sql"
    elif [[ "$target" == */postgres_data/_data ]]; then
        echo "."
        echo "dump.sql"
    fi
    exit 0
fi
if [[ "${{1:-}}" == "--remove-older-than" ]]; then
    echo "PURGE $2 $4" >> "{self.purge_log}"
    echo "Deleting increments older than $2"
    exit 0
fi
if [[ "${{1:-}}" == "--force" && "${{2:-}}" == "--restore-as-of" ]]; then
    cp -a "$4" "$5"
    exit 0
fi
exit 1
"""
            )
        os.chmod(self.mock_rdiff, stat.S_IRWXU)

        # Create mock pull_backups.sh
        self.mock_pull_script = os.path.join(self.tmp, "mock-pull.sh")
        with open(self.mock_pull_script, "w", encoding="utf-8") as fh:
            fh.write("#!/usr/bin/env bash\necho 'Pull backup cycle finished: succeeded=1, failed=0.'\nexit 0\n")
        os.chmod(self.mock_pull_script, stat.S_IRWXU)

        self.db = Database(self.db_path)
        self.db.ensure_admin_user("admin", "StrongAdminPass123!")

        cfg = re_mod.EngineConfig(
            backups_dir=self.backups_dir,
            node_lock_dir=self.lock_dir,
            rdiff_backup_bin=self.mock_rdiff,
            agent_targets="",
        )
        self.engine = re_mod.DisasterManEngine(cfg)

        # Mock live agent discovery and low-level SSH backup/restore calls
        self.live_agent = re_mod.AgentNodeInfo(
            target="10.0.0.11",
            reachable=True,
            node_name="worker-01",
            volumes_dir="/volumes",
            allow_hot_restore=True,
            volumes_writable=True,
            volumes=[
                re_mod.LiveVolumeInfo(name="postgres_data", size_bytes=4096),
                re_mod.LiveVolumeInfo(name="redis_data", size_bytes=2048),
            ],
            excludes=[f"/volumes/{ANON_VOL}"],
        )
        self.engine.discover_agents = lambda: ({"worker-01": self.live_agent}, [])
        self.restore_events = []
        self.engine._run_safety_backup_locked = lambda agent: self.restore_events.append(("safety_backup", agent.node_name))
        self.engine._restore_single_volume_locked = (
            lambda source_repo_path, volume_name, at_time, agent, target_volume_name: self.restore_events.append(
                ("restore", volume_name, at_time, agent.node_name, target_volume_name)
            )
        )

        self.jobs = JobRunner(self.db, self.engine, pull_script=self.mock_pull_script)
        web_cfg = WebConfig(
            bind_host="127.0.0.1",
            bind_port=0,
            header_name="DisasterMan Test",
            default_theme="orange",
            cron_schedule="0 4 * * *",
            resolved_mode="pull",
            login_rate_limit_max=3,
            login_rate_limit_window=60,
        )
        self.ctx = DisasterManWebContext(self.db, self.engine, self.jobs, web_cfg)
        self.server = create_http_server(self.ctx)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.db.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _wait_job(self, client: TestClient, job_id: str, timeout: float = 5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status, _hdrs, _raw, data = client.request("GET", f"/api/jobs/{job_id}")
            self.assertEqual(status, 200)
            job = data["job"]
            if job["status"] in ("succeeded", "failed"):
                return job
            time.sleep(0.05)
        self.fail(f"Job {job_id} did not finish within {timeout}s")

    def test_health_and_static_spa(self):
        c = TestClient("127.0.0.1", self.port)
        st, _h, _r, data = c.request("GET", "/health")
        self.assertEqual(st, 200)
        self.assertTrue(data["ok"])

        st, hdrs, raw, _d = c.request("GET", "/login/")
        self.assertEqual(st, 200)
        self.assertIn("text/html", hdrs.get("content-type", ""))
        self.assertIn(b"DisasterMan", raw)

        # Unauthenticated API call returns 401
        st, _h, _r, _d = c.request("GET", "/api/dashboard")
        self.assertEqual(st, 401)

    def test_login_rate_limit_csrf_and_logout(self):
        c = TestClient("127.0.0.1", self.port)
        for _ in range(3):
            st, _h, _d = c.login("admin", "wrong-pass")
            self.assertEqual(st, 401)

        # 4th attempt is rate-limited (429)
        st, hdrs, _d = c.login("admin", "StrongAdminPass123!")
        self.assertEqual(st, 429)
        self.assertIn("retry-after", hdrs)

        # Clear rate limit for clean login test
        self.db.clear_failed_logins("127.0.0.1:admin")
        st, hdrs, data = c.login("admin", "StrongAdminPass123!")
        self.assertEqual(st, 200)
        self.assertIn("httponly", hdrs.get("set-cookie", "").lower())
        self.assertIn("samesite=lax", hdrs.get("set-cookie", "").lower())
        self.assertTrue(data["csrf_token"])

        # Missing CSRF token rejected with 403
        st, _h, _r, _d = c.request("POST", "/api/backups/run", json_body={}, include_csrf=False)
        self.assertEqual(st, 403)

        # Logout invalidates session
        st, _h, _r, _d = c.request("POST", "/api/auth/logout")
        self.assertEqual(st, 200)
        st, _h, _r, _d = c.request("GET", "/api/dashboard")
        self.assertEqual(st, 401)

    def test_dashboard_nodes_browse_revisions_and_downloads(self):
        c = TestClient("127.0.0.1", self.port)
        st, _h, _d = c.login("admin", "StrongAdminPass123!")
        self.assertEqual(st, 200)

        st, _h, _r, dash = c.request("GET", "/api/dashboard")
        self.assertEqual(st, 200)
        self.assertEqual(dash["summary"]["online_nodes"], 1)
        self.assertEqual(dash["summary"]["protected_volumes"], 2)
        self.assertIsNotNone(dash["summary"]["next_scheduled_iso"])
        self.assertGreater(dash["summary"]["total_backup_bytes"], 0)

        # Node detail + restore points
        st, _h, _r, detail = c.request("GET", "/api/nodes/worker-01")
        self.assertEqual(st, 200)
        self.assertEqual(len(detail["restore_points"]), 2)

        # Volumes at time
        st, _h, _r, vols = c.request("GET", "/api/nodes/worker-01/volumes-at?at=1700000000")
        self.assertEqual(st, 200)
        self.assertEqual(vols["volumes"], ["postgres_data", "redis_data"])

        # Browse files at date
        st, _h, _r, br = c.request("GET", "/api/nodes/worker-01/browse?at=now&path=postgres_data/_data")
        self.assertEqual(st, 200)
        self.assertEqual(br["entries"], [{"name": "dump.sql", "path": "postgres_data/_data/dump.sql", "is_dir": False}])

        # File revision history
        st, _h, _r, rev = c.request("GET", "/api/nodes/worker-01/revisions?path=postgres_data/_data/dump.sql")
        self.assertEqual(st, 200)
        self.assertEqual(len(rev["revisions"]), 2)

        # Download tar.gz
        st, hdrs, raw, _d = c.request("GET", "/api/nodes/worker-01/download?at=now&path=postgres_data&format=tar.gz")
        self.assertEqual(st, 200)
        self.assertIn("application/gzip", hdrs.get("content-type", ""))
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tf:
            self.assertTrue(any(n.endswith("postgres_data/_data/dump.sql") for n in tf.getnames()))

        # Download zip
        st, hdrs, raw, _d = c.request("GET", "/api/nodes/worker-01/download?at=now&path=postgres_data&format=zip")
        self.assertEqual(st, 200)
        self.assertIn("application/zip", hdrs.get("content-type", ""))
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            self.assertIn("postgres_data/_data/dump.sql", zf.namelist())

    def test_async_backup_hot_restore_and_retention_purge_jobs(self):
        c = TestClient("127.0.0.1", self.port)
        self.assertEqual(c.login("admin", "StrongAdminPass123!")[0], 200)

        # 1. Manual full-cluster backup job
        st, _h, _r, data = c.request("POST", "/api/backups/run", json_body={})
        self.assertEqual(st, 202)
        job = self._wait_job(c, data["job"]["id"])
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(job["progress"], 100)

        # 2. Hot restore single volume with pre-backup
        self.restore_events.clear()
        st, _h, _r, data = c.request(
            "POST",
            "/api/restore/volume",
            json_body={
                "source_node": "worker-01",
                "volume_name": "postgres_data",
                "restore_as_of": "now",
                "target_node": "worker-01",
                "target_volume_name": "postgres_data_copy",
                "pre_backup": True,
            },
        )
        self.assertEqual(st, 202)
        job = self._wait_job(c, data["job"]["id"])
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(
            self.restore_events,
            [
                ("safety_backup", "worker-01"),
                ("restore", "postgres_data", "1700086400", "worker-01", "postgres_data_copy"),
            ],
        )

        # 3. Hot restore full node
        self.restore_events.clear()
        st, _h, _r, data = c.request(
            "POST",
            "/api/restore/node",
            json_body={
                "source_node": "worker-01",
                "restore_as_of": "1700000000",
                "target_node": "worker-01",
                "pre_backup": False,
            },
        )
        self.assertEqual(st, 202)
        job = self._wait_job(c, data["job"]["id"])
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(len(self.restore_events), 2)

        # 4. Retention settings & purge job
        st, _h, _r, ret = c.request(
            "PUT",
            "/api/settings/retention",
            json_body={"enabled": True, "keep_spec": "30D", "auto_prune": True},
        )
        self.assertEqual(st, 200)
        self.assertEqual(ret["retention"]["keep_spec"], "30D")

        st, _h, _r, data = c.request("POST", "/api/retention/purge", json_body={"older_than": "30D"})
        self.assertEqual(st, 202)
        job = self._wait_job(c, data["job"]["id"])
        self.assertEqual(job["status"], "succeeded")
        with open(self.purge_log, "r", encoding="utf-8") as fh:
            self.assertIn("PURGE 30D", fh.read())

        # Audit log recorded operations
        st, _h, _r, audit = c.request("GET", "/api/audit?limit=50")
        self.assertEqual(st, 200)
        actions = {row["action"] for row in audit["audit_logs"]}
        self.assertIn("restore.volume.complete", actions)
        self.assertIn("restore.node.complete", actions)
        self.assertIn("retention.purge.complete", actions)

    def test_users_rbac_and_smtp_settings(self):
        admin_c = TestClient("127.0.0.1", self.port)
        self.assertEqual(admin_c.login("admin", "StrongAdminPass123!")[0], 200)

        # Create operator and viewer
        st, _h, _r, op_res = admin_c.request(
            "POST",
            "/api/users",
            json_body={"username": "ops1", "password": "OpsPassword123", "email": "ops@example.com", "role": "operator"},
        )
        self.assertEqual(st, 201)
        st, _h, _r, vw_res = admin_c.request(
            "POST",
            "/api/users",
            json_body={"username": "view1", "password": "ViewPassword123", "email": "view@example.com", "role": "viewer"},
        )
        self.assertEqual(st, 201)

        # Viewer can read dashboard but cannot trigger backup, restore, or admin endpoints
        viewer_c = TestClient("127.0.0.1", self.port)
        self.assertEqual(viewer_c.login("view1", "ViewPassword123")[0], 200)
        self.assertEqual(viewer_c.request("GET", "/api/dashboard")[0], 200)
        self.assertEqual(viewer_c.request("POST", "/api/backups/run", json_body={})[0], 403)
        self.assertEqual(viewer_c.request("GET", "/api/users")[0], 403)
        self.assertEqual(viewer_c.request("GET", "/api/settings/smtp")[0], 403)

        # Operator can trigger backups but cannot manage users or purge retention
        op_c = TestClient("127.0.0.1", self.port)
        self.assertEqual(op_c.login("ops1", "OpsPassword123")[0], 200)
        st, _h, _r, job_res = op_c.request("POST", "/api/backups/run", json_body={})
        self.assertEqual(st, 202)
        self._wait_job(op_c, job_res["job"]["id"])
        self.assertEqual(op_c.request("GET", "/api/users")[0], 403)
        self.assertEqual(op_c.request("POST", "/api/retention/purge", json_body={"older_than": "30D"})[0], 403)

        # Operator changes own password
        self.assertEqual(
            op_c.request("POST", "/api/auth/password", json_body={"current_password": "OpsPassword123", "new_password": "NewOpsPassword456"})[0],
            200,
        )
        op_c2 = TestClient("127.0.0.1", self.port)
        self.assertEqual(op_c2.login("ops1", "NewOpsPassword456")[0], 200)

        # Admin cannot delete self or demote last admin
        admin_user = self.db.get_user_by_username("admin")
        self.assertEqual(admin_c.request("DELETE", f"/api/users/{admin_user['id']}")[0], 400)
        self.assertEqual(admin_c.request("PUT", f"/api/users/{admin_user['id']}", json_body={"role": "viewer"})[0], 400)

        # Admin deletes viewer
        self.assertEqual(admin_c.request("DELETE", f"/api/users/{vw_res['user']['id']}")[0], 200)

        # SMTP config persistence (password masked) + mocked test email
        st, _h, _r, smtp_res = admin_c.request(
            "PUT",
            "/api/settings/smtp",
            json_body={
                "host": "smtp.example.com:587",
                "encryption": "starttls",
                "sender": "dm@example.com",
                "username": "dm@example.com",
                "password": "super-secret-smtp-password",
                "recipients": "ops@example.com",
                "notify_on_backup_failure": True,
                "notify_on_restore": True,
            },
        )
        self.assertEqual(st, 200)
        self.assertTrue(smtp_res["smtp"]["password_set"])
        self.assertNotIn("password", smtp_res["smtp"])

        with mock.patch("smtplib.SMTP") as mock_smtp:
            inst = mock_smtp.return_value.__enter__.return_value
            st, _h, _r, test_res = admin_c.request("POST", "/api/settings/smtp/test", json_body={})
            self.assertEqual(st, 200)
            self.assertTrue(test_res["ok"])
            inst.starttls.assert_called_once()
            inst.login.assert_called_once_with("dm@example.com", "super-secret-smtp-password")
            inst.send_message.assert_called_once()


if __name__ == "__main__":
    unittest.main()
