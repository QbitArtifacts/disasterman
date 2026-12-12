#!/usr/bin/env python3
"""Lightweight 5-field UTC cron scheduler for DisasterMan pull backups."""

import datetime
import os
import signal
import subprocess
import sys
import time
from typing import Set, Tuple

_stop_requested = False
_active_proc = None


def log(level: str, message: str) -> None:
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sys.stderr.write(f"[{ts}] [{level}] {message}\n")
    sys.stderr.flush()


def _parse_field(field: str, min_val: int, max_val: int, is_dow: bool = False) -> Tuple[Set[int], bool]:
    """Parse a single cron field into (matching_values, is_wildcard)."""
    field = field.strip()
    if not field:
        raise ValueError("Empty cron field")

    is_wildcard = field == "*"
    values: Set[int] = set()

    for part in field.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"Empty list element in cron field '{field}'")

        step = 1
        if "/" in part:
            range_part, step_str = part.split("/", 1)
            if not step_str.isdigit() or int(step_str) <= 0:
                raise ValueError(f"Invalid step '{step_str}' in cron field '{field}'")
            step = int(step_str)
        else:
            range_part = part

        if range_part == "*":
            start, end = min_val, max_val
        elif "-" in range_part:
            start_str, end_str = range_part.split("-", 1)
            if not (start_str.isdigit() and end_str.isdigit()):
                raise ValueError(f"Invalid range '{range_part}' in cron field '{field}'")
            start, end = int(start_str), int(end_str)
            if start > end:
                raise ValueError(f"Inverted range '{range_part}' in cron field '{field}'")
        else:
            if not range_part.isdigit():
                raise ValueError(f"Invalid value '{range_part}' in cron field '{field}'")
            start = end = int(range_part)

        upper_bound = 7 if is_dow else max_val
        if start < min_val or end > upper_bound:
            raise ValueError(
                f"Value out of bounds ({min_val}-{upper_bound}) in cron field '{field}'"
            )

        for v in range(start, end + 1, step):
            values.add(0 if (is_dow and v == 7) else v)

    if not values:
        raise ValueError(f"Cron field '{field}' matched no values")
    return values, is_wildcard


class CronSchedule:
    def __init__(self, expr: str) -> None:
        parts = expr.strip().split()
        if len(parts) != 5:
            raise ValueError(
                f"Invalid CRON_SCHEDULE '{expr}': expected 5 whitespace-separated fields"
            )
        self.expr = expr.strip()
        self.minutes, _ = _parse_field(parts[0], 0, 59)
        self.hours, _ = _parse_field(parts[1], 0, 23)
        self.doms, self.dom_wild = _parse_field(parts[2], 1, 31)
        self.months, _ = _parse_field(parts[3], 1, 12)
        self.dows, self.dow_wild = _parse_field(parts[4], 0, 6, is_dow=True)

    def matches(self, dt: datetime.datetime) -> bool:
        if dt.minute not in self.minutes:
            return False
        if dt.hour not in self.hours:
            return False
        if dt.month not in self.months:
            return False

        # Python weekday(): Monday=0 .. Sunday=6 -> cron: Sunday=0, Monday=1 .. Saturday=6
        cron_dow = (dt.weekday() + 1) % 7
        dom_match = dt.day in self.doms
        dow_match = cron_dow in self.dows

        if self.dom_wild and self.dow_wild:
            return True
        if self.dom_wild:
            return dow_match
        if self.dow_wild:
            return dom_match
        # Standard cron semantics when both DOM and DOW are restricted: match either
        return dom_match or dow_match

    def next_run(self, after: datetime.datetime) -> datetime.datetime:
        candidate = after.replace(second=0, microsecond=0) + datetime.timedelta(minutes=1)
        # Search up to 4 years ahead (covers leap days like Feb 29)
        limit = candidate + datetime.timedelta(days=366 * 4)
        while candidate <= limit:
            if candidate.month not in self.months:
                if candidate.month == 12:
                    candidate = candidate.replace(year=candidate.year + 1, month=1, day=1, hour=0, minute=0)
                else:
                    candidate = candidate.replace(month=candidate.month + 1, day=1, hour=0, minute=0)
                continue
            if not self._day_matches(candidate):
                candidate = (candidate + datetime.timedelta(days=1)).replace(hour=0, minute=0)
                continue
            if candidate.hour not in self.hours:
                candidate = (candidate + datetime.timedelta(hours=1)).replace(minute=0)
                continue
            if candidate.minute in self.minutes:
                return candidate
            candidate += datetime.timedelta(minutes=1)
        raise ValueError(f"Could not find a next run time for schedule '{self.expr}'")

    def _day_matches(self, dt: datetime.datetime) -> bool:
        cron_dow = (dt.weekday() + 1) % 7
        dom_match = dt.day in self.doms
        dow_match = cron_dow in self.dows
        if self.dom_wild and self.dow_wild:
            return True
        if self.dom_wild:
            return dow_match
        if self.dow_wild:
            return dom_match
        return dom_match or dow_match


def _handle_signal(signum: int, _frame) -> None:
    global _stop_requested
    _stop_requested = True
    log("INFO", f"Pull scheduler received signal {signum}; shutting down...")
    if _active_proc is not None and _active_proc.poll() is None:
        try:
            _active_proc.terminate()
        except OSError:
            pass


def run_pull_script(script_path: str) -> int:
    global _active_proc
    log("INFO", f"Executing pull backup command: {script_path}")
    _active_proc = subprocess.Popen([script_path])
    try:
        rc = _active_proc.wait()
    finally:
        _active_proc = None
    if rc != 0:
        log("WARN", f"Pull backup command exited with status {rc}.")
    return rc


def _sleep_interruptible(seconds: float) -> None:
    deadline = time.monotonic() + max(0.0, seconds)
    while not _stop_requested:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(remaining, 1.0))


def main(argv=None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    schedule_expr = os.environ.get("CRON_SCHEDULE", "0 4 * * *")
    pull_script = os.environ.get("PULL_BACKUP_SCRIPT", "/usr/local/bin/pull_backups.sh")
    run_initial = os.environ.get("RUN_INITIAL_BACKUP", "true").lower() == "true"
    try:
        initial_max_retries = max(0, int(os.environ.get("INITIAL_BACKUP_MAX_RETRIES", "5")))
    except ValueError:
        initial_max_retries = 5
    try:
        initial_retry_delay = max(1, int(os.environ.get("INITIAL_BACKUP_RETRY_DELAY", "30")))
    except ValueError:
        initial_retry_delay = 30

    if "--validate" in args:
        try:
            CronSchedule(schedule_expr)
        except ValueError as exc:
            log("ERROR", str(exc))
            return 1
        return 0

    try:
        schedule = CronSchedule(schedule_expr)
    except ValueError as exc:
        log("ERROR", str(exc))
        return 1

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    log("INFO", f"Pull backup scheduler started with UTC schedule '{schedule.expr}'.")

    if run_initial and not _stop_requested:
        log("INFO", "Running initial pull backup cycle...")
        rc = run_pull_script(pull_script)
        attempt = 0
        while rc != 0 and attempt < initial_max_retries and not _stop_requested:
            attempt += 1
            log(
                "INFO",
                f"Initial pull backup did not complete cleanly (status {rc}); retrying in {initial_retry_delay}s (attempt {attempt}/{initial_max_retries}, waiting for rolling agent updates/key sync)...",
            )
            _sleep_interruptible(initial_retry_delay)
            if _stop_requested:
                break
            rc = run_pull_script(pull_script)

    while not _stop_requested:
        now = datetime.datetime.now(datetime.timezone.utc)
        target = schedule.next_run(now)
        log("INFO", f"Next pull backup scheduled for {target.strftime('%Y-%m-%dT%H:%M:%SZ')}.")
        while not _stop_requested:
            remaining = (target - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
            if remaining <= 0:
                break
            time.sleep(min(remaining, 1.0))
        if _stop_requested:
            break
        run_pull_script(pull_script)

    log("INFO", "Pull backup scheduler stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
