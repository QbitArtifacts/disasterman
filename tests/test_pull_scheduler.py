#!/usr/bin/env python3
"""Unit tests for server/pull_scheduler.py."""

import datetime
import os
import sys
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO_ROOT, "server"))

from pull_scheduler import CronSchedule  # noqa: E402


class TestCronSchedule(unittest.TestCase):
    def test_daily_default_schedule(self):
        sched = CronSchedule("0 4 * * *")
        base = datetime.datetime(2026, 12, 12, 3, 30, tzinfo=datetime.timezone.utc)
        self.assertEqual(
            sched.next_run(base),
            datetime.datetime(2026, 12, 12, 4, 0, tzinfo=datetime.timezone.utc),
        )
        after_run = datetime.datetime(2026, 12, 12, 4, 0, tzinfo=datetime.timezone.utc)
        self.assertEqual(
            sched.next_run(after_run),
            datetime.datetime(2026, 12, 13, 4, 0, tzinfo=datetime.timezone.utc),
        )

    def test_step_and_range(self):
        sched = CronSchedule("*/15 2-4 * * 1-5")
        # 2026-12-12 is Saturday (dow 6); next Monday is 2026-12-14
        sat = datetime.datetime(2026, 12, 12, 3, 0, tzinfo=datetime.timezone.utc)
        self.assertEqual(
            sched.next_run(sat),
            datetime.datetime(2026, 12, 14, 2, 0, tzinfo=datetime.timezone.utc),
        )
        mon = datetime.datetime(2026, 12, 14, 2, 0, tzinfo=datetime.timezone.utc)
        self.assertEqual(
            sched.next_run(mon),
            datetime.datetime(2026, 12, 14, 2, 15, tzinfo=datetime.timezone.utc),
        )

    def test_sunday_0_and_7_equivalent(self):
        sched0 = CronSchedule("30 5 * * 0")
        sched7 = CronSchedule("30 5 * * 7")
        sat = datetime.datetime(2026, 12, 12, 23, 0, tzinfo=datetime.timezone.utc)
        expected = datetime.datetime(2026, 12, 13, 5, 30, tzinfo=datetime.timezone.utc)
        self.assertEqual(sched0.next_run(sat), expected)
        self.assertEqual(sched7.next_run(sat), expected)

    def test_dom_and_dow_or_semantics(self):
        # 15th of month OR Sunday
        sched = CronSchedule("0 0 15 * 0")
        # 2026-12-12 is Saturday -> Sunday Dec 13 matches DOW
        sat = datetime.datetime(2026, 12, 12, 12, 0, tzinfo=datetime.timezone.utc)
        self.assertEqual(
            sched.next_run(sat),
            datetime.datetime(2026, 12, 13, 0, 0, tzinfo=datetime.timezone.utc),
        )
        # After Sunday Dec 13 -> Tuesday Dec 15 matches DOM
        sun = datetime.datetime(2026, 12, 13, 0, 0, tzinfo=datetime.timezone.utc)
        self.assertEqual(
            sched.next_run(sun),
            datetime.datetime(2026, 12, 15, 0, 0, tzinfo=datetime.timezone.utc),
        )

    def test_invalid_schedules_raise(self):
        for bad in ["0 4 * *", "60 4 * * *", "0 24 * * *", "0 4 32 * *", "0 4 * * 8", "*/0 * * * *", "5-2 * * * *"]:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    CronSchedule(bad)


if __name__ == "__main__":
    unittest.main()
