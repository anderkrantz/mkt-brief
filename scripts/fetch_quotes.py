#!/usr/bin/env python3
"""Fetch delayed quotes for the brief's scrolling ticker and write quotes.json.

Runs from a scheduled GitHub Action. Uses only the standard library.
Source: Yahoo Finance chart endpoint (delayed). Any symbol that fails keeps
its previous value from the existing quotes.json, so one bad fetch never
blanks the ticker. Outside US market hours it exits without changes unless
FORCE=1 is set (used for manual runs).
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "quotes.json")

# ticker code on the page -> (Yahoo symbol, kind)
# kind: "index" (plain number), "usd" ($ price), "yield" (% level, change in bp), "vix"
SYMBOLS = [
    ("SPX", "^GSPC", "index"),
    ("INDU", "^DJI", "index"),
    ("CCMP", "^IXIC", "index"),
    ("RTY", "^RUT", "index"),
    ("VIX", "^VIX", "index"),
    ("UST10Y", "^TNX", "yield"),
    ("UST2Y", "2YY=F", "yield"),
    ("UST30Y", "^TYX", "yield"),
    ("BRENT", "BZ=F", "usd"),
    ("WTI", "CL=F", "usd"),
    ("NVDA", "NVDA", "usd"),
    ("MU", "MU", "usd"),
    ("AMD", "AMD", "usd"),
    ("SMH", "SMH", "usd"),
]

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def market_window(now):
    """True from 09:25 to 16:20 ET on weekdays (holidays simply produce no new data)."""
    if now.weekday() >= 5:
        return False
    m = now.hour * 60 + now.minute
    return 9 * 60 + 25 <= m <= 16 * 60 + 20


def fetch_chart(sym):
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote(sym, safe="") + "?range=1d&interval=5m")
    last_err = None
    for host in ("query1", "query2"):
        u = url.replace("query1", host)
        try:
            req = urllib.request.Request(u, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.load(r)
            return data["chart"]["result"][0]["meta"]
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(1)
    raise RuntimeError(f"{sym}: {last_err}")


def fmt(code, kind, meta):
    price = meta.get("regularMarketPrice")
    prev = meta.get("previousClose") or meta.get("chartPreviousClose")
    ts = meta.get("regularMarketTime")
    if price is None or prev in (None, 0) or ts is None:
        raise ValueError(f"{code}: incomplete data")
    price, prev = float(price), float(prev)
    if kind == "yield" and price > 20:  # some feeds quote yield x10
        price, prev = price / 10, prev / 10
    asof = datetime.fromtimestamp(int(ts), NY).strftime("%Y-%m-%d %H:%M")
    if kind == "yield":
        last = f"{price:.2f}%"
        bp = round((price - prev) * 100, 1)
        if abs(bp) < 0.05:
            change = "0bp"
        else:
            change = f"{'+' if bp > 0 else '−'}{abs(bp):g}bp"
    else:
        pct = (price / prev - 1) * 100
        last = f"${price:,.2f}" if kind == "usd" else f"{price:,.2f}"
        change = "0.00%" if abs(pct) < 0.005 else f"{'+' if pct > 0 else '−'}{abs(pct):.2f}%"
    return {"symbol": code, "last": last, "change": change, "asof": asof,
            "url": "https://finance.yahoo.com/quote/" + urllib.parse.quote(meta.get("symbol") or code, safe="")}


def main():
    now = datetime.now(NY)
    force = os.environ.get("FORCE") == "1"
    if not force and not market_window(now):
        print("Outside US market hours; nothing to do.")
        return 0

    old = {}
    try:
        with open(OUT) as f:
            old = {q["symbol"]: q for q in json.load(f).get("quotes", [])}
    except Exception:  # noqa: BLE001
        pass

    quotes, ok, failed = [], 0, []
    for code, sym, kind in SYMBOLS:
        try:
            quotes.append(fmt(code, kind, fetch_chart(sym)))
            ok += 1
        except Exception as e:  # noqa: BLE001
            failed.append(str(e))
            if code in old:
                quotes.append(old[code])
        time.sleep(0.4)

    print(f"Fetched {ok}/{len(SYMBOLS)}")
    for f_ in failed:
        print("  failed:", f_)
    if ok == 0:
        print("No quotes fetched; leaving quotes.json unchanged.")
        return 1 if not old else 0

    if [q for q in quotes] == [old.get(q["symbol"]) for q in quotes]:
        print("No change in quotes.")
        return 0

    out = {"updated": now.strftime("%Y-%m-%d %H:%M"),
           "source": "Yahoo Finance, delayed",
           "quotes": quotes}
    with open(OUT, "w") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print("Wrote", OUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
