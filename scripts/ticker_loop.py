#!/usr/bin/env python3
"""Keep quotes.json fresh through the US session from one long-running GitHub Action.

GitHub starts scheduled runs late, so relying on a new run every 15 minutes gave
updates 40-60 minutes apart. Instead one run stays up, fetches on each quarter hour
and pushes any change. A job may last at most 6 hours, so a run stops after 5.5 and
the next scheduled run, already waiting in the workflow's concurrency group, takes over.

  ticker_loop.py          loop until the session ends (scheduled runs)
  ticker_loop.py --once   one round now, whatever the time (manual runs; set FORCE=1)
"""
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta

import fetch_quotes as fq

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BRANCH = os.environ.get("GITHUB_REF_NAME", "main")
MAX_RUN = timedelta(hours=5, minutes=30)
MAX_WAIT = timedelta(minutes=100)
STEP = 15  # minutes


def now_ny():
    return datetime.now(fq.NY)


def git(*args):
    subprocess.run(["git", *args], cwd=ROOT, check=True, timeout=120)


def sync():
    git("fetch", "--quiet", "--depth", "1", "origin", BRANCH)
    git("reset", "--quiet", "--hard", "FETCH_HEAD")


def one_round():
    """Fetch once and push quotes.json if it changed. The daily brief also pushes to
    this branch, so each attempt starts from the newest commit."""
    sync()
    subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "fetch_quotes.py")], check=True, timeout=300)
    with open(fq.OUT, encoding="utf-8") as f:
        fresh = f.read()
    for attempt in range(4):
        if attempt:
            time.sleep(5)
            sync()
            with open(fq.OUT, "w", encoding="utf-8") as f:
                f.write(fresh)
        if subprocess.run(["git", "diff", "--quiet", "--", "quotes.json"], cwd=ROOT).returncode == 0:
            print("No changes", flush=True)
            return
        git("add", "quotes.json")
        git("commit", "--quiet", "-m", f"Ticker quotes {now_ny():%Y-%m-%d %H:%M} ET")
        try:
            git("push", "--quiet", "origin", f"HEAD:{BRANCH}")
            print("Pushed", flush=True)
            return
        except subprocess.CalledProcessError:
            print("Push rejected; retrying on the newest commit", flush=True)
    raise RuntimeError("could not push quotes.json")


def next_mark(now):
    """The next quarter hour, plus a few seconds so the feed has ticked over."""
    base = now.replace(minute=now.minute // STEP * STEP, second=0, microsecond=0)
    return base + timedelta(minutes=STEP, seconds=10)


def loop():
    started = now = now_ny()
    if not fq.trading_day(now.date()):
        print("Not a US trading day; nothing to do.")
        return
    opening = now.replace(hour=9, minute=25, second=0, microsecond=0)
    if now < opening:
        if opening - now > MAX_WAIT:
            print("Too early; a later run will cover the open.")
            return
        print(f"Waiting for {opening:%H:%M} ET", flush=True)
        time.sleep((opening - now).total_seconds() + 1)
    while fq.market_window(now_ny()):
        try:
            one_round()
        except Exception as e:  # noqa: BLE001 - one bad round must not end the session
            print("Round failed:", e, flush=True)
        now = now_ny()
        mark = next_mark(now)
        if mark - started > MAX_RUN:
            print("Handing over to the next run.")
            return
        time.sleep(max(0.0, (mark - now).total_seconds()))
    print("Outside the session; done.")


if __name__ == "__main__":
    one_round() if "--once" in sys.argv else loop()
