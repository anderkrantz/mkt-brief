#!/usr/bin/env python3
"""Fetch delayed quotes for the brief's scrolling ticker and write quotes.json.

Runs from a scheduled GitHub Action. Standard library only.
Primary source: CNBC's public quote service (one request for every symbol).
Fallback per symbol: Yahoo Finance chart endpoint (often rate-limited from
GitHub runners, so it is tried briefly and abandoned after repeated 429s).
A symbol that fails everywhere keeps its previous value from quotes.json, so
one bad run never blanks the ticker. Outside US market hours the script exits
without changes unless FORCE=1 (manual runs).
"""
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "quotes.json")
DEBUG = os.environ.get("DEBUG") == "1"

# page code, CNBC symbol, Yahoo symbol, kind ("index", "usd" for $ prices, "yield" for % levels with bp changes)
SYMBOLS = [
    ("SPX", ".SPX", "^GSPC", "index"),
    ("INDU", ".DJI", "^DJI", "index"),
    ("CCMP", ".IXIC", "^IXIC", "index"),
    ("RTY", ".RUT", "^RUT", "index"),
    ("VIX", ".VIX", "^VIX", "index"),
    ("UST10Y", "US10Y", "^TNX", "yield"),
    ("UST2Y", "US2Y", "2YY=F", "yield"),
    ("UST30Y", "US30Y", "^TYX", "yield"),
    ("BRENT", "@LCO.1", "BZ=F", "usd"),
    ("WTI", "@CL.1", "CL=F", "usd"),
    ("NVDA", "NVDA", "NVDA", "usd"),
    ("MU", "MU", "MU", "usd"),
    ("AMD", "AMD", "AMD", "usd"),
    ("SMH", "SMH", "SMH", "usd"),
]

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
_opener.addheaders = [("User-Agent", UA), ("Accept", "application/json,text/html;q=0.9,*/*;q=0.8"),
                      ("Accept-Language", "en-US,en;q=0.9")]


def market_window(now):
    """True from 09:25 to 16:20 ET on weekdays (holidays simply produce no new data)."""
    if now.weekday() >= 5:
        return False
    m = now.hour * 60 + now.minute
    return 9 * 60 + 25 <= m <= 16 * 60 + 20


def num(v):
    if v is None:
        return None
    s = re.sub(r"[,%$+\s]", "", str(v)).replace("UNCH", "0")
    try:
        return float(s)
    except ValueError:
        return None


def build(code, kind, price, prev, when, url):
    """Format one quote the way the page expects. `when` is an aware datetime."""
    if price is None or prev in (None, 0):
        raise ValueError(f"{code}: incomplete data")
    if kind == "yield" and price > 20:  # some feeds quote yields x10
        price, prev = price / 10, prev / 10
    asof = when.astimezone(NY).strftime("%Y-%m-%d %H:%M")
    if kind == "yield":
        last = f"{price:.2f}%"
        bp = round((price - prev) * 100, 1)
        change = "0bp" if abs(bp) < 0.05 else f"{'+' if bp > 0 else '−'}{abs(bp):g}bp"
    else:
        pct = (price / prev - 1) * 100
        last = f"${price:,.2f}" if kind == "usd" else f"{price:,.2f}"
        change = "0.00%" if abs(pct) < 0.005 else f"{'+' if pct > 0 else '−'}{abs(pct):.2f}%"
    return {"symbol": code, "last": last, "change": change, "asof": asof, "url": url}


def parse_time(s):
    if not s:
        return None
    s = str(s).strip()
    m = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?([+-]\d\d):?(\d\d)$", s)
    if m:
        s = f"{m.group(1)}{m.group(2)}:{m.group(3)}"
    try:
        d = datetime.fromisoformat(s)
        return d if d.tzinfo else d.replace(tzinfo=NY)
    except ValueError:
        return None


# ── CNBC ──
def cnbc_time(v):
    """CNBC gives a full timestamp intraday but only a date once a session is over."""
    now = datetime.now(NY)
    t = parse_time(v)
    if t and "T" in str(v):
        return min(t, now)
    m = re.match(r"^(\d{4})-(\d\d)-(\d\d)$", str(v or "").strip())
    if not m:
        return now
    d = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), 16, 0, tzinfo=NY)
    return now if (d.date() == now.date() and market_window(now)) else min(d, now)


def fetch_cnbc():
    syms = "|".join(s[1] for s in SYMBOLS)
    url = ("https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol?"
           + urllib.parse.urlencode({"symbols": syms, "requestMethod": "itv", "noform": "1",
                                     "partnerId": "2", "fund": "1", "exthrs": "0", "output": "json", "events": "0"}))
    with _opener.open(url, timeout=25) as r:
        data = json.load(r)
    rows = (data.get("FormattedQuoteResult") or {}).get("FormattedQuote") or []
    if isinstance(rows, dict):
        rows = [rows]
    if DEBUG and rows:
        for row in rows:
            print("CNBC row:", json.dumps({k: row.get(k) for k in (
                "symbol", "last", "change", "change_pct", "previous_day_closing", "open", "last_time",
                "last_timedate", "curmktstatus", "settlePrice", "settleDate", "expiration_date", "realTime", "ExtendedMktQuote")}))
            print("  other keys:", sorted(row))
    by = {str(r.get("symbol")): r for r in rows}
    out = {}
    for code, csym, _, kind in SYMBOLS:
        r = by.get(csym)
        if not r:
            continue
        try:
            price = num(r.get("last"))
            chg = num(r.get("change"))
            prev = price - chg if (price is not None and chg is not None) else num(r.get("previous_day_closing"))
            when = cnbc_time(r.get("last_time"))
            out[code] = build(code, kind, price, prev, when,
                              "https://www.cnbc.com/quotes/" + urllib.parse.quote(csym, safe=""))
        except Exception as e:  # noqa: BLE001
            print(f"  cnbc {code}: {e}")
    return out


# ── Yahoo (fallback) ──
_yahoo_429 = 0


def fetch_yahoo(code, ysym, kind):
    global _yahoo_429
    if _yahoo_429 >= 3:
        raise RuntimeError(f"{ysym}: skipped (Yahoo rate-limiting this runner)")
    path = "/v8/finance/chart/" + urllib.parse.quote(ysym, safe="") + "?range=5d&interval=1d"
    last_err = None
    for host in ("query1", "query2"):
        try:
            with _opener.open(f"https://{host}.finance.yahoo.com{path}", timeout=15) as r:
                res = json.load(r)["chart"]["result"][0]
            meta = res["meta"]
            mt = meta.get("regularMarketTime")
            ts = res.get("timestamp") or []
            closes = (res.get("indicators", {}).get("quote") or [{}])[0].get("close") or []
            day = lambda t: datetime.fromtimestamp(int(t), NY).date()  # noqa: E731
            prior = [c for t, c in zip(ts, closes) if c is not None and mt and day(t) < day(mt)]
            prev = prior[-1] if prior else meta.get("previousClose")
            return build(code, kind, num(meta.get("regularMarketPrice")), num(prev),
                         datetime.fromtimestamp(int(mt), NY),
                         "https://finance.yahoo.com/quote/" + urllib.parse.quote(ysym, safe=""))
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 429:
                _yahoo_429 += 1
                time.sleep(2)
        except Exception as e:  # noqa: BLE001
            last_err = e
    raise RuntimeError(f"{ysym}: {last_err}")


def main():
    now = datetime.now(NY)
    if os.environ.get("FORCE") != "1" and not market_window(now):
        print("Outside US market hours; nothing to do.")
        return 0

    old = {}
    try:
        with open(OUT) as f:
            old = {q["symbol"]: q for q in json.load(f).get("quotes", [])}
    except Exception:  # noqa: BLE001
        pass

    got, failed = {}, []
    try:
        got = fetch_cnbc()
        print(f"CNBC: {len(got)}/{len(SYMBOLS)}")
    except Exception as e:  # noqa: BLE001
        print("CNBC failed:", e)

    sources = {"CNBC"} if got else set()
    for code, _, ysym, kind in SYMBOLS:
        if code in got:
            continue
        try:
            got[code] = fetch_yahoo(code, ysym, kind)
            sources.add("Yahoo Finance")
        except Exception as e:  # noqa: BLE001
            failed.append(str(e))
        time.sleep(0.5)

    print(f"Fetched {len(got)}/{len(SYMBOLS)}")
    for f_ in failed:
        print("  failed:", f_)
    if not got:
        print("No quotes fetched; leaving quotes.json unchanged.")
        return 0

    quotes = []
    for code, *_ in SYMBOLS:
        q = got.get(code) or old.get(code)
        if q:
            quotes.append(q)
    if all(old.get(q["symbol"]) == q for q in quotes) and len(quotes) == len(old):
        print("No change in quotes.")
        return 0

    out = {"updated": now.strftime("%Y-%m-%d %H:%M"),
           "source": " / ".join(sorted(sources)) + ", delayed",
           "quotes": quotes}
    with open(OUT, "w") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print("Wrote", OUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
