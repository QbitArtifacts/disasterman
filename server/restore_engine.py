#!/usr/bin/env python3
"""DisasterMan inventory, browsing, archive download, and hot-restore engine.

Reusable server-side module (stdlib-only) providing:
- Real-time discovery of active Swarm agent replicas and their named volumes.
- Combined inventory of live Swarm nodes and historical rdiff-backup repositories.
- Listing of restore points (increments) per node or volume.
- Browsing backup contents at any restore point.
- Creating downloadable tar.gz / zip archives from any restore point.
- Hot restore of a single named volume (same-node or cross-node) or a full node
  directly onto an active Swarm node's Docker volumes directory, excluding Docker
  internal files (metadata.db, backingFsBlockDev) and 64-hex anonymous volumes,
  with per-node mutual-exclusion locking and optional pre-restore safety backup.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
import datetime
import fcntl
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Callable, Dict, Iterator, List, Optional, Sequence, Tuple
import zipfile


# ---------------------------------------------------------------------------
# Constants & Validation Patterns
# ---------------------------------------------------------------------------

NODE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
VOLUME_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$")
ANON_VOLUME_RE = re.compile(r"^[a-f0-9]{64}$")
VOLUMES_DIR_RE = re.compile(r"^/[A-Za-z0-9._/-]*$")
RESTORE_TIME_RE = re.compile(
    r"^(now|\d+|\d+[smhDWMY]|\d+B|\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}(Z|[+-]\d{2}:?\d{2})?)?)$"
)

DOCKER_INTERNAL_ENTRIES = frozenset({
    "metadata.db",
    "backingFsBlockDev",
    "rdiff-backup-data",
})

EXIT_LOCKED = 75
EXIT_REFUSED = 126


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class RestoreEngineError(Exception):
    """Base exception for restore engine failures."""
    exit_code: int = 1


class ValidationError(RestoreEngineError):
    """Raised when an input identifier, path, or timestamp is invalid."""
    exit_code: int = 2


class NotFoundError(RestoreEngineError):
    """Raised when a backup repository, volume, or restore point does not exist."""
    exit_code: int = 3


class AgentOfflineError(RestoreEngineError):
    """Raised when a target Swarm node is not reachable."""
    exit_code: int = 4


class RestoreNotAllowedError(RestoreEngineError):
    """Raised when hot restore is disabled or volumes are mounted read-only."""
    exit_code: int = EXIT_REFUSED


class NodeLockedError(RestoreEngineError):
    """Raised when a backup or restore lock is already held for a node."""
    exit_code: int = EXIT_LOCKED


class CommandError(RestoreEngineError):
    """Raised when an external SSH or rdiff-backup command fails."""
    exit_code: int = 1


# ---------------------------------------------------------------------------
# Validation Helpers
# ---------------------------------------------------------------------------

def is_anonymous_volume(name: str) -> bool:
    return bool(ANON_VOLUME_RE.match(name))


def is_docker_internal_entry(name: str) -> bool:
    return name in DOCKER_INTERNAL_ENTRIES or name.startswith(".")


def is_valid_node_name(name: str) -> bool:
    return bool(name) and name not in (".", "..") and bool(NODE_NAME_RE.match(name))


def validate_node_name(name: str) -> str:
    if not is_valid_node_name(name):
        raise ValidationError(f"Invalid node name: '{name}'")
    return name


def is_valid_volume_name(name: str) -> bool:
    if not name or name in (".", ".."):
        return False
    if is_docker_internal_entry(name) or is_anonymous_volume(name):
        return False
    return bool(VOLUME_NAME_RE.match(name))


def validate_volume_name(name: str) -> str:
    if not is_valid_volume_name(name):
        raise ValidationError(
            f"Invalid or protected volume name: '{name}' "
            "(anonymous volumes and Docker internal files are not allowed)."
        )
    return name


def validate_volumes_dir(path: str) -> str:
    if not path or ".." in path or not VOLUMES_DIR_RE.match(path):
        raise ValidationError(f"Invalid remote volumes directory: '{path}'")
    return path.rstrip("/") or "/"


def validate_restore_point(restore_as_of: str) -> str:
    value = (restore_as_of or "now").strip()
    if not value or value.startswith("-") or not RESTORE_TIME_RE.match(value):
        raise ValidationError(f"Invalid restore point specification: '{restore_as_of}'")
    return value


def validate_rel_path(rel_path: str) -> str:
    if not rel_path:
        return ""
    if "\x00" in rel_path or rel_path.startswith("/"):
        raise ValidationError(f"Invalid relative path: '{rel_path}'")
    cleaned = rel_path.strip("/")
    if not cleaned:
        return ""
    parts = cleaned.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise ValidationError(f"Invalid path segment in '{rel_path}'")
    if is_docker_internal_entry(parts[0]) or is_anonymous_volume(parts[0]):
        raise ValidationError(f"Access to protected path '{rel_path}' is not allowed")
    return "/".join(parts)


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------

@dataclass
class LiveVolumeInfo:
    name: str
    size_bytes: int = 0


@dataclass
class AgentNodeInfo:
    target: str
    reachable: bool
    node_name: Optional[str] = None
    volumes_dir: str = "/volumes"
    allow_hot_restore: bool = False
    volumes_writable: bool = False
    volumes: List[LiveVolumeInfo] = field(default_factory=list)
    excludes: List[str] = field(default_factory=list)
    error: Optional[str] = None

    @property
    def can_hot_restore(self) -> bool:
        return self.reachable and self.allow_hot_restore and self.volumes_writable


@dataclass
class EngineConfig:
    backups_dir: str = "/backups"
    node_lock_dir: str = "/var/lock/disasterman"
    pull_lock_file: str = "/var/lock/disasterman/disasterman-pull.lock"
    server_ssh_identity_file: str = "/home/disasterman/.ssh/server_key"
    agent_known_hosts_dest: str = "/home/disasterman/.ssh/agent_known_hosts"
    agent_strict_host_key_checking: str = "auto"
    agent_service: str = "agent"
    agent_discovery_host: str = ""
    agent_targets: str = ""
    agent_ssh_port: int = 2222
    agent_ssh_user: str = "root"
    agent_host_key_alias: str = "disasterman-agent"
    ssh_connect_timeout: int = 15
    ssh_query_timeout: int = 20
    rdiff_backup_bin: str = "/usr/bin/rdiff-backup"
    ssh_bin: str = "ssh"

    def __post_init__(self) -> None:
        if not self.agent_discovery_host:
            self.agent_discovery_host = f"tasks.{self.agent_service}"

    @classmethod
    def _detect_default_ssh_paths(cls) -> Tuple[str, str]:
        """Auto-detect server SSH key and known_hosts across unprivileged and root server modes."""
        candidates = [
            os.path.expanduser("~/.ssh/server_key"),
            "/home/disasterman/.ssh/server_key",
            "/root/.ssh/server_key",
        ]
        seen = set()
        for key_path in candidates:
            if key_path in seen:
                continue
            seen.add(key_path)
            if os.access(key_path, os.R_OK):
                kh_path = os.path.join(os.path.dirname(key_path), "agent_known_hosts")
                return key_path, kh_path
        return "/home/disasterman/.ssh/server_key", "/home/disasterman/.ssh/agent_known_hosts"

    @classmethod
    def from_env(cls, env: Optional[Dict[str, str]] = None) -> "EngineConfig":
        src = env if env is not None else os.environ
        pull_lock = src.get("PULL_LOCK_FILE", "/var/lock/disasterman/disasterman-pull.lock")
        node_lock_dir = src.get("NODE_LOCK_DIR") or os.path.dirname(pull_lock) or "/var/lock/disasterman"
        agent_service = src.get("AGENT_SERVICE", "agent")
        discovery_host = src.get("AGENT_DISCOVERY_HOST", f"tasks.{agent_service}")
        default_key, default_known_hosts = cls._detect_default_ssh_paths()
        key_file = src.get("SERVER_SSH_IDENTITY_FILE") or default_key
        if "AGENT_KNOWN_HOSTS_DEST" in src:
            known_hosts = src["AGENT_KNOWN_HOSTS_DEST"]
        else:
            known_hosts = default_known_hosts
        return cls(
            backups_dir=src.get("BACKUPS_DIR", "/backups"),
            node_lock_dir=node_lock_dir,
            pull_lock_file=pull_lock,
            server_ssh_identity_file=key_file,
            agent_known_hosts_dest=known_hosts,
            agent_strict_host_key_checking=src.get("AGENT_STRICT_HOST_KEY_CHECKING", "auto"),
            agent_service=agent_service,
            agent_discovery_host=discovery_host,
            agent_targets=src.get("AGENT_TARGETS", ""),
            agent_ssh_port=int(src.get("AGENT_SSH_PORT", "2222")),
            agent_ssh_user=src.get("AGENT_SSH_USER", "root"),
            agent_host_key_alias=src.get("AGENT_HOST_KEY_ALIAS", "disasterman-agent"),
            ssh_connect_timeout=int(src.get("SSH_CONNECT_TIMEOUT", "15")),
            ssh_query_timeout=int(src.get("SSH_QUERY_TIMEOUT", "20")),
            rdiff_backup_bin=src.get("RDIFF_BACKUP_BIN", "/usr/bin/rdiff-backup"),
            ssh_bin=src.get("SSH_BIN", "ssh"),
        )

    def resolved_strict_host_key_checking(self) -> bool:
        mode = self.agent_strict_host_key_checking.strip().lower()
        if mode == "yes":
            return True
        if mode == "no":
            return False
        return bool(self.agent_known_hosts_dest and os.access(self.agent_known_hosts_dest, os.R_OK))


# ---------------------------------------------------------------------------
# Engine Implementation
# ---------------------------------------------------------------------------

class DisasterManEngine:
    """Core inventory, archive, and hot-restore engine for DisasterMan."""

    def __init__(self, config: Optional[EngineConfig] = None) -> None:
        self.config = config or EngineConfig.from_env()

    # -- SSH helpers --------------------------------------------------------

    def _ssh_common_opts(self) -> List[str]:
        cfg = self.config
        if not cfg.server_ssh_identity_file or not os.access(cfg.server_ssh_identity_file, os.R_OK):
            raise CommandError(
                f"Server SSH private key '{cfg.server_ssh_identity_file}' is missing or unreadable."
            )

        strict = cfg.resolved_strict_host_key_checking()
        if strict and (not cfg.agent_known_hosts_dest or not os.access(cfg.agent_known_hosts_dest, os.R_OK)):
            raise CommandError(
                f"Agent known_hosts file '{cfg.agent_known_hosts_dest}' is missing or unreadable "
                "while strict host key checking is enabled."
            )

        opts = [
            "-p", str(cfg.agent_ssh_port),
            "-l", cfg.agent_ssh_user,
            "-i", cfg.server_ssh_identity_file,
            "-o", "BatchMode=yes",
            "-o", "IdentitiesOnly=yes",
            "-o", f"ConnectTimeout={cfg.ssh_connect_timeout}",
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3",
        ]
        if strict:
            opts.extend([
                "-o", "StrictHostKeyChecking=yes",
                "-o", f"HostKeyAlias={cfg.agent_host_key_alias}",
                "-o", f"UserKnownHostsFile={cfg.agent_known_hosts_dest}",
            ])
        else:
            opts.extend([
                "-o", "StrictHostKeyChecking=no",
                "-o", "UserKnownHostsFile=/dev/null",
                "-o", "LogLevel=ERROR",
            ])
        return opts

    def _build_remote_schema(self, remote_command: str) -> str:
        parts = [shlex.quote(self.config.ssh_bin), "-C"]
        for opt in self._ssh_common_opts():
            parts.append(shlex.quote(opt))
        parts.append("%s")
        parts.append(remote_command)
        return " ".join(parts)

    # -- Locking ------------------------------------------------------------

    @contextmanager
    def acquire_node_locks(self, *node_names: str) -> Iterator[None]:
        """Acquire non-blocking per-node flock locks matching server/pull_backups.sh."""
        unique_nodes = sorted({validate_node_name(n) for n in node_names if n})
        os.makedirs(self.config.node_lock_dir, exist_ok=True)
        try:
            lock_dir_stat = os.stat(self.config.node_lock_dir)
        except OSError:
            lock_dir_stat = None

        fds: List[Tuple[str, int]] = []
        try:
            for node in unique_nodes:
                lock_path = os.path.join(self.config.node_lock_dir, f"disasterman-node-{node}.lock")
                existed = os.path.exists(lock_path)
                fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
                if not existed and os.geteuid() == 0 and lock_dir_stat is not None and lock_dir_stat.st_uid != 0:
                    try:
                        os.fchown(fd, lock_dir_stat.st_uid, lock_dir_stat.st_gid)
                    except OSError:
                        pass
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    os.close(fd)
                    raise NodeLockedError(
                        f"Another backup or restore operation is already running for node '{node}' "
                        f"(lock: {lock_path})."
                    )
                fds.append((node, fd))
            yield
        finally:
            for _node, fd in reversed(fds):
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(fd)
                except OSError:
                    pass

    # -- Discovery & Inventory ----------------------------------------------

    def discover_targets(self) -> List[str]:
        if self.config.agent_targets.strip():
            raw = self.config.agent_targets.replace(",", " ").split()
            return sorted({item.strip() for item in raw if item.strip()})

        try:
            infos = socket.getaddrinfo(
                self.config.agent_discovery_host,
                None,
                type=socket.SOCK_STREAM,
            )
        except socket.gaierror:
            return []

        return sorted({info[4][0] for info in infos if info and info[4]})

    def query_agent_node_info(self, target: str) -> AgentNodeInfo:
        try:
            cmd = [self.config.ssh_bin, *self._ssh_common_opts(), target, "node-info"]
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.config.ssh_query_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return AgentNodeInfo(target=target, reachable=False, error="SSH node-info timed out")
        except (OSError, RestoreEngineError) as exc:
            return AgentNodeInfo(target=target, reachable=False, error=str(exc))

        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
            return AgentNodeInfo(target=target, reachable=False, error=err)

        return self._parse_node_info(target, proc.stdout)

    @staticmethod
    def _parse_node_info(target: str, output: str) -> AgentNodeInfo:
        node_name: Optional[str] = None
        volumes_dir = "/volumes"
        allow_hot_restore = False
        volumes_writable = False
        volumes: List[LiveVolumeInfo] = []
        excludes: List[str] = []

        for raw_line in output.splitlines():
            line = raw_line.rstrip("\r")
            if line.startswith("NODE_NAME="):
                node_name = line[len("NODE_NAME="):]
            elif line.startswith("VOLUMES_DIR="):
                volumes_dir = line[len("VOLUMES_DIR="):]
            elif line.startswith("ALLOW_HOT_RESTORE="):
                allow_hot_restore = line[len("ALLOW_HOT_RESTORE="):].strip().lower() == "true"
            elif line.startswith("VOLUMES_WRITABLE="):
                volumes_writable = line[len("VOLUMES_WRITABLE="):].strip().lower() == "true"
            elif line.startswith("EXCLUDE="):
                excl = line[len("EXCLUDE="):].strip()
                if excl and ".." not in excl and re.match(r"^/[A-Za-z0-9._/-]+/[a-f0-9]{64}$", excl):
                    excludes.append(excl)
            elif line.startswith("VOLUME="):
                payload = line[len("VOLUME="):].strip()
                parts = payload.split()
                if parts:
                    vol_name = parts[0]
                    size_bytes = 0
                    if len(parts) >= 2 and parts[1].isdigit():
                        size_bytes = int(parts[1])
                    if is_valid_volume_name(vol_name):
                        volumes.append(LiveVolumeInfo(name=vol_name, size_bytes=size_bytes))

        if not node_name or not is_valid_node_name(node_name):
            return AgentNodeInfo(
                target=target,
                reachable=False,
                error=f"Agent returned invalid NODE_NAME '{node_name or ''}'",
            )
        try:
            volumes_dir = validate_volumes_dir(volumes_dir)
        except ValidationError as exc:
            return AgentNodeInfo(target=target, reachable=False, error=str(exc))

        volumes.sort(key=lambda v: v.name)
        return AgentNodeInfo(
            target=target,
            reachable=True,
            node_name=node_name,
            volumes_dir=volumes_dir,
            allow_hot_restore=allow_hot_restore,
            volumes_writable=volumes_writable,
            volumes=volumes,
            excludes=sorted(set(excludes)),
        )

    def discover_agents(self) -> Tuple[Dict[str, AgentNodeInfo], List[Dict[str, str]]]:
        """Discover all live agents. Returns (agents_by_node_name, unreachable_targets)."""
        targets = self.discover_targets()
        agents_by_node: Dict[str, AgentNodeInfo] = {}
        unreachable: List[Dict[str, str]] = []

        if not targets:
            return agents_by_node, unreachable

        results: List[AgentNodeInfo] = []
        max_workers = min(8, len(targets))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            future_map = {pool.submit(self.query_agent_node_info, t): t for t in targets}
            for fut in as_completed(future_map):
                results.append(fut.result())

        # Deterministic ordering by target
        results.sort(key=lambda r: r.target)
        for info in results:
            if not info.reachable or not info.node_name:
                unreachable.append({"target": info.target, "error": info.error or "unreachable"})
                continue
            if info.node_name in agents_by_node:
                unreachable.append({
                    "target": info.target,
                    "error": f"Duplicate NODE_NAME '{info.node_name}' (already reported by {agents_by_node[info.node_name].target})",
                })
                continue
            agents_by_node[info.node_name] = info

        return agents_by_node, unreachable

    def list_backup_repositories(self) -> Dict[str, Dict[str, object]]:
        """Scan BACKUPS_DIR for valid rdiff-backup node repositories."""
        repos: Dict[str, Dict[str, object]] = {}
        if not os.path.isdir(self.config.backups_dir):
            return repos

        for entry in sorted(os.listdir(self.config.backups_dir)):
            if not is_valid_node_name(entry):
                continue
            repo_path = os.path.join(self.config.backups_dir, entry)
            if not os.path.isdir(os.path.join(repo_path, "rdiff-backup-data")):
                continue

            backup_volumes: List[str] = []
            try:
                for child in sorted(os.listdir(repo_path)):
                    child_path = os.path.join(repo_path, child)
                    if os.path.isdir(child_path) and not os.path.islink(child_path) and is_valid_volume_name(child):
                        backup_volumes.append(child)
            except OSError:
                pass

            repos[entry] = {
                "node_name": entry,
                "repo_path": repo_path,
                "backup_volumes": backup_volumes,
            }

        return repos

    def get_inventory(self) -> Dict[str, object]:
        """Combine live Swarm agents with historical backup repositories."""
        agents_by_node, unreachable = self.discover_agents()
        repos = self.list_backup_repositories()
        all_nodes = sorted(set(agents_by_node.keys()) | set(repos.keys()))

        nodes_payload: List[Dict[str, object]] = []
        for node_name in all_nodes:
            agent = agents_by_node.get(node_name)
            repo = repos.get(node_name)

            live_vols = {v.name: v.size_bytes for v in (agent.volumes if agent else [])}
            backup_vols = set(repo["backup_volumes"]) if repo else set()
            merged_vol_names = sorted(set(live_vols.keys()) | backup_vols)

            merged_volumes = [
                {
                    "name": vname,
                    "in_live": vname in live_vols,
                    "in_backup": vname in backup_vols,
                    "live_size_bytes": live_vols.get(vname),
                }
                for vname in merged_vol_names
            ]

            nodes_payload.append({
                "node_name": node_name,
                "online": bool(agent and agent.reachable),
                "target": agent.target if agent else None,
                "volumes_dir": agent.volumes_dir if agent else None,
                "allow_hot_restore": agent.allow_hot_restore if agent else False,
                "volumes_writable": agent.volumes_writable if agent else False,
                "can_hot_restore": agent.can_hot_restore if agent else False,
                "has_backup": repo is not None,
                "anonymous_excluded_count": len(agent.excludes) if agent else 0,
                "live_volumes": [asdict(v) for v in (agent.volumes if agent else [])],
                "backup_volumes": sorted(backup_vols),
                "volumes": merged_volumes,
            })

        return {
            "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "nodes": nodes_payload,
            "unreachable_targets": unreachable,
        }

    # -- Repository Inspection & Browsing -----------------------------------

    def _get_repo_path(self, node_name: str) -> str:
        validate_node_name(node_name)
        repo_path = os.path.join(self.config.backups_dir, node_name)
        if not os.path.isdir(os.path.join(repo_path, "rdiff-backup-data")):
            raise NotFoundError(f"Backup repository for node '{node_name}' not found in '{self.config.backups_dir}'.")
        return repo_path

    def _run_rdiff(self, args: Sequence[str], timeout: Optional[int] = None) -> subprocess.CompletedProcess:
        cmd = [self.config.rdiff_backup_bin, *args]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except OSError as exc:
            raise CommandError(f"Failed to execute '{self.config.rdiff_backup_bin}': {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise CommandError(f"rdiff-backup command timed out: {' '.join(cmd)}") from exc
        return proc

    def list_restore_points(self, node_name: str, volume_name: Optional[str] = None) -> List[Dict[str, object]]:
        """List available restore points (newest first) for a node or specific volume."""
        repo_path = self._get_repo_path(node_name)
        target_path = repo_path
        if volume_name is not None:
            validate_volume_name(volume_name)
            target_path = os.path.join(repo_path, volume_name)

        proc = self._run_rdiff(["--list-increments", "--parsable-output", target_path])
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
            raise CommandError(f"Failed to list restore points for '{target_path}': {err}")

        raw_entries: List[Tuple[int, str]] = []
        for raw_line in proc.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = line.split(None, 1)
            if not parts or not parts[0].isdigit():
                continue
            ts = int(parts[0])
            entry_type = parts[1].strip() if len(parts) > 1 else "directory"
            raw_entries.append((ts, entry_type))

        if not raw_entries:
            return []

        latest_ts = raw_entries[-1][0]
        points: List[Dict[str, object]] = []
        for ts, entry_type in raw_entries:
            if entry_type.lower() == "missing":
                continue
            iso_time = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            points.append({
                "timestamp": ts,
                "iso_time": iso_time,
                "entry_type": entry_type,
                "is_current": ts == latest_ts,
            })

        points.sort(key=lambda p: int(p["timestamp"]), reverse=True)
        return points

    def list_file_revisions(self, node_name: str, rel_path: str) -> List[Dict[str, object]]:
        """List historical revisions (newest first) for a specific file or directory path."""
        repo_path = self._get_repo_path(node_name)
        clean_rel = validate_rel_path(rel_path)
        target_path = os.path.join(repo_path, clean_rel) if clean_rel else repo_path

        proc = self._run_rdiff(["--list-increments", "--parsable-output", target_path])
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
            raise CommandError(f"Failed to list revisions for '{clean_rel or '/'}' on '{node_name}': {err}")

        raw_entries: List[Tuple[int, str]] = []
        for raw_line in proc.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = line.split(None, 1)
            if not parts or not parts[0].isdigit():
                continue
            ts = int(parts[0])
            entry_type = parts[1].strip() if len(parts) > 1 else "regular"
            raw_entries.append((ts, entry_type))

        if not raw_entries:
            return []

        latest_ts = raw_entries[-1][0]
        revisions: List[Dict[str, object]] = []
        for ts, entry_type in raw_entries:
            if entry_type.lower() == "missing":
                continue
            iso_time = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            revisions.append({
                "timestamp": ts,
                "iso_time": iso_time,
                "entry_type": entry_type,
                "is_current": ts == latest_ts,
            })

        revisions.sort(key=lambda p: int(p["timestamp"]), reverse=True)
        return revisions

    @staticmethod
    def _dir_size_bytes(path: str) -> int:
        total = 0
        try:
            for dirpath, _dirnames, filenames in os.walk(path, followlinks=False):
                for fname in filenames:
                    full = os.path.join(dirpath, fname)
                    try:
                        st = os.lstat(full)
                        total += st.st_size
                    except OSError:
                        pass
        except OSError:
            pass
        return total

    def get_repo_latest_timestamp(self, node_name: str) -> Optional[int]:
        """Return latest backup unix timestamp for a node repository, or None."""
        try:
            points = self.list_restore_points(node_name)
        except RestoreEngineError:
            return None
        if not points:
            return None
        return int(points[0]["timestamp"])

    def get_backup_stats(self) -> Dict[str, object]:
        """Compute per-node backup size, total backup size, and filesystem disk usage."""
        repos = self.list_backup_repositories()
        per_node: Dict[str, Dict[str, object]] = {}
        total_backup_bytes = 0
        latest_overall_ts: Optional[int] = None

        for node_name, info in repos.items():
            repo_path = str(info["repo_path"])
            size_bytes = self._dir_size_bytes(repo_path)
            total_backup_bytes += size_bytes
            latest_ts = self.get_repo_latest_timestamp(node_name)
            if latest_ts is not None and (latest_overall_ts is None or latest_ts > latest_overall_ts):
                latest_overall_ts = latest_ts
            latest_iso = (
                datetime.datetime.fromtimestamp(latest_ts, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                if latest_ts is not None
                else None
            )
            per_node[node_name] = {
                "size_bytes": size_bytes,
                "last_backup_timestamp": latest_ts,
                "last_backup_iso": latest_iso,
            }

        fs_total = fs_used = fs_free = 0
        try:
            if os.path.isdir(self.config.backups_dir):
                usage = shutil.disk_usage(self.config.backups_dir)
                fs_total = usage.total
                fs_used = usage.used
                fs_free = usage.free
        except OSError:
            pass

        latest_overall_iso = (
            datetime.datetime.fromtimestamp(latest_overall_ts, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if latest_overall_ts is not None
            else None
        )
        return {
            "total_backup_bytes": total_backup_bytes,
            "fs_total_bytes": fs_total,
            "fs_used_bytes": fs_used,
            "fs_free_bytes": fs_free,
            "last_backup_timestamp": latest_overall_ts,
            "last_backup_iso": latest_overall_iso,
            "per_node": per_node,
        }

    def purge_older_than(self, node_name: str, older_than: str) -> Dict[str, object]:
        """Remove rdiff-backup increments older than `older_than` for a node."""
        start = time.monotonic()
        validate_node_name(node_name)
        spec = validate_restore_point(older_than)
        if spec == "now":
            raise ValidationError("Retention spec cannot be 'now'.")
        repo_path = self._get_repo_path(node_name)

        with self.acquire_node_locks(node_name):
            proc = self._run_rdiff(["--remove-older-than", spec, "--force", repo_path])
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
                raise CommandError(f"Failed to purge increments older than '{spec}' for '{node_name}': {err}")

        return {
            "ok": True,
            "node_name": node_name,
            "older_than": spec,
            "output": (proc.stdout or proc.stderr or "").strip(),
            "duration_seconds": round(time.monotonic() - start, 3),
        }

    def list_volumes_at_time(self, node_name: str, restore_as_of: str = "now") -> List[str]:
        """List named volumes that existed in a node's backup at restore_as_of."""
        repo_path = self._get_repo_path(node_name)
        at_time = validate_restore_point(restore_as_of)

        proc = self._run_rdiff(["--list-at-time", at_time, repo_path])
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
            raise CommandError(f"Failed to list volumes for node '{node_name}' at '{at_time}': {err}")

        volumes = set()
        for raw_line in proc.stdout.splitlines():
            line = raw_line.strip()
            if not line or line == ".":
                continue
            if line.startswith("./"):
                line = line[2:]
            top = line.split("/", 1)[0]
            if is_valid_volume_name(top):
                volumes.add(top)

        return sorted(volumes)

    def browse_files(
        self,
        node_name: str,
        restore_as_of: str = "now",
        rel_path: str = "",
    ) -> List[Dict[str, object]]:
        """Browse immediate children at rel_path within a node's backup at restore_as_of."""
        repo_path = self._get_repo_path(node_name)
        at_time = validate_restore_point(restore_as_of)
        clean_rel = validate_rel_path(rel_path)

        target_path = os.path.join(repo_path, clean_rel) if clean_rel else repo_path
        proc = self._run_rdiff(["--list-at-time", at_time, target_path])
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
            raise CommandError(f"Failed to browse '{clean_rel or '/'}' on '{node_name}' at '{at_time}': {err}")

        children: Dict[str, bool] = {}
        for raw_line in proc.stdout.splitlines():
            line = raw_line.strip()
            if not line or line == ".":
                continue
            if line.startswith("./"):
                line = line[2:]
            if not line:
                continue

            parts = line.split("/")
            name = parts[0]
            if not name or name in (".", ".."):
                continue

            if not clean_rel and not is_valid_volume_name(name):
                continue

            has_subpath = len(parts) > 1
            is_dir = has_subpath or (not clean_rel)
            if not is_dir and at_time == "now":
                disk_candidate = os.path.join(target_path, name)
                if os.path.isdir(disk_candidate):
                    is_dir = True

            if name in children:
                children[name] = children[name] or is_dir
            else:
                children[name] = is_dir

        entries = [
            {
                "name": name,
                "path": f"{clean_rel}/{name}" if clean_rel else name,
                "is_dir": is_dir,
            }
            for name, is_dir in children.items()
        ]
        entries.sort(key=lambda item: (not bool(item["is_dir"]), str(item["name"])))
        return entries

    # -- Downloadable Archives ----------------------------------------------

    def create_download_archive(
        self,
        node_name: str,
        restore_as_of: str = "now",
        rel_path: str = "",
        archive_format: str = "tar.gz",
        dest_path: Optional[str] = None,
    ) -> str:
        """Restore a node/volume/subpath into a temporary staging dir and package as tar.gz or zip."""
        repo_path = self._get_repo_path(node_name)
        at_time = validate_restore_point(restore_as_of)
        clean_rel = validate_rel_path(rel_path)

        fmt = archive_format.strip().lower()
        if fmt not in ("tar.gz", "zip"):
            raise ValidationError(f"Unsupported archive format '{archive_format}': expected 'tar.gz' or 'zip'.")

        src_path = os.path.join(repo_path, clean_rel) if clean_rel else repo_path
        staging_root = tempfile.mkdtemp(prefix="disasterman-archive-")
        staged_target = os.path.join(staging_root, "content")

        try:
            proc = self._run_rdiff(["--force", "--restore-as-of", at_time, src_path, staged_target])
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
                raise CommandError(f"Failed to stage restore for archive: {err}")

            if not os.path.exists(staged_target):
                raise NotFoundError(f"Nothing restored for '{node_name}/{clean_rel}' at '{at_time}'.")

            # Strip Docker internal files & anonymous volumes when archiving a full node
            if not clean_rel and os.path.isdir(staged_target):
                for entry in list(os.listdir(staged_target)):
                    if not is_valid_volume_name(entry):
                        full = os.path.join(staged_target, entry)
                        if os.path.isdir(full) and not os.path.islink(full):
                            shutil.rmtree(full)
                        else:
                            os.unlink(full)

            if dest_path is None:
                suffix = ".tar.gz" if fmt == "tar.gz" else ".zip"
                fd, dest_path = tempfile.mkstemp(prefix=f"disasterman-{node_name}-", suffix=suffix)
                os.close(fd)
            else:
                os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)

            root_arcname = os.path.basename(clean_rel) if clean_rel else node_name
            if fmt == "tar.gz":
                with tarfile.open(dest_path, "w:gz") as tf:
                    tf.add(staged_target, arcname=root_arcname)
            else:
                with zipfile.ZipFile(dest_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    if os.path.isfile(staged_target):
                        zf.write(staged_target, arcname=root_arcname)
                    else:
                        for dirpath, _dirnames, filenames in os.walk(staged_target):
                            rel_dir = os.path.relpath(dirpath, staged_target)
                            for fname in filenames:
                                full_file = os.path.join(dirpath, fname)
                                if os.path.islink(full_file):
                                    continue
                                arc = (
                                    os.path.join(root_arcname, fname)
                                    if rel_dir == "."
                                    else os.path.join(root_arcname, rel_dir, fname)
                                )
                                zf.write(full_file, arcname=arc)

            return dest_path
        finally:
            shutil.rmtree(staging_root, ignore_errors=True)

    # -- Safety Pre-Backup & Hot Restore ------------------------------------

    def _resolve_writable_agent(self, target_node: str) -> AgentNodeInfo:
        validate_node_name(target_node)
        agents_by_node, _unreachable = self.discover_agents()
        agent = agents_by_node.get(target_node)
        if agent is None or not agent.reachable:
            raise AgentOfflineError(
                f"Target node '{target_node}' is not online or reachable via Swarm discovery."
            )
        if not agent.allow_hot_restore:
            raise RestoreNotAllowedError(
                f"Hot restore is disabled on node '{target_node}' (ALLOW_HOT_RESTORE=false)."
            )
        if not agent.volumes_writable:
            raise RestoreNotAllowedError(
                f"Volumes directory '{agent.volumes_dir}' on node '{target_node}' is mounted read-only."
            )
        return agent

    def _run_safety_backup_locked(self, agent: AgentNodeInfo) -> None:
        """Pull a fresh safety backup of agent while caller already holds its node lock."""
        assert agent.node_name is not None
        os.makedirs(self.config.backups_dir, exist_ok=True)
        dest_dir = os.path.join(self.config.backups_dir, agent.node_name)
        remote_schema = self._build_remote_schema("rdiff-backup --server")

        fd, exclude_path = tempfile.mkstemp(prefix="disasterman-safety-exclude.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                for excl in agent.excludes:
                    fh.write(f"{excl}\n")

            args = [
                "--remote-schema", remote_schema,
                "--exclude-filelist", exclude_path,
                "--exclude-regexp", f"^{agent.volumes_dir}/[a-f0-9]{{64}}$",
                f"{agent.target}::{agent.volumes_dir}",
                dest_dir,
            ]
            proc = self._run_rdiff(args)
            if proc.returncode == EXIT_LOCKED:
                raise NodeLockedError(
                    f"Safety backup aborted: agent lock is held on node '{agent.node_name}'."
                )
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
                raise CommandError(
                    f"Pre-restore safety backup failed for node '{agent.node_name}': {err}"
                )
        finally:
            try:
                os.unlink(exclude_path)
            except OSError:
                pass

    def _restore_single_volume_locked(
        self,
        source_repo_path: str,
        volume_name: str,
        at_time: str,
        agent: AgentNodeInfo,
        target_volume_name: str,
    ) -> None:
        src_vol_path = os.path.join(source_repo_path, volume_name)
        dst_remote = f"{agent.target}::{agent.volumes_dir}/{target_volume_name}"
        remote_schema = self._build_remote_schema("rdiff-backup --server --restore")

        args = [
            "--remote-schema", remote_schema,
            "--force",
            "--restore-as-of", at_time,
            src_vol_path,
            dst_remote,
        ]
        proc = self._run_rdiff(args)
        if proc.returncode == EXIT_LOCKED:
            raise NodeLockedError(
                f"Restore blocked: agent lock is currently held on node '{agent.node_name}'."
            )
        if proc.returncode == EXIT_REFUSED:
            err = (proc.stderr or proc.stdout or "refused by agent").strip()
            raise RestoreNotAllowedError(
                f"Agent on node '{agent.node_name}' refused hot restore: {err}"
            )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
            raise CommandError(
                f"Failed to restore volume '{volume_name}' to '{agent.node_name}:{target_volume_name}': {err}"
            )

    def _resolve_restore_point_before_safety_backup(
        self,
        source_node: str,
        at_time: str,
        volume_name: Optional[str] = None,
    ) -> str:
        """Pin relative restore points ('now' or '<N>B') to concrete unix timestamps before a same-node pre-backup."""
        if at_time == "now":
            points = self.list_restore_points(source_node, volume_name)
            if not points:
                raise NotFoundError(
                    f"No restore points found for node '{source_node}'"
                    + (f" volume '{volume_name}'" if volume_name else "")
                    + "."
                )
            return str(points[0]["timestamp"])

        m_backups = re.match(r"^(\d+)B$", at_time)
        if m_backups:
            index = int(m_backups.group(1))
            points = self.list_restore_points(source_node, volume_name)
            if index >= len(points):
                raise NotFoundError(
                    f"Restore point '{at_time}' is out of range for node '{source_node}' "
                    f"(only {len(points)} restore point(s) available)."
                )
            return str(points[index]["timestamp"])

        return at_time

    def restore_volume(
        self,
        source_node: str,
        volume_name: str,
        restore_as_of: str = "now",
        target_node: Optional[str] = None,
        target_volume_name: Optional[str] = None,
        pre_backup: bool = False,
        progress_callback: Optional[Callable[[int, str], None]] = None,
    ) -> Dict[str, object]:
        """Hot-restore a single named volume onto its original or another active Swarm node."""
        start = time.monotonic()
        def _report(pct: int, msg: str) -> None:
            if progress_callback is not None:
                try:
                    progress_callback(pct, msg)
                except Exception:
                    pass

        validate_node_name(source_node)
        validate_volume_name(volume_name)
        at_time = validate_restore_point(restore_as_of)

        resolved_target_node = validate_node_name(target_node or source_node)
        resolved_target_volume = validate_volume_name(target_volume_name or volume_name)

        _report(10, f"Verificando repositorio '{source_node}' y nodo destino '{resolved_target_node}'")
        source_repo_path = self._get_repo_path(source_node)
        agent = self._resolve_writable_agent(resolved_target_node)

        _report(20, f"Adquiriendo bloqueo exclusivo para '{resolved_target_node}'")
        with self.acquire_node_locks(source_node, resolved_target_node):
            available_volumes = self.list_volumes_at_time(source_node, at_time)
            if volume_name not in available_volumes:
                raise NotFoundError(
                    f"Volume '{volume_name}' was not found in node '{source_node}' at '{at_time}'."
                )

            effective_at_time = at_time
            if pre_backup:
                if source_node == resolved_target_node:
                    effective_at_time = self._resolve_restore_point_before_safety_backup(
                        source_node, at_time, volume_name
                    )
                _report(35, f"Ejecutando copia de seguridad previa en '{resolved_target_node}'")
                self._run_safety_backup_locked(agent)

            _report(65, f"Restaurando volumen '{volume_name}' -> '{resolved_target_node}:{resolved_target_volume}'")
            self._restore_single_volume_locked(
                source_repo_path=source_repo_path,
                volume_name=volume_name,
                at_time=effective_at_time,
                agent=agent,
                target_volume_name=resolved_target_volume,
            )

        _report(100, f"Volumen '{volume_name}' restaurado correctamente")
        return {
            "ok": True,
            "mode": "volume",
            "source_node": source_node,
            "target_node": resolved_target_node,
            "volume_name": volume_name,
            "target_volume_name": resolved_target_volume,
            "restore_as_of": at_time,
            "resolved_restore_as_of": effective_at_time,
            "pre_backup_performed": bool(pre_backup),
            "duration_seconds": round(time.monotonic() - start, 3),
        }

    def restore_node(
        self,
        source_node: str,
        restore_as_of: str = "now",
        target_node: Optional[str] = None,
        pre_backup: bool = False,
        progress_callback: Optional[Callable[[int, str], None]] = None,
    ) -> Dict[str, object]:
        """Hot-restore all named volumes of a node without touching Docker internals or anonymous volumes."""
        start = time.monotonic()
        def _report(pct: int, msg: str) -> None:
            if progress_callback is not None:
                try:
                    progress_callback(pct, msg)
                except Exception:
                    pass

        validate_node_name(source_node)
        at_time = validate_restore_point(restore_as_of)
        resolved_target_node = validate_node_name(target_node or source_node)

        _report(10, f"Verificando repositorio '{source_node}' y nodo destino '{resolved_target_node}'")
        source_repo_path = self._get_repo_path(source_node)
        agent = self._resolve_writable_agent(resolved_target_node)

        restored_volumes: List[str] = []
        failed_volumes: List[Dict[str, str]] = []

        _report(15, f"Adquiriendo bloqueo exclusivo para '{resolved_target_node}'")
        with self.acquire_node_locks(source_node, resolved_target_node):
            volumes = self.list_volumes_at_time(source_node, at_time)
            if not volumes:
                raise NotFoundError(
                    f"No named volumes found in backup of node '{source_node}' at '{at_time}'."
                )

            effective_at_time = at_time
            if pre_backup:
                if source_node == resolved_target_node:
                    effective_at_time = self._resolve_restore_point_before_safety_backup(source_node, at_time)
                _report(25, f"Ejecutando copia de seguridad previa en '{resolved_target_node}'")
                self._run_safety_backup_locked(agent)

            total_vols = len(volumes)
            for idx, vol_name in enumerate(volumes, start=1):
                pct = 35 + int(((idx - 1) / max(1, total_vols)) * 60)
                _report(pct, f"Restaurando volumen {idx}/{total_vols}: '{vol_name}'")
                try:
                    self._restore_single_volume_locked(
                        source_repo_path=source_repo_path,
                        volume_name=vol_name,
                        at_time=effective_at_time,
                        agent=agent,
                        target_volume_name=vol_name,
                    )
                    restored_volumes.append(vol_name)
                except RestoreEngineError as exc:
                    failed_volumes.append({"volume": vol_name, "error": str(exc)})

        _report(100, f"Restauración finalizada ({len(restored_volumes)}/{len(volumes)} volúmenes)")
        return {
            "ok": len(failed_volumes) == 0,
            "mode": "node",
            "source_node": source_node,
            "target_node": resolved_target_node,
            "restore_as_of": at_time,
            "resolved_restore_as_of": effective_at_time,
            "pre_backup_performed": bool(pre_backup),
            "restored_volumes": restored_volumes,
            "failed_volumes": failed_volumes,
            "duration_seconds": round(time.monotonic() - start, 3),
        }


# ---------------------------------------------------------------------------
# CLI Interface
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="restore_engine.py",
        description="DisasterMan inventory, archive, and hot-restore CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("inventory", help="Show combined live Swarm nodes and historical backup repos.")

    p_rp = sub.add_parser("restore-points", help="List restore points for a node or volume.")
    p_rp.add_argument("--node", required=True)
    p_rp.add_argument("--volume", default=None)

    p_lv = sub.add_parser("list-volumes", help="List named volumes in a backup at a restore point.")
    p_lv.add_argument("--node", required=True)
    p_lv.add_argument("--at", dest="restore_as_of", default="now")

    p_br = sub.add_parser("browse", help="Browse files/directories in a backup at a restore point.")
    p_br.add_argument("--node", required=True)
    p_br.add_argument("--at", dest="restore_as_of", default="now")
    p_br.add_argument("--path", dest="rel_path", default="")

    p_ar = sub.add_parser("archive", help="Create a downloadable tar.gz or zip archive.")
    p_ar.add_argument("--node", required=True)
    p_ar.add_argument("--at", dest="restore_as_of", default="now")
    p_ar.add_argument("--path", dest="rel_path", default="")
    p_ar.add_argument("--format", dest="archive_format", choices=["tar.gz", "zip"], default="tar.gz")
    p_ar.add_argument("--output", dest="dest_path", required=True)

    p_rv = sub.add_parser("restore-volume", help="Hot-restore a single named volume.")
    p_rv.add_argument("--source-node", required=True)
    p_rv.add_argument("--volume", required=True)
    p_rv.add_argument("--at", dest="restore_as_of", default="now")
    p_rv.add_argument("--target-node", default=None)
    p_rv.add_argument("--target-volume", default=None)
    p_rv.add_argument("--pre-backup", action="store_true")

    p_rn = sub.add_parser("restore-node", help="Hot-restore all named volumes of a node.")
    p_rn.add_argument("--source-node", required=True)
    p_rn.add_argument("--at", dest="restore_as_of", default="now")
    p_rn.add_argument("--target-node", default=None)
    p_rn.add_argument("--pre-backup", action="store_true")

    return parser


def _maybe_drop_to_server_user(config: EngineConfig) -> None:
    """When invoked as root via `docker exec` on an unprivileged server, drop to the backups owner."""
    if os.geteuid() != 0 or os.environ.get("RESTORE_KEEP_ROOT", "false").lower() == "true":
        return
    try:
        backups_stat = os.stat(config.backups_dir)
        key_stat = os.stat(config.server_ssh_identity_file)
    except OSError:
        return
    if backups_stat.st_uid != 0 and backups_stat.st_uid == key_stat.st_uid:
        try:
            os.setgroups([])
        except OSError:
            pass
        os.setgid(backups_stat.st_gid)
        os.setuid(backups_stat.st_uid)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    config = EngineConfig.from_env()
    _maybe_drop_to_server_user(config)
    engine = DisasterManEngine(config)

    try:
        if args.command == "inventory":
            result = engine.get_inventory()
        elif args.command == "restore-points":
            result = engine.list_restore_points(args.node, args.volume)
        elif args.command == "list-volumes":
            result = engine.list_volumes_at_time(args.node, args.restore_as_of)
        elif args.command == "browse":
            result = engine.browse_files(args.node, args.restore_as_of, args.rel_path)
        elif args.command == "archive":
            archive_path = engine.create_download_archive(
                node_name=args.node,
                restore_as_of=args.restore_as_of,
                rel_path=args.rel_path,
                archive_format=args.archive_format,
                dest_path=args.dest_path,
            )
            result = {"ok": True, "archive_path": archive_path, "size_bytes": os.path.getsize(archive_path)}
        elif args.command == "restore-volume":
            result = engine.restore_volume(
                source_node=args.source_node,
                volume_name=args.volume,
                restore_as_of=args.restore_as_of,
                target_node=args.target_node,
                target_volume_name=args.target_volume,
                pre_backup=args.pre_backup,
            )
        elif args.command == "restore-node":
            result = engine.restore_node(
                source_node=args.source_node,
                restore_as_of=args.restore_as_of,
                target_node=args.target_node,
                pre_backup=args.pre_backup,
            )
            if not result.get("ok"):
                print(json.dumps(result, indent=2))
                return 1
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2

        print(json.dumps(result, indent=2))
        return 0
    except RestoreEngineError as exc:
        print(json.dumps({"ok": False, "error": str(exc), "error_type": type(exc).__name__}), file=sys.stderr)
        return exc.exit_code


if __name__ == "__main__":
    sys.exit(main())
