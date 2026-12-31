#!/usr/bin/env python3
"""Fetch S&P 500 daily closes and write spx_daily.json for the brief's Overview chart.

Runs from the "SPX daily history" GitHub Action once a day after the close.
Standard library only. The page computes the 50- and 200-day EMAs itself from
these closes, so the file holds closes only: about eight years of them, which
gives the 200-day EMA a full year to settle before the seven years it shows.

Sources, tried in order: Nasdaq historical API (SPX), FRED (SP500), Yahoo Finance
chart endpoint (^GSPC, often rate-limited from GitHub runners), Stooq CSV (^SPX). New rows are merged into the existing file, so a short or failed
fetch never shortens the history. If every source fails, the file is left alone.
"""
import csv
import io
import json
import os
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "spx_daily.json")
YEARS = 8
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def get(url, tries=3, timeout=30, headers=None):
    last = None
    for i in range(tries):
        try:
            h = {"User-Agent": UA, "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}
            h.update(headers or {})
            req = urllib.request.Request(url, headers=h)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(3 * (i + 1))
    raise RuntimeError(f"{url}: {last}")


def yahoo(start):
    p1 = int(datetime(start.year, start.month, start.day, tzinfo=timezone.utc).timestamp())
    p2 = int(time.time()) + 86400
    for host in ("query1", "query2"):
        try:
            url = (f"https://{host}.finance.yahoo.com/v8/finance/chart/%5EGSPC"
                   f"?period1={p1}&period2={p2}&interval=1d&includePrePost=false&events=")
            res = json.loads(get(url))["chart"]["result"][0]
            ts, cl = res["timestamp"], res["indicators"]["quote"][0]["close"]
            out = {}
            for t, c in zip(ts, cl):
                if c is None:
                    continue
                d = datetime.fromtimestamp(t, NY).date()
                out[d.isoformat()] = round(float(c), 2)
            # Drop today's row while the session is still open (Yahoo returns a live bar).
            now = datetime.now(NY)
            if now.date().isoformat() in out and now.hour < 17:
                out.pop(now.date().isoformat())
            return out, "Yahoo Finance (^GSPC daily)"
        except Exception as e:  # noqa: BLE001
            print(f"yahoo {host} failed: {e}", file=sys.stderr)
    return None, None


def nasdaq(start):
    try:
        today = date.today()
        url = ("https://api.nasdaq.com/api/quote/SPX/historical?assetclass=index"
               f"&fromdate={start.isoformat()}&limit=9999&todate={today.isoformat()}")
        j = json.loads(get(url, timeout=45, headers={
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://www.nasdaq.com", "Referer": "https://www.nasdaq.com/"}))
        rows = ((j.get("data") or {}).get("tradesTable") or {}).get("rows") or []
        out = {}
        for r in rows:
            m, d, y = r["date"].split("/")
            c = float(str(r["close"]).replace(",", "").replace("$", ""))
            out[f"{y}-{m}-{d}"] = round(c, 2)
        if not out:
            print(f"nasdaq: empty response {str(j)[:200]}", file=sys.stderr)
        return (out, "Nasdaq.com historical data (SPX)") if out else (None, None)
    except Exception as e:  # noqa: BLE001
        print(f"nasdaq failed: {e}", file=sys.stderr)
        return None, None


def stooq(start):
    try:
        txt = get(f"https://stooq.com/q/d/l/?s=%5Espx&d1={start:%Y%m%d}&i=d")
        if not txt.startswith("Date"):
            print(f"stooq: unexpected response {txt[:120]!r}", file=sys.stderr)
        out = {}
        for row in csv.DictReader(io.StringIO(txt)):
            if row.get("Close"):
                out[row["Date"]] = round(float(row["Close"]), 2)
        return (out, "Stooq (^SPX daily)") if out else (None, None)
    except Exception as e:  # noqa: BLE001
        print(f"stooq failed: {e}", file=sys.stderr)
        return None, None


def fred(start):
    try:
        txt = get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id=SP500&cosd={start.isoformat()}",
                  tries=2, timeout=120)
        out = {}
        for row in csv.reader(io.StringIO(txt)):
            if len(row) == 2 and row[1] not in ("", ".", "SP500"):
                try:
                    out[row[0]] = round(float(row[1]), 2)
                except ValueError:
                    pass
        return (out, "FRED (SP500, S&P Dow Jones Indices)") if out else (None, None)
    except Exception as e:  # noqa: BLE001
        print(f"fred failed: {e}", file=sys.stderr)
        return None, None


def valid(rows):
    """Enough rows and no wild values: a guard against a broken or truncated response."""
    if not rows or len(rows) < 1500:
        return False
    vals = list(rows.values())
    return all(500 < v < 50000 for v in vals)


def main():
    start = date.today() - timedelta(days=int(365.25 * YEARS) + 10)
    old = {}
    if os.path.exists(OUT):
        try:
            with open(OUT) as f:
                old = {d: c for d, c in json.load(f)["closes"]}
        except Exception as e:  # noqa: BLE001
            print(f"existing file unreadable: {e}", file=sys.stderr)
    for fn in (nasdaq, fred, yahoo, stooq):
        rows, src = fn(start)
        if valid(rows):
            break
        print(f"{fn.__name__}: no usable data", file=sys.stderr)
    else:
        print("All sources failed; spx_daily.json left unchanged", file=sys.stderr)
        return 1
    merged = {**old, **rows}
    keep = sorted(d for d in merged if d >= start.isoformat())
    closes = [[d, merged[d]] for d in keep]
    if old and [[d, old[d]] for d in sorted(old) if d >= start.isoformat()] == closes:
        print("No change")
        return 0
    doc = {"symbol": "SPX", "name": "S&P 500 index daily closes",
           "asof": closes[-1][0], "updated": datetime.now(NY).strftime("%Y-%m-%d %H:%M ET"),
           "source": src, "closes": closes}
    with open(OUT, "w") as f:
        json.dump(doc, f, separators=(",", ":"))
        f.write("\n")
    print(f"Wrote {len(closes)} closes {closes[0][0]} → {closes[-1][0]} from {src}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
