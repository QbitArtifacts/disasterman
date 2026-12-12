#!/usr/bin/env python3
"""Unit tests for server/restore_engine.py."""

import fcntl
import os
import shutil
import stat
import sys
import tarfile
import tempfile
import unittest
import zipfile

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(REPO_ROOT, "server"))

import restore_engine as re_mod  # noqa: E402


ANON_VOL = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"


class TestValidation(unittest.TestCase):
    def test_valid_and_invalid_node_names(self):
        self.assertEqual(re_mod.validate_node_name("worker-01.prod_a"), "worker-01.prod_a")
        for bad in ("", ".", "..", "../etc", "node/sub", "node name", "-bad"):
            with self.assertRaises(re_mod.ValidationError):
                re_mod.validate_node_name(bad)

    def test_valid_and_invalid_volume_names(self):
        self.assertEqual(re_mod.validate_volume_name("postgres_data"), "postgres_data")
        self.assertEqual(re_mod.validate_volume_name("app.v2-cache"), "app.v2-cache")
        for bad in (
            "",
            ".",
            "..",
            ".hidden",
            "metadata.db",
            "backingFsBlockDev",
            "rdiff-backup-data",
            ANON_VOL,
            "a/b",
            "../escape",
        ):
            with self.assertRaises(re_mod.ValidationError):
                re_mod.validate_volume_name(bad)

    def test_restore_point_validation(self):
        for ok in ("now", "1700000000", "7D", "24h", "3B", "2026-12-12", "2026-12-12T04:00:00Z"):
            self.assertEqual(re_mod.validate_restore_point(ok), ok)
        for bad in ("--force", "now; id", "../10D", "yesterday", "10D --exclude /"):
            with self.assertRaises(re_mod.ValidationError):
                re_mod.validate_restore_point(bad)

    def test_rel_path_validation(self):
        self.assertEqual(re_mod.validate_rel_path(""), "")
        self.assertEqual(re_mod.validate_rel_path("postgres_data/_data/file.sql"), "postgres_data/_data/file.sql")
        for bad in ("/etc/passwd", "postgres_data/../secret", "metadata.db", f"{ANON_VOL}/_data", "rdiff-backup-data/x"):
            with self.assertRaises(re_mod.ValidationError):
                re_mod.validate_rel_path(bad)


class TestNodeInfoParsing(unittest.TestCase):
    def test_parse_extended_node_info(self):
        raw = "\n".join([
            "NODE_NAME=worker-01",
            "VOLUMES_DIR=/volumes",
            "ALLOW_HOT_RESTORE=true",
            "VOLUMES_WRITABLE=true",
            f"EXCLUDE=/volumes/{ANON_VOL}",
            "VOLUME=redis_data 4096",
            "VOLUME=postgres_data 1048576",
            "VOLUME=metadata.db 512",
            f"VOLUME={ANON_VOL} 999",
        ])
        info = re_mod.DisasterManEngine._parse_node_info("10.0.1.5", raw)
        self.assertTrue(info.reachable)
        self.assertTrue(info.can_hot_restore)
        self.assertEqual(info.node_name, "worker-01")
        self.assertEqual(info.volumes_dir, "/volumes")
        self.assertEqual([v.name for v in info.volumes], ["postgres_data", "redis_data"])
        self.assertEqual(info.volumes[0].size_bytes, 1048576)
        self.assertEqual(info.excludes, [f"/volumes/{ANON_VOL}"])

    def test_parse_readonly_agent(self):
        raw = "\n".join([
            "NODE_NAME=worker-ro",
            "VOLUMES_DIR=/volumes",
            "ALLOW_HOT_RESTORE=false",
            "VOLUMES_WRITABLE=true",
        ])
        info = re_mod.DisasterManEngine._parse_node_info("10.0.1.6", raw)
        self.assertTrue(info.reachable)
        self.assertFalse(info.allow_hot_restore)
        self.assertFalse(info.can_hot_restore)


class TestEngineOperations(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dm-engine-test-")
        self.backups_dir = os.path.join(self.tmp, "backups")
        self.lock_dir = os.path.join(self.tmp, "locks")
        os.makedirs(self.backups_dir)
        os.makedirs(self.lock_dir)

        # Create a mock backup repository for node-a
        self.repo_a = os.path.join(self.backups_dir, "node-a")
        os.makedirs(os.path.join(self.repo_a, "rdiff-backup-data"))
        os.makedirs(os.path.join(self.repo_a, "postgres_data", "_data"))
        os.makedirs(os.path.join(self.repo_a, "redis_data", "_data"))
        os.makedirs(os.path.join(self.repo_a, ANON_VOL, "_data"))
        with open(os.path.join(self.repo_a, "postgres_data", "_data", "dump.sql"), "w", encoding="utf-8") as fh:
            fh.write("SELECT 1;\n")
        with open(os.path.join(self.repo_a, "redis_data", "_data", "dump.rdb"), "w", encoding="utf-8") as fh:
            fh.write("REDIS\n")
        with open(os.path.join(self.repo_a, "metadata.db"), "w", encoding="utf-8") as fh:
            fh.write("DOCKER_INTERNAL")
        with open(os.path.join(self.repo_a, "backingFsBlockDev"), "w", encoding="utf-8") as fh:
            fh.write("BLOCK")

        # Create a mock rdiff-backup script
        self.mock_rdiff = os.path.join(self.tmp, "mock-rdiff-backup.sh")
        with open(self.mock_rdiff, "w", encoding="utf-8") as fh:
            fh.write(
                """#!/usr/bin/env bash
set -euo pipefail
if [[ "${1:-}" == "--list-increments" ]]; then
    echo "1700000000 directory"
    echo "1700086400 missing"
    echo "1700172800 directory"
    exit 0
fi
if [[ "${1:-}" == "--list-at-time" ]]; then
    target="$3"
    if [[ "$target" == */node-a ]]; then
        echo "."
        echo "metadata.db"
        echo "backingFsBlockDev"
        echo "rdiff-backup-data"
        echo "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        echo "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef/_data"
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
if [[ "${1:-}" == "--force" && "${2:-}" == "--restore-as-of" ]]; then
    src="$4"
    dst="$5"
    cp -a "$src" "$dst"
    exit 0
fi
echo "Unexpected args: $*" >&2
exit 1
"""
            )
        os.chmod(self.mock_rdiff, stat.S_IRWXU)

        self.cfg = re_mod.EngineConfig(
            backups_dir=self.backups_dir,
            node_lock_dir=self.lock_dir,
            rdiff_backup_bin=self.mock_rdiff,
            agent_targets="",
        )
        self.engine = re_mod.DisasterManEngine(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_list_restore_points_filters_missing_and_sorts_newest_first(self):
        pts = self.engine.list_restore_points("node-a", "postgres_data")
        self.assertEqual(len(pts), 2)
        self.assertEqual(pts[0]["timestamp"], 1700172800)
        self.assertTrue(pts[0]["is_current"])
        self.assertEqual(pts[1]["timestamp"], 1700000000)
        self.assertFalse(pts[1]["is_current"])

    def test_list_volumes_at_time_excludes_docker_internals_and_anonymous(self):
        vols = self.engine.list_volumes_at_time("node-a", "1700000000")
        self.assertEqual(vols, ["postgres_data", "redis_data"])

    def test_browse_files_root_and_subdir(self):
        root_entries = self.engine.browse_files("node-a", "now", "")
        self.assertEqual(
            root_entries,
            [
                {"name": "postgres_data", "path": "postgres_data", "is_dir": True},
                {"name": "redis_data", "path": "redis_data", "is_dir": True},
            ],
        )
        sub_entries = self.engine.browse_files("node-a", "now", "postgres_data/_data")
        self.assertEqual(
            sub_entries,
            [{"name": "dump.sql", "path": "postgres_data/_data/dump.sql", "is_dir": False}],
        )

    def test_create_download_archive_tar_and_zip_strips_internals(self):
        tar_dest = os.path.join(self.tmp, "node-a.tar.gz")
        out_tar = self.engine.create_download_archive("node-a", "now", "", "tar.gz", tar_dest)
        self.assertEqual(out_tar, tar_dest)
        with tarfile.open(tar_dest, "r:gz") as tf:
            names = tf.getnames()
        self.assertTrue(any(n.endswith("postgres_data/_data/dump.sql") for n in names))
        self.assertFalse(any("metadata.db" in n for n in names))
        self.assertFalse(any("backingFsBlockDev" in n for n in names))
        self.assertFalse(any(ANON_VOL in n for n in names))

        zip_dest = os.path.join(self.tmp, "pg.zip")
        out_zip = self.engine.create_download_archive("node-a", "now", "postgres_data", "zip", zip_dest)
        self.assertEqual(out_zip, zip_dest)
        with zipfile.ZipFile(zip_dest, "r") as zf:
            znames = zf.namelist()
        self.assertIn("postgres_data/_data/dump.sql", znames)

    def test_per_node_lock_mutual_exclusion(self):
        lock_file = os.path.join(self.lock_dir, "disasterman-node-node-a.lock")
        fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(re_mod.NodeLockedError):
                with self.engine.acquire_node_locks("node-a"):
                    pass
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        # Once unlocked, acquisition succeeds
        with self.engine.acquire_node_locks("node-a"):
            pass

    def test_inventory_combines_live_and_offline_repos(self):
        live_agent = re_mod.AgentNodeInfo(
            target="10.0.0.10",
            reachable=True,
            node_name="node-a",
            volumes_dir="/volumes",
            allow_hot_restore=True,
            volumes_writable=True,
            volumes=[re_mod.LiveVolumeInfo(name="postgres_data", size_bytes=2048)],
            excludes=[f"/volumes/{ANON_VOL}"],
        )
        self.engine.discover_agents = lambda: ({"node-a": live_agent}, [{"target": "10.0.0.99", "error": "timeout"}])
        inv = self.engine.get_inventory()
        self.assertEqual(len(inv["nodes"]), 1)
        node = inv["nodes"][0]
        self.assertTrue(node["online"])
        self.assertTrue(node["can_hot_restore"])
        self.assertTrue(node["has_backup"])
        self.assertEqual(node["anonymous_excluded_count"], 1)
        self.assertEqual(len(inv["unreachable_targets"]), 1)

    def test_same_node_pre_backup_pins_now_and_nb_before_safety_backup(self):
        live_agent = re_mod.AgentNodeInfo(
            target="10.0.0.10",
            reachable=True,
            node_name="node-a",
            volumes_dir="/volumes",
            allow_hot_restore=True,
            volumes_writable=True,
            volumes=[re_mod.LiveVolumeInfo(name="postgres_data", size_bytes=2048)],
            excludes=[],
        )
        self.engine.discover_agents = lambda: ({"node-a": live_agent}, [])

        events = []

        def fake_safety(_agent):
            events.append(("safety_backup", None))

        def fake_restore(source_repo_path, volume_name, at_time, agent, target_volume_name):
            events.append(("restore", volume_name, at_time))

        self.engine._run_safety_backup_locked = fake_safety
        self.engine._restore_single_volume_locked = fake_restore

        # --at now --pre-backup must pin to latest pre-backup increment (1700172800) BEFORE safety backup
        res_now = self.engine.restore_volume("node-a", "postgres_data", restore_as_of="now", pre_backup=True)
        self.assertEqual(res_now["resolved_restore_as_of"], "1700172800")
        self.assertEqual(events, [("safety_backup", None), ("restore", "postgres_data", "1700172800")])

        # --at 1B --pre-backup must pin to second-newest increment (1700000000) BEFORE safety backup
        events.clear()
        res_1b = self.engine.restore_node("node-a", restore_as_of="1B", pre_backup=True)
        self.assertEqual(res_1b["resolved_restore_as_of"], "1700000000")
        self.assertEqual(
            events,
            [
                ("safety_backup", None),
                ("restore", "postgres_data", "1700000000"),
                ("restore", "redis_data", "1700000000"),
            ],
        )

        # Out-of-range <N>B must raise NotFoundError BEFORE running safety backup
        events.clear()
        with self.assertRaises(re_mod.NotFoundError):
            self.engine.restore_volume("node-a", "postgres_data", restore_as_of="5B", pre_backup=True)
        self.assertEqual(events, [])


if __name__ == "__main__":
    unittest.main()
