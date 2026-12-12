#!/usr/bin/env python3
"""Async job runner and SMTP notification helpers for DisasterMan web panel."""

from __future__ import annotations

from email.message import EmailMessage
import os
import smtplib
import ssl
import subprocess
import threading
from typing import Any, Dict, List, Optional

from db import Database, utc_now_iso
import restore_engine as re_mod


DEFAULT_RETENTION: Dict[str, Any] = {
    "enabled": False,
    "keep_spec": "30D",
    "auto_prune": False,
    "last_run_at": None,
    "last_status": None,
}


def load_smtp_settings(db: Database, env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    src = env if env is not None else os.environ
    stored = db.get_setting("smtp") or {}
    env_password = src.get("DISASTERMAN_SMTP_PASSWORD") or src.get("RDIFFWEB_EMAIL_PASSWORD") or src.get("SMTP_PASSWORD") or ""
    password = stored.get("password") if "password" in stored and stored.get("password") else env_password
    return {
        "host": stored.get("host", src.get("SMTP_HOST", src.get("SMTP_SERVER", ""))),
        "encryption": stored.get("encryption", src.get("SMTP_ENCRYPTION", "none")),
        "sender": stored.get("sender", src.get("SMTP_FROM", "")),
        "username": stored.get("username", src.get("SMTP_USERNAME", "")),
        "password": password,
        "recipients": stored.get("recipients", ""),
        "notify_on_backup_failure": bool(stored.get("notify_on_backup_failure", True)),
        "notify_on_restore": bool(stored.get("notify_on_restore", True)),
        "notify_daily_summary": bool(stored.get("notify_daily_summary", False)),
        "notification_time": stored.get("notification_time", src.get("EMAIL_NOTIFICATION_TIME", "23:00")),
    }


def public_smtp_settings(full: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(full)
    out["password_set"] = bool(out.pop("password", ""))
    return out


def parse_smtp_host(host_str: str, encryption: str) -> tuple[str, int]:
    cleaned = (host_str or "").strip()
    if not cleaned:
        raise ValueError("SMTP host is not configured.")
    if ":" in cleaned:
        host, port_str = cleaned.rsplit(":", 1)
        try:
            port = int(port_str)
        except ValueError as exc:
            raise ValueError(f"Invalid SMTP port in '{host_str}'.") from exc
    else:
        host = cleaned
        enc = (encryption or "none").lower()
        if enc == "ssl":
            port = 465
        elif enc == "starttls":
            port = 587
        else:
            port = 25
    if not host or not (1 <= port <= 65535):
        raise ValueError(f"Invalid SMTP host/port '{host_str}'.")
    return host, port


def send_smtp_email(
    smtp_cfg: Dict[str, Any],
    *,
    subject: str,
    body: str,
    to_addresses: Optional[List[str]] = None,
) -> None:
    host, port = parse_smtp_host(str(smtp_cfg.get("host", "")), str(smtp_cfg.get("encryption", "none")))
    sender = str(smtp_cfg.get("sender") or smtp_cfg.get("username") or "").strip()
    if not sender:
        raise ValueError("SMTP sender address (SMTP_FROM) is required.")

    if to_addresses is None:
        raw_rcpt = str(smtp_cfg.get("recipients") or "")
        to_addresses = [addr.strip() for addr in raw_rcpt.replace(";", ",").split(",") if addr.strip()]
    if not to_addresses:
        raise ValueError("At least one recipient email address is required.")

    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = ", ".join(to_addresses)
    msg["Subject"] = subject
    msg.set_content(body)

    enc = str(smtp_cfg.get("encryption", "none")).strip().lower()
    username = str(smtp_cfg.get("username", "")).strip()
    password = str(smtp_cfg.get("password", ""))

    if enc == "ssl":
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(host, port, timeout=15, context=context) as client:
            if username:
                client.login(username, password)
            client.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=15) as client:
            client.ehlo()
            if enc == "starttls":
                context = ssl.create_default_context()
                client.starttls(context=context)
                client.ehlo()
            if username:
                client.login(username, password)
            client.send_message(msg)


def load_retention_settings(db: Database) -> Dict[str, Any]:
    stored = db.get_setting("retention") or {}
    merged = dict(DEFAULT_RETENTION)
    merged.update(stored)
    return merged


class JobRunner:
    """Runs backup, hot-restore, and retention purge jobs asynchronously in background threads."""

    def __init__(
        self,
        db: Database,
        engine: re_mod.DisasterManEngine,
        *,
        pull_script: str = "/usr/local/bin/pull_backups.sh",
        header_name: str = "DisasterMan",
    ) -> None:
        self.db = db
        self.engine = engine
        self.pull_script = pull_script
        self.header_name = header_name
        self._threads: List[threading.Thread] = []
        self._lock = threading.Lock()

    def _spawn(self, target, *args) -> None:
        th = threading.Thread(target=target, args=args, daemon=True)
        with self._lock:
            self._threads = [t for t in self._threads if t.is_alive()]
            self._threads.append(th)
        th.start()

    def _maybe_notify(self, event_type: str, subject: str, body: str) -> None:
        try:
            cfg = load_smtp_settings(self.db)
            if not cfg.get("host") or not cfg.get("recipients"):
                return
            if event_type == "backup_failure" and not cfg.get("notify_on_backup_failure"):
                return
            if event_type == "restore" and not cfg.get("notify_on_restore"):
                return
            send_smtp_email(cfg, subject=f"[{self.header_name}] {subject}", body=body)
        except Exception:
            # Never fail a job because of an email delivery issue
            pass

    # -- Manual Backup ------------------------------------------------------

    def start_backup_job(self, *, username: str, ip_address: str = "", node_name: Optional[str] = None) -> Dict[str, Any]:
        if node_name:
            re_mod.validate_node_name(node_name)
        job = self.db.create_job(
            "backup",
            created_by=username,
            source_node=node_name,
            params={"node_name": node_name},
        )
        self.db.add_audit(
            username,
            "backup.start",
            target=node_name or "all-nodes",
            details={"job_id": job["id"]},
            ip_address=ip_address,
        )
        self._spawn(self._run_backup_job, job["id"], username, node_name)
        return job

    def _run_backup_job(self, job_id: str, username: str, node_name: Optional[str]) -> None:
        self.db.update_job(
            job_id,
            status="running",
            progress=10,
            stage="Iniciando copia de seguridad bajo demanda",
            started_at=utc_now_iso(),
            append_log=f"Backup job started by '{username}' (target={node_name or 'all-nodes'}).",
        )
        try:
            if node_name:
                self.db.update_job(job_id, progress=25, stage=f"Descubriendo agente para '{node_name}'")
                agents, _unreachable = self.engine.discover_agents()
                agent = agents.get(node_name)
                if agent is None or not agent.reachable:
                    raise re_mod.AgentOfflineError(f"El nodo '{node_name}' no está en línea o accesible.")
                self.db.update_job(
                    job_id,
                    progress=45,
                    stage=f"Ejecutando pull incremental desde '{node_name}'",
                    append_log=f"Agent found at {agent.target}; acquiring node lock...",
                )
                with self.engine.acquire_node_locks(node_name):
                    self.engine._run_safety_backup_locked(agent)
                result = {"ok": True, "node_name": node_name, "target": agent.target}
            else:
                if not os.path.isfile(self.pull_script):
                    raise RuntimeError(f"Pull backup script '{self.pull_script}' not found.")
                self.db.update_job(
                    job_id,
                    progress=30,
                    stage="Ejecutando pull_backups.sh en todos los nodos del Swarm",
                    append_log=f"Running {self.pull_script}...",
                )
                lines: List[str] = []
                with subprocess.Popen(
                    [self.pull_script],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                ) as proc:
                    assert proc.stdout is not None
                    for line in proc.stdout:
                        clean = line.rstrip()
                        if clean:
                            lines.append(clean)
                            self.db.update_job(job_id, progress=65, append_log=clean)
                    rc = proc.wait()
                if rc != 0:
                    tail = "\n".join(lines[-8:]) or f"exit code {rc}"
                    raise RuntimeError(f"pull_backups.sh exited with code {rc}: {tail}")
                result = {"ok": True, "lines": len(lines)}

            self.db.update_job(
                job_id,
                status="succeeded",
                progress=100,
                stage="Copia completada",
                result=result,
                finished_at=utc_now_iso(),
                append_log="Backup job finished successfully.",
            )
            self.db.add_audit(username, "backup.complete", target=node_name or "all-nodes", details={"job_id": job_id})
        except Exception as exc:
            err = str(exc)
            self.db.update_job(
                job_id,
                status="failed",
                stage="Error en copia de seguridad",
                error=err,
                finished_at=utc_now_iso(),
                append_log=f"ERROR: {err}",
            )
            self.db.add_audit(
                username,
                "backup.complete",
                target=node_name or "all-nodes",
                status="error",
                details={"job_id": job_id, "error": err},
            )
            self._maybe_notify(
                "backup_failure",
                f"Error de respaldo ({node_name or 'clúster'})",
                f"El trabajo de respaldo {job_id} iniciado por {username} ha fallado:\n\n{err}\n",
            )

    # -- Hot Restore Volume -------------------------------------------------

    def start_restore_volume_job(
        self,
        *,
        username: str,
        ip_address: str = "",
        source_node: str,
        volume_name: str,
        restore_as_of: str = "now",
        target_node: Optional[str] = None,
        target_volume_name: Optional[str] = None,
        pre_backup: bool = True,
    ) -> Dict[str, Any]:
        re_mod.validate_node_name(source_node)
        re_mod.validate_volume_name(volume_name)
        at_time = re_mod.validate_restore_point(restore_as_of)
        resolved_target_node = re_mod.validate_node_name(target_node or source_node)
        resolved_target_volume = re_mod.validate_volume_name(target_volume_name or volume_name)

        job = self.db.create_job(
            "restore_volume",
            created_by=username,
            source_node=source_node,
            target_node=resolved_target_node,
            volume_name=volume_name,
            restore_as_of=at_time,
            params={
                "source_node": source_node,
                "volume_name": volume_name,
                "restore_as_of": at_time,
                "target_node": resolved_target_node,
                "target_volume_name": resolved_target_volume,
                "pre_backup": bool(pre_backup),
            },
        )
        self.db.add_audit(
            username,
            "restore.volume.start",
            target=f"{source_node}/{volume_name} -> {resolved_target_node}/{resolved_target_volume}",
            details={"job_id": job["id"], "restore_as_of": at_time, "pre_backup": bool(pre_backup)},
            ip_address=ip_address,
        )
        self._spawn(
            self._run_restore_volume_job,
            job["id"],
            username,
            source_node,
            volume_name,
            at_time,
            resolved_target_node,
            resolved_target_volume,
            bool(pre_backup),
        )
        return job

    def _run_restore_volume_job(
        self,
        job_id: str,
        username: str,
        source_node: str,
        volume_name: str,
        at_time: str,
        target_node: str,
        target_volume_name: str,
        pre_backup: bool,
    ) -> None:
        self.db.update_job(
            job_id,
            status="running",
            progress=5,
            stage="Iniciando restauración de volumen en caliente",
            started_at=utc_now_iso(),
            append_log=f"Restoring volume '{source_node}/{volume_name}' @ {at_time} -> '{target_node}/{target_volume_name}' (pre_backup={pre_backup}).",
        )

        def on_progress(pct: int, msg: str) -> None:
            self.db.update_job(job_id, progress=pct, stage=msg, append_log=msg)

        try:
            result = self.engine.restore_volume(
                source_node=source_node,
                volume_name=volume_name,
                restore_as_of=at_time,
                target_node=target_node,
                target_volume_name=target_volume_name,
                pre_backup=pre_backup,
                progress_callback=on_progress,
            )
            self.db.update_job(
                job_id,
                status="succeeded",
                progress=100,
                stage="Restauración de volumen completada",
                result=result,
                finished_at=utc_now_iso(),
                append_log=f"Completed in {result.get('duration_seconds')}s.",
            )
            self.db.add_audit(
                username,
                "restore.volume.complete",
                target=f"{source_node}/{volume_name} -> {target_node}/{target_volume_name}",
                details={"job_id": job_id, "resolved_restore_as_of": result.get("resolved_restore_as_of")},
            )
            self._maybe_notify(
                "restore",
                f"Volumen restaurado: {volume_name} -> {target_node}",
                f"Restauración completada por {username}.\nOrigen: {source_node}/{volume_name} ({at_time})\nDestino: {target_node}/{target_volume_name}\nCopia previa: {pre_backup}\n",
            )
        except Exception as exc:
            err = str(exc)
            self.db.update_job(
                job_id,
                status="failed",
                stage="Error en restauración de volumen",
                error=err,
                finished_at=utc_now_iso(),
                append_log=f"ERROR: {err}",
            )
            self.db.add_audit(
                username,
                "restore.volume.complete",
                target=f"{source_node}/{volume_name} -> {target_node}/{target_volume_name}",
                status="error",
                details={"job_id": job_id, "error": err},
            )
            self._maybe_notify(
                "restore",
                f"Error restaurando volumen {volume_name}",
                f"La restauración de {source_node}/{volume_name} hacia {target_node}/{target_volume_name} falló:\n\n{err}\n",
            )

    # -- Hot Restore Node ---------------------------------------------------

    def start_restore_node_job(
        self,
        *,
        username: str,
        ip_address: str = "",
        source_node: str,
        restore_as_of: str = "now",
        target_node: Optional[str] = None,
        pre_backup: bool = True,
    ) -> Dict[str, Any]:
        re_mod.validate_node_name(source_node)
        at_time = re_mod.validate_restore_point(restore_as_of)
        resolved_target_node = re_mod.validate_node_name(target_node or source_node)

        job = self.db.create_job(
            "restore_node",
            created_by=username,
            source_node=source_node,
            target_node=resolved_target_node,
            restore_as_of=at_time,
            params={
                "source_node": source_node,
                "restore_as_of": at_time,
                "target_node": resolved_target_node,
                "pre_backup": bool(pre_backup),
            },
        )
        self.db.add_audit(
            username,
            "restore.node.start",
            target=f"{source_node} -> {resolved_target_node}",
            details={"job_id": job["id"], "restore_as_of": at_time, "pre_backup": bool(pre_backup)},
            ip_address=ip_address,
        )
        self._spawn(
            self._run_restore_node_job,
            job["id"],
            username,
            source_node,
            at_time,
            resolved_target_node,
            bool(pre_backup),
        )
        return job

    def _run_restore_node_job(
        self,
        job_id: str,
        username: str,
        source_node: str,
        at_time: str,
        target_node: str,
        pre_backup: bool,
    ) -> None:
        self.db.update_job(
            job_id,
            status="running",
            progress=5,
            stage="Iniciando restauración completa de nodo",
            started_at=utc_now_iso(),
            append_log=f"Restoring full node '{source_node}' @ {at_time} -> '{target_node}' (pre_backup={pre_backup}).",
        )

        def on_progress(pct: int, msg: str) -> None:
            self.db.update_job(job_id, progress=pct, stage=msg, append_log=msg)

        try:
            result = self.engine.restore_node(
                source_node=source_node,
                restore_as_of=at_time,
                target_node=target_node,
                pre_backup=pre_backup,
                progress_callback=on_progress,
            )
            ok = bool(result.get("ok"))
            status = "succeeded" if ok else "failed"
            err = None if ok else f"{len(result.get('failed_volumes', []))} volumen(es) fallaron durante la restauración."
            self.db.update_job(
                job_id,
                status=status,
                progress=100,
                stage="Restauración de nodo completada" if ok else "Restauración completada con errores",
                result=result,
                error=err,
                finished_at=utc_now_iso(),
                append_log=f"Restored={len(result.get('restored_volumes', []))}, Failed={len(result.get('failed_volumes', []))}.",
            )
            self.db.add_audit(
                username,
                "restore.node.complete",
                target=f"{source_node} -> {target_node}",
                status="ok" if ok else "error",
                details={
                    "job_id": job_id,
                    "restored_count": len(result.get("restored_volumes", [])),
                    "failed_count": len(result.get("failed_volumes", [])),
                },
            )
            self._maybe_notify(
                "restore",
                f"Restauración de nodo {'completada' if ok else 'con errores'}: {source_node} -> {target_node}",
                f"Usuario: {username}\nOrigen: {source_node} ({at_time})\nDestino: {target_node}\nVolúmenes restaurados: {', '.join(result.get('restored_volumes', []))}\n",
            )
        except Exception as exc:
            err = str(exc)
            self.db.update_job(
                job_id,
                status="failed",
                stage="Error en restauración de nodo",
                error=err,
                finished_at=utc_now_iso(),
                append_log=f"ERROR: {err}",
            )
            self.db.add_audit(
                username,
                "restore.node.complete",
                target=f"{source_node} -> {target_node}",
                status="error",
                details={"job_id": job_id, "error": err},
            )
            self._maybe_notify(
                "restore",
                f"Error restaurando nodo {source_node}",
                f"La restauración de {source_node} hacia {target_node} falló:\n\n{err}\n",
            )

    # -- Retention Purge ----------------------------------------------------

    def start_purge_job(
        self,
        *,
        username: str,
        ip_address: str = "",
        older_than: str,
        node_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        spec = re_mod.validate_restore_point(older_than)
        if spec == "now":
            raise re_mod.ValidationError("El periodo de retención no puede ser 'now'.")
        if node_name:
            re_mod.validate_node_name(node_name)

        job = self.db.create_job(
            "purge",
            created_by=username,
            source_node=node_name,
            restore_as_of=spec,
            params={"older_than": spec, "node_name": node_name},
        )
        self.db.add_audit(
            username,
            "retention.purge.start",
            target=node_name or "all-nodes",
            details={"job_id": job["id"], "older_than": spec},
            ip_address=ip_address,
        )
        self._spawn(self._run_purge_job, job["id"], username, spec, node_name)
        return job

    def _run_purge_job(self, job_id: str, username: str, older_than: str, node_name: Optional[str]) -> None:
        self.db.update_job(
            job_id,
            status="running",
            progress=10,
            stage=f"Purgando incrementos anteriores a {older_than}",
            started_at=utc_now_iso(),
            append_log=f"Starting retention purge (older_than={older_than}, target={node_name or 'all-nodes'}).",
        )
        try:
            targets = [node_name] if node_name else sorted(self.engine.list_backup_repositories().keys())
            purged: List[str] = []
            failed: List[Dict[str, str]] = []
            total = max(1, len(targets))
            for idx, n in enumerate(targets, start=1):
                pct = 15 + int(((idx - 1) / total) * 80)
                self.db.update_job(
                    job_id,
                    progress=pct,
                    stage=f"Purgando nodo {idx}/{len(targets)}: {n}",
                    append_log=f"Purging '{n}' (--remove-older-than {older_than})...",
                )
                try:
                    self.engine.purge_older_than(n, older_than)
                    purged.append(n)
                except Exception as exc:
                    failed.append({"node": n, "error": str(exc)})
                    self.db.update_job(job_id, append_log=f"ERROR on '{n}': {exc}")

            ok = len(failed) == 0
            ret_cfg = load_retention_settings(self.db)
            ret_cfg["last_run_at"] = utc_now_iso()
            ret_cfg["last_status"] = "succeeded" if ok else "failed"
            self.db.set_setting("retention", ret_cfg)

            self.db.update_job(
                job_id,
                status="succeeded" if ok else "failed",
                progress=100,
                stage="Purga completada" if ok else "Purga completada con errores",
                result={"ok": ok, "older_than": older_than, "purged_nodes": purged, "failed_nodes": failed},
                error=None if ok else f"{len(failed)} nodo(s) fallaron al purgar.",
                finished_at=utc_now_iso(),
                append_log=f"Purge finished: purged={len(purged)}, failed={len(failed)}.",
            )
            self.db.add_audit(
                username,
                "retention.purge.complete",
                target=node_name or "all-nodes",
                status="ok" if ok else "error",
                details={"job_id": job_id, "older_than": older_than, "purged": purged, "failed": failed},
            )
        except Exception as exc:
            err = str(exc)
            self.db.update_job(
                job_id,
                status="failed",
                stage="Error en purga",
                error=err,
                finished_at=utc_now_iso(),
                append_log=f"ERROR: {err}",
            )
            self.db.add_audit(
                username,
                "retention.purge.complete",
                target=node_name or "all-nodes",
                status="error",
                details={"job_id": job_id, "error": err},
            )
