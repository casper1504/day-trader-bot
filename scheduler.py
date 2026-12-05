#!/usr/bin/env python3
"""
In-process 24/7 background scheduler for day-trader-bot (stocks + crypto + EOD summary).

Runs as a non-root user daemon so it does not depend on systemd/cron service
and inherits the session's secret environment variables directly in memory.
"""

from __future__ import annotations

import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

BOT_DIR = Path(__file__).resolve().parent
LOG_DIR = BOT_DIR / "trader"
LOG_DIR.mkdir(parents=True, exist_ok=True)


def run_job(name: str, cmd: list[str], log_name: str) -> None:
    log_path = LOG_DIR / log_name
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    proc = subprocess.run(cmd, cwd=str(BOT_DIR), capture_output=True, text=True)
    with log_path.open("a") as f:
        f.write(f"=== {ts} [{name}] (rc={proc.returncode}) ===\n")
        if proc.stdout:
            f.write(proc.stdout + ("\n" if not proc.stdout.endswith("\n") else ""))
        if proc.stderr:
            f.write(proc.stderr + ("\n" if not proc.stderr.endswith("\n") else ""))
    print(f"[{ts}] {name} finished (rc={proc.returncode})", flush=True)


def main() -> int:
    print("day-trader-bot scheduler started (24/7 crypto + market-hours stocks + daily EOD summary)", flush=True)
    last_summary_date: str | None = None

    while True:
        now = datetime.now(timezone.utc)
        weekday = now.weekday()  # 0=Mon .. 6=Sun
        hour = now.hour
        minute = now.minute
        today = now.strftime("%Y-%m-%d")

        # 1. Crypto bot: every 5 minutes, 24/7
        run_job(
            "crypto",
            [sys.executable, str(BOT_DIR / "crypto_bot.py"), "--auto-paper", "--telegram"],
            "crypto_cron.log",
        )

        # 2. Stock bot: every 5 minutes, Mon-Fri 13:00-20:55 UTC
        if weekday < 5 and 13 <= hour <= 20:
            run_job(
                "stocks",
                [sys.executable, str(BOT_DIR / "bot.py"), "--auto-paper", "--telegram", "--set-alerts"],
                "cron.log",
            )

        # 3. End-of-day summary: once daily at/after 21:05 UTC
        if (hour > 21 or (hour == 21 and minute >= 5)) and last_summary_date != today:
            run_job(
                "eod_summary",
                [sys.executable, str(BOT_DIR / "daily_summary.py"), "--telegram"],
                "summary_cron.log",
            )
            last_summary_date = today

        # Sleep until the next 5-minute mark
        time.sleep(300)


if __name__ == "__main__":
    raise SystemExit(main())
